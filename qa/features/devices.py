"""Firmware store suite, devices area: device list, action popups and icons, name tips, battery, layout
(demo "features" on 8805)."""

import json
import re

from playwright.sync_api import Error as PlaywrightError

from features.base import (
    FEATURES,
    OVERFLOW_JS,
    check,
    dialog,
    filter_entries,
    menu_items,
    open_page,
    pick_filter,
    refresh_state,
    tip_text,
    wait_until,
)


def _device_list(c):
    """Devices tab: Install button next to "Ready", a confirmed installation in the card "Recently Updated",
    an unconfirmed one stays in the updates card, icon colours."""
    case, f, page, out, width = c.case, c.f, c.page, c.out, c.width
    # Device list – Install button next to "Ready", "Updated" in its own card, icon colours
    card = f.locator("#dev-cards .card").first
    install = card.locator(".status-cell button.install")
    # features demo: one ready device offers a beta (own section), one has a scheduled installation (no button)
    expected = 5 if "features" in case else 7
    check(f"{case}: Install button for every ready device, the failed installation and the store fallback", install.count() == expected
          and install.first.is_enabled(), str(install.count()))
    check(f"{case}: Install button is red", "danger" in install.first.get_attribute("class"))
    updated = _section_card(f, "Recently Updated").locator("tr", has_text="Bedroom shutter")
    check(f"{case}: updated device in the Recently Updated card, not in the updates card", updated.count() == 1
          and card.locator("tr", has_text="Bedroom shutter").count() == 0
          and updated.locator(".pill").first.inner_text() == "Updated" and updated.locator("td.c-select input").count() == 0)
    unconfirmed = card.locator("tr", has_text="Office desk")
    check(f"{case}: unconfirmed installation stays in the updates card", unconfirmed.count() == 1
          and unconfirmed.locator(".pill").first.inner_text() == "Unconfirmed" and unconfirmed.locator("input.ghost").count() == 1)
    if width < 700:   # phone tiles: Install button as large as the status pill next to it
        sizes = f.evaluate("""() => { const b = document.querySelector('#dev-cards .status-cell button.install');
          const p = b.parentElement.querySelector('.pill'); const r = e => e.getBoundingClientRect();
          return {button: r(b).height, pill: r(p).height, dy: Math.abs(r(b).top - r(p).top)}; }""")
        check(f"{case}: Install button as high as the status pill", abs(sizes["button"] - sizes["pill"]) < 1 and sizes["dy"] < 1,
              str(sizes))
    if width > 700:   # every column except "Device": title and content centred; IP and firmware with tabular digits
        align = f.evaluate("""() => { const t = document.querySelector('#dev-cards table'), cs = e => getComputedStyle(e);
          const cells = [...t.querySelectorAll('th, tbody tr:first-child td')].filter(e => cs(e).display !== 'none');
          const off = cells.filter(e => (cs(e).textAlign === 'center') === e.classList.contains('c-device')).map(e => e.className);
          const mid = e => { const r = e.getBoundingClientRect(); return r.left + r.width / 2; };
          const strip = t.querySelector('td.c-action .act-strip'), status = t.querySelector('td.c-status .status-cell > *');
          return {off, strip: Math.abs(mid(strip) - mid(strip.parentElement)),
            status: cs(status.parentElement).justifyContent,
            nums: ['td.c-ip', 'td.c-firmware'].map(q => cs(t.querySelector(q)).fontVariantNumeric)}; }""")
        check(f"{case}: devices table – columns except Device centred, tabular digits", not align["off"] and align["strip"] < 1
              and align["status"] == "center" and align["nums"] == ["tabular-nums"] * 2, str(align))
    check(f"{case}: no overflow (devices)", f.evaluate(OVERFLOW_JS) <= 0)
    page.screenshot(path=out / f"{case}-devices.png")
    install.first.click()
    check(f"{case}: Install opens the installation dialog (devices)", dialog(f)["title"] == "Install update?")
    # Full Gen1 version texts have no spaces: the Version row wraps inside the dialog
    wraps = f.evaluate("""() => { const v = document.querySelector('#dlg dl.kv>dd.ver'), body = document.getElementById('dlg-body');
      v.textContent = '20230503-101129/v1.13.0-g9aed950  →  20230913-112003/v1.14.0-gcb84623';
      return v.scrollWidth <= v.clientWidth + 1 && body.scrollWidth <= body.clientWidth + 1; }""")
    check(f"{case}: long Gen1 version wraps in the dialog", wraps)
    f.locator("#dlg-btns button", has_text="Cancel").click()
    if width > 700:   # the icon strip is part of the table on wide screens
        counts = f.evaluate("""() => ({good: document.querySelectorAll('.act.c-good').length,
          aop_warn: document.querySelectorAll('.act.c-warn[aria-label^="Power-on"]').length,
          red: document.querySelectorAll('.act.c-alert').length, warn: document.querySelectorAll('.act.c-warn').length,
          ap: document.querySelectorAll('.act.alert.s-on[aria-label^="Access point"]').length})""")
        check(f"{case}: power-on action green and yellow (never red), lock yellow, access point red",
              all(counts[k] > 0 for k in ("good", "aop_warn", "warn", "ap")) and not counts["red"], str(counts))


def _section_card(f, title):
    """Card of the device list whose heading starts with title."""
    return f.locator("#dev-cards .card", has=f.locator(f'.card-head h2:text-matches("^{re.escape(title)}( ·|$)")'))


LIVE = {"shelly_name": "shelly-2", "ntp": "time.local", "eco": True, "ap": False, "ble": True, "ble_proxy": True, "debug_ws": False,
        "cloud": True, "cloud_connected": True,
        "ap_config": {"ssid": "ShellyPlus1-A8032AB636EC", "open": True, "range_extender": False},
        "outputs": [{"key": "switch:0", "name": "switch:0", "aop": "restore_last", "options": ["off", "on", "restore_last"]}]}


def _security_strip(c):
    """Strip "Security": only counts above 0 with their short names; phones: symbol and number only."""
    case, f = c.case, c.f
    tiles = f.evaluate("""() => [...document.querySelectorAll('.sec-strip .sec-tile')].map(t => ({
      n: (t.querySelector('.sec-n') || {}).textContent || null, label: t.querySelector('.sec-label').textContent,
      shown: getComputedStyle(t.querySelector('.sec-label')).display !== 'none', zero: t.classList.contains('zero')}))""")
    counts = [t for t in tiles if not t["zero"]]
    check(f"{case}: security strip – only counts above 0, short names",
          counts and all(t["n"] and int(t["n"]) > 0 for t in counts)
          and {t["label"] for t in counts} <= {"Unprotected", "Cloud", "Access point", "Debug log", "Unknown"}, str(tiles))
    check(f"{case}: security strip – names hidden on phones only", all(t["shown"] == (c.width > 700) for t in counts), str(tiles))
    # Stale values (state faked): an ignored and an unreachable device with the cloud on count only in "Unknown"
    page, fake = c.page, {"stale": True}

    def state(route):
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
        s = route.fetch(headers=headers).json()
        for d in s["devices"]:
            d["cloud"] = False
            if d["name"] in ("Kitchen light", "Hall"):
                d.update(cloud=True, settings_at=1, auth_enabled=True, settings_error=None, status="current", removed=None,
                         ignored=fake["stale"] and d["name"] == "Hall", unreachable=fake["stale"] and d["name"] == "Kitchen light")
        route.fulfill(json=s)

    def count(label):
        return f.evaluate("""label => { const t = [...document.querySelectorAll('.sec-strip .sec-tile')]
          .find(t => t.querySelector('.sec-label').textContent === label && !t.classList.contains('zero'));
          return t ? Number(t.querySelector('.sec-n').textContent) : 0; }""", label)

    page.route("**/api/state", state)
    refresh_state(page, f)
    stale = (count("Cloud"), count("Unknown"))
    fake["stale"] = False
    refresh_state(page, f)
    known = (count("Cloud"), count("Unknown"))
    check(f"{case}: security strip – ignored and unreachable devices count only in Unknown",
          stale[0] == 0 and known[0] == 2 and stale[1] == known[1] + 2, f"stale {stale}, known {known}")
    page.unroute("**/api/state")
    refresh_state(page, f)


def _popup(f, opener):
    """Open an action popup; returns (title, strip, body, buttons)."""
    opener.click(force=True)   # greyed-out icons are aria-disabled but open their note
    f.wait_for_selector("#dlg-body .fstrip")   # after "Reading current values …"
    d = dialog(f)
    strip = f.evaluate("""() => { const s = document.querySelector('#dlg-body .fstrip'); if (!s) return null;
      const p = s.querySelector('.fs-pill'), i = s.querySelector('.fs-icon');
      return {name: s.querySelector('.fs-name').textContent, pill: p ? p.textContent : null, tone: s.className,
        size: Math.round(i.getBoundingClientRect().width), first: s === document.getElementById('dlg-body').firstElementChild}; }""")
    return d["title"], strip, d["body"], d["buttons"]


def _action_popups(c):
    """Action icons: websocket debug icon (colours, Gen1 unsupported), access-point icon,
    status strip in every popup opened by an action icon, two icon rows of five."""
    case, f, page, out, width = c.case, c.f, c.page, c.out, c.width
    asked = []   # setting named by each live read

    def live(route):
        asked.append((route.request.post_data_json or {}).get("setting"))
        try:
            route.fulfill(json=LIVE)
        except PlaywrightError:
            pass
    page.route("**/settings/refresh", live)
    opened = []   # phone tiles whose details were opened here (closed again at the end)

    def icon_of(name, label):
        row = f.locator("#dev-cards tr", has_text=name).first
        if width < 700:
            det = row.locator("td.c-details details")
            if not det.evaluate("d => d.open"):
                row.locator("td.c-details summary").click()
                opened.append(row)
            return row.locator(f".act-strip.labeled [aria-label^='{label}']")
        return row.locator(f"td.c-action [aria-label^='{label}']")

    living = icon_of("Living room", "Websocket debug log")
    check(f"{case}: debug icon on = yellow", "c-warn" in living.get_attribute("class") and "s-on" in living.get_attribute("class"),
          living.get_attribute("class"))
    hall = icon_of("Hall", "Websocket debug log")
    check(f"{case}: debug icon off = grey", "s-off" in hall.get_attribute("class"), hall.get_attribute("class"))
    gen1 = icon_of("Garden plug", "Websocket debug log")
    check(f"{case}: Gen1 debug icon greyed out with explanation", gen1.get_attribute("aria-disabled") == "true"
          and "Gen1 devices have no websocket debug log" in gen1.get_attribute("aria-label"))
    ap_path = icon_of("Hall", "Access point").locator("path").get_attribute("d")
    check(f"{case}: access-point icon shape", ap_path.startswith("M4.93,4.93"), ap_path[:20])
    if width > 700:
        rows = f.evaluate("""() => { const s = document.querySelector('#dev-cards td.c-action .act-strip'); const tops = {};
          for (const b of s.children) { const t = Math.round(b.getBoundingClientRect().top); tops[t] = (tops[t] || 0) + 1; }
          return {width: s.getBoundingClientRect().width, rows: Object.values(tops)}; }""")
        check(f"{case}: action strip 170 px, rows of 5 icons", rows["width"] == 170 and rows["rows"] == [5, 5, 1], str(rows))
    else:
        labeled = f.locator("#dev-cards tr", has_text="Hall").first.locator(".act-strip.labeled > *")
        check(f"{case}: phone tile has the debug, cloud and HTTPS buttons", labeled.count() == 11
              and labeled.nth(9).inner_text() == "Websocket debug log" and labeled.nth(6).inner_text() == "Cloud"
              and labeled.nth(3).inner_text() == "HTTPS",
              str(labeled.all_inner_texts()))
        f.locator("#dev-cards tr", has_text="Hall").first.screenshot(path=out / f"{case}-tile-debug.png")
    # Popups opened by an action icon: strip under the title (icon circle 32 px, name, state)
    # Switch and restart popups: no question; the button names the action
    expect = (("Hall", "Eco mode", "Eco mode – Hall", "On", "t-good", "Turn off"),
              ("Hall", "Bluetooth", "Bluetooth – Hall", "On", "t-good", "Turn off"),
              ("Hall", "Cloud", "Cloud – Hall", "On", "t-warn", "Turn off"),
              ("Hall", "Access point", "Access point – Hall", "Off", "t-off", "Save"),
              ("Hall", "Power-on action", "Power-on action – Hall", "Restore last state", "t-good", None),
              ("Hall", "Websocket debug log", "Websocket debug log – Hall", "Off", "t-off", "Turn on"),
              ("Living room", "Password protection", "Device password – Living room ceiling with a really long device name",
               "Protected", "t-good", None),
              ("Hall", "Restart", "Restart – Hall", None, "t-neutral", "Restart"))
    for name, label, title, pill, tone, button in expect:
        t, strip, body, buttons = _popup(f, icon_of(name, label))
        check(f"{case}: {label} popup with status strip", t == title and strip and strip["first"] and strip["pill"] == pill
              and tone in strip["tone"] and strip["size"] == 32, f"{t} {strip} {body[:120]}")
        if button:
            check(f"{case}: {label} popup without question, button \"{button}\"", "?" not in body and buttons[-1][0] == button
                  and (label != "Restart" or "The device will be unavailable for a few seconds." in body), f"{body[:160]} {buttons}")
        if label == "Websocket debug log":
            link = f.locator("#dlg-body a", has_text="Open Diagnostics in the Shelly web UI")
            check(f"{case}: debug popup links the Diagnostics page", link.get_attribute("href") == "http://192.168.1.12/#/diagnostics"
                  and link.get_attribute("target") == "_blank" and "noopener" in link.get_attribute("rel")
                  and "Turn it off afterwards" in body and "below 1.0.0" not in body, str(link.get_attribute("href")))
            page.screenshot(path=out / f"{case}-popup-debug.png")
        if label == "Eco mode":
            page.screenshot(path=out / f"{case}-popup-eco.png")
            check(f"{case}: eco popup names the restart", "The Shelly may restart to apply the change." in body, body[:160])
        if label == "Bluetooth":   # Home Assistant runs its proxy script: yellow box with the way out
            box = f.locator("#dlg-body .warnbox").all_inner_texts()
            check(f"{case}: Bluetooth popup with the proxy box", "Only the global Bluetooth switch is changed." in body
                  and len(box) == 1 and "Bluetooth proxy" in box[0], str(box))
        if label == "Cloud":
            check(f"{case}: cloud popup with the connection and its hint", "Connected to the Shelly cloud" in body
                  and "Only the cloud switch is changed." in body, body[:200])
        if label == "Access point":
            _access_point_form(c, body)
        if label == "Power-on action":  # the select stays inside the dialog, its text shortened
            inside = f.evaluate("""() => { const d = document.getElementById('dlg-body').getBoundingClientRect();
              return [...document.querySelectorAll('#dlg-body select')].every(s => s.getBoundingClientRect().right <= d.right + 0.5); }""")
            check(f"{case}: Power-on action select inside the dialog", inside)
        f.locator("#dlg-btns button", has_text="Cancel").click()
    restarts = []
    page.route("**/restart", lambda route: _restart_sent(route, restarts))
    _popup(f, icon_of("Hall", "Restart"))
    f.locator("#dlg-btns button", has_text="Restart").click()
    wait_until(lambda: not f.locator("#dlg").is_visible() and restarts)
    page.unroute("**/restart")
    check(f"{case}: Restart popup – the request carries confirm, the dialog closes", restarts == [{"confirm": True}]
          and not f.locator("#dlg").is_visible(), str(restarts))
    check(f"{case}: every popup names its setting for the live read", list(dict.fromkeys(asked)) == ["eco", "ble", "cloud", "ap", "aop", "debug_ws"],
          str(asked))   # the access point form is opened twice
    # A switch the device does not report: a message instead of the popup
    page.unroute("**/settings/refresh")
    page.route("**/settings/refresh", lambda r: r.fulfill(json={k: v for k, v in LIVE.items() if k != "cloud"}))
    icon_of("Hall", "Cloud").click()
    wait_until(lambda: "does not offer" in dialog(f)["body"])
    d = dialog(f)
    check(f"{case}: cloud switch not reported – message", d["title"] == "Cloud – Hall" and "This device does not offer a cloud switch." in d["body"],
          f"{d['title']} {d['body'][:120]}")
    f.locator("#dlg-btns button").last.click()
    page.unroute("**/settings/refresh")
    page.route("**/settings/refresh", lambda r: r.fulfill(json=LIVE))
    # A Shelly that does not answer the live read: the stored password can still be deleted
    page.route("**/password/state", lambda route: route.fulfill(status=502, body="Device not reachable"))
    t, strip, body, buttons = _popup(f, icon_of("Living room", "Password protection"))
    modes = f.evaluate("() => [...document.querySelectorAll('#dlg-body input[name]')].filter(i => i.type === 'radio').map(i => i.value)")
    check(f"{case}: password dialog without an answer offers only forget", modes == ["forget"] and strip["pill"] == "Unknown"
          and "The protection could not be read (Device not reachable)" in body, f"{modes} {strip} {body[:200]}")
    f.locator("#dlg-btns button", has_text="Cancel").click()
    page.unroute("**/password/state")
    # Gen1: field "Username" (prefilled with the stored name) for enable and store, the label "Password";
    # Gen2+ has no field and keeps "Password (user “admin”)"
    page.route("**/password/state", lambda route: route.fulfill(json={"protected": False, "password_set": False, "username": "ops-1"}))
    fields = """() => [...document.querySelectorAll('#dlg-body label.field')].filter(l => !l.hidden)
      .map(l => [l.firstChild.textContent, l.querySelector('input').value])"""
    _popup(f, icon_of("Garden plug", "Password protection"))
    shown = f.evaluate(fields)
    check(f"{case}: Gen1 password dialog asks for the username", shown[:2] == [["Username", "ops-1"], ["Password", ""]], str(shown))
    f.locator("#dlg-btns button", has_text="Cancel").click()
    page.unroute("**/password/state")
    _popup(f, icon_of("Living room", "Password protection"))
    shown = f.evaluate(fields)
    check(f"{case}: Gen2 password dialog without username field", [label for label, _v in shown][:1] == ["Password (user “admin”)"]
          and "Username" not in str(shown), str(shown))
    f.locator("#dlg-btns button", has_text="Cancel").click()
    _password_modes(c, icon_of)
    # Notes of greyed-out icons: strip with the reason
    for name, label, pill, text in (("Garden plug", "Websocket debug log", "Not supported", "no websocket debug log"),
                                    ("Garden plug", "Access point", "Not available", "Not available on Gen1"),
                                    ("Kitchen light", "Power-on action", "Not available", "no switchable output"),
                                    ("Terrace", "Access point", "Not supported", "not supported"),
                                    # firmware 2.0+: Bluetooth switched by the Shelly itself, no switch
                                    ("Attic fan", "Bluetooth", "Automatic", "has no Bluetooth switch")):
        t, strip, body, _buttons = _popup(f, icon_of(name, label))
        check(f"{case}: note of {label} ({name}) with status strip", t == label and strip and strip["pill"] == pill and text in body,
              f"{t} {strip} {body[:120]}")
        if label == "Websocket debug log":
            page.screenshot(path=out / f"{case}-popup-debug-gen1.png")
        f.locator("#dlg-btns button", has_text="Close").click()
    page.unroute("**/settings/refresh")

    # Firmware below 1.0.0: warning that the stream is not protected by the device password
    def old_firmware(route):
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
        state = route.fetch(headers=headers).json()
        for d in state["devices"]:
            if d["name"] == "Hall":
                d["version"] = "0.14.1"
        route.fulfill(json=state)
    page.route("**/api/state", old_firmware)
    page.route("**/settings/refresh", lambda r: r.fulfill(json=LIVE))
    refresh_state(page, f)
    _t, _strip, body, _buttons = _popup(f, icon_of("Hall", "Websocket debug log"))
    check(f"{case}: debug popup warns below firmware 1.0.0", "not protected by the device password" in body, body[-200:])
    f.locator("#dlg-btns button", has_text="Cancel").click()
    page.wait_for_timeout(400)   # the state request of closing the dialog is answered first
    page.unroute("**/settings/refresh")
    page.unroute("**/api/state")
    refresh_state(page, f)
    for row in opened:
        row.locator("td.c-details summary").click()
    f.evaluate("() => scrollTo(0, 0)")
    page.wait_for_timeout(300)   # the scroll event (hides a touch tooltip) arrives before the next tap


def _password_modes(c, icon_of):
    """Password dialog: the tick "Store in this app" moves into the radio group under "Change
    password" and stays ticked there; choosing "Remove protection" or "Forget stored password"
    afterwards reads the radio, not the tick: hint and fields follow and Continue opens the step."""
    case, f = c.case, c.f
    choice = """label => { const l = [...document.querySelectorAll('#dlg-body label.check')].find(x => x.textContent.trim() === label);
      return l ? {checked: l.querySelector('input').checked, hidden: l.hidden, type: l.querySelector('input').type} : null; }"""
    shown = """() => ({hint: document.querySelector('#dlg-body .modes + p.hint')?.textContent || '',
      fields: [...document.querySelectorAll('#dlg-body label.field')].filter(l => !l.hidden).length})"""
    for target, hint, step in (("Remove protection", "Removes the password from the device.", "Remove protection for Living room"),
                               ("Forget stored password", "Deletes the password stored in this app only.", "Forget stored password for Living room")):
        errors = len(c.errors)
        _popup(f, icon_of("Living room", "Password protection"))
        f.locator("#dlg-body label.check", has_text="Change password").locator("input").check()
        tick = f.evaluate(choice, "Store in this app")
        check(f"{case}: password dialog – tick under Change password, ticked", tick == {"checked": True, "hidden": False, "type": "checkbox"},
              str(tick))
        f.locator("#dlg-body label.check", has_text=target).locator("input").check()
        now, tick = f.evaluate(shown), f.evaluate(choice, "Store in this app")
        check(f"{case}: password dialog – {target} after Change password: its hint, no password field, tick hidden",
              now["hint"].startswith(hint) and now["fields"] == 0 and tick["hidden"] and len(c.errors) == errors, f"{now} {tick} {c.errors[errors:]}")
        f.locator("#dlg-btns button", has_text="Continue").click()
        reached = wait_until(lambda t=step: t in dialog(f)["body"])
        check(f"{case}: password dialog – Continue opens the step of {target}", reached and len(c.errors) == errors,
              f"{dialog(f)['body'][:160]} {c.errors[errors:]}")
        if reached:
            f.locator("#dlg-btns button", has_text="Cancel").click()
        else:   # the dialog hangs with its buttons disabled: closed directly
            f.evaluate("() => document.getElementById('dlg').close()")


def _restart_sent(route, sent):
    """Answer a restart request; its body goes to sent."""
    sent.append(route.request.post_data_json)
    try:
        route.fulfill(json={"ok": True})
    except PlaywrightError:   # the page gave the request up meanwhile
        pass


def _access_point_form(c, body):
    """Access point form: network name, "Protect with a password" first; Save needs a
    password of 8 to 63 characters, an open access point the accepted risk; the form sends
    the password once; a required restart is offered in the success message."""
    case, f, page, out = c.case, c.f, c.page, c.out
    save = f.locator("#dlg-btns button").last
    ssid = f.locator("#dlg-body .field input[type=text]").first
    # The tick shows the real state: the access point is off, so it opens unticked, fields hidden
    tick = f.locator("#dlg-body label", has_text="Access point on").locator("input")
    check(f"{case}: access point form opens unticked while off", not tick.is_checked() and ssid.is_hidden())
    tick.check()
    body = f.locator("#dlg-body").inner_text()
    check(f"{case}: access point form with its sections", all(x in body for x in ("Network name (SSID)", "Protect with a password",
          "Open – no password", "Range extender")) and ssid.input_value() == "ShellyPlus1-A8032AB636EC", body[:300])
    check(f"{case}: access point: Save needs a password", save.is_disabled())
    check(f"{case}: access point: hint names the length and ASCII only",
          "8 to 63 characters, letters without umlauts or accents" in body, body[:600])
    f.locator("#dlg-body input[type=password]").fill("secret1")
    check(f"{case}: access point: Save needs 8 characters", save.is_disabled())
    f.locator("#dlg-body input[type=password]").fill("x" * 64)
    check(f"{case}: access point: 64 characters stay whole, Save disabled",
          save.is_disabled() and len(f.locator("#dlg-body input[type=password]").input_value()) == 64)
    # A character outside printable ASCII: named below the field at once, Save disabled
    f.locator("#dlg-body input[type=password]").fill("pässwört-1")
    bad = f.locator("#dlg-body .sub-block p.bad")
    check(f"{case}: access point: umlaut named, Save disabled", save.is_disabled() and bad.is_visible()
          and bad.inner_text() == "The password contains a character the Shelly cannot use: ä", bad.inner_text())
    f.locator("#dlg-body input[type=password]").fill("secret-1")
    check(f"{case}: access point: Save with a password", not save.is_disabled() and bad.is_hidden())
    f.locator("#dlg-body input[value=open]").check()
    warn = f.locator("#dlg-body .warnbox.danger")
    check(f"{case}: access point: open = red warning, Save after the risk is accepted", warn.is_visible() and save.is_disabled())
    f.locator("#dlg-body label", has_text="I accept the risk of an open access point").click()
    check(f"{case}: access point: open accepted", not save.is_disabled())
    page.screenshot(path=out / f"{case}-popup-ap-open.png")
    f.locator("#dlg-body input[value=password]").check()
    sent = []

    def answer(route):
        sent.append(route.request.post_data_json)
        route.fulfill(json={**LIVE, "ap": True, "restart_required": True, "verified": True, "not_applied": []})
    page.route("**/settings", answer)
    save.click()
    wait_until(lambda: sent)
    page.unroute("**/settings")
    form = (sent or [{}])[0].get("ap_config", {})
    check(f"{case}: access point form sent", form == {"enable": True, "security": "password", "password": "secret-1"}, str(sent))
    # The Shelly needs a restart: the success message offers "Restart now" (red), which restarts and closes
    restart = f.locator("#dlg-btns button", has_text="Restart now")
    restart.wait_for()
    check(f"{case}: restart required: success message with Close and a red Restart now",
          f.locator("#dlg-body .msg-success").is_visible() and "danger" in (restart.get_attribute("class") or "")
          and f.locator("#dlg-btns button").first.inner_text() == "Close")
    page.screenshot(path=out / f"{case}-popup-restart-offer.png")
    restarts = []
    page.route("**/restart", lambda route: _restart_sent(route, restarts))
    restart.click()
    wait_until(lambda: not f.locator("#dlg").is_visible() and restarts)
    page.unroute("**/restart")
    check(f"{case}: Restart now sends the restart with confirm and closes", restarts == [{"confirm": True}]
          and not f.locator("#dlg").is_visible(), str(restarts))
    _t, _strip, _body, _buttons = _popup(f, f.locator("#dev-cards tr", has_text="Hall").first.locator(
        "[aria-label^='Access point']") if c.width > 700 else f.locator("#dev-cards tr", has_text="Hall").first.locator(
        ".act-strip.labeled [aria-label^='Access point']"))


def _rename(c):
    """The open dialog of the Shelly name: old and new name before "Apply", the request carries confirm (answer played)."""
    case, f, page = c.case, c.f, c.page
    sent = []

    def answer(route):
        sent.append(route.request.post_data_json)
        try:
            route.fulfill(json={**LIVE, "shelly_name": "Hallway", "restart_required": False, "verified": True, "not_applied": []})
        except PlaywrightError:   # the page gave the request up meanwhile
            pass

    page.route("**/settings", answer)
    f.locator("#dlg-body input[type=text]").fill("Hallway")
    f.locator("#dlg-btns button", has_text="Continue").click()
    body = dialog(f)["body"]
    f.locator("#dlg-btns button", has_text="Apply").click()
    wait_until(lambda: f.locator("#dlg-body .msg-success").count() and sent)
    page.unroute("**/settings")
    check(f"{case}: new Shelly name – old and new shown, the request carries confirm", "shelly-2" in body and "Hallway" in body
          and sent == [{"name": "Hallway", "confirm": True}], f"{sent} {body[:120]}")


def _name_tips(c):
    """Tooltips of the HA name and the Shelly name (mouse hover, touch tap) and the
    touch behaviour of tooltips: shown on a tap without action, not on a tap with one."""
    case, f, page, width = c.case, c.f, c.page, c.width
    row = f.locator("#dev-cards tr", has_text="Hall").first
    ha, shelly_name = row.locator("td.c-device .name"), row.locator(".shelly-name > span")
    check(f"{case}: no native title on the names", ha.get_attribute("title") is None)
    check(f"{case}: no browser tooltip (title) anywhere – the app's own tooltip only", f.locator("[title]").count() == 0,
          str(f.locator("[title]").evaluate_all("l => l.slice(0, 5).map(e => e.outerHTML.slice(0, 80))")))
    if width > 700:
        ha.hover()
        check(f"{case}: HA name tooltip on hover", tip_text(f) == "Home Assistant device name: Hall", str(tip_text(f)))
        shelly_name.hover()
        check(f"{case}: Shelly name tooltip on hover", tip_text(f) == "Shelly device name: shelly-2", str(tip_text(f)))
        page.screenshot(path=c.out / f"{case}-name-tip.png")
        page.mouse.move(5, 5)
        return
    page.wait_for_timeout(300)   # a re-render after the previous state request hides every tooltip
    ha.tap()
    check(f"{case}: HA name tooltip on tap", tip_text(f) == "Home Assistant device name: Hall", str(tip_text(f)))
    page.screenshot(path=c.out / f"{case}-name-tip.png")
    shelly_name.tap()
    check(f"{case}: Shelly name tooltip on tap", tip_text(f) == "Shelly device name: shelly-2", str(tip_text(f)))
    shelly_name.tap()
    check(f"{case}: second tap hides it", tip_text(f) is None)
    asked = []   # setting named by the live read of the name dialog

    def live(route):
        asked.append((route.request.post_data_json or {}).get("setting"))
        try:
            route.fulfill(json=LIVE)
        except PlaywrightError:
            pass
    page.route("**/settings/refresh", live)
    row.locator(".pen").tap()
    check(f"{case}: pencil unchanged (opens the dialog, no tooltip)", tip_text(f) is None and f.locator("#dlg").is_visible())
    check(f"{case}: the name dialog names its setting for the live read", wait_until(lambda: asked == ["name"]), str(asked))
    _rename(c)
    f.locator("#dlg-x").tap()
    page.wait_for_timeout(300)
    page.unroute("**/settings/refresh")
    ha.tap()
    f.locator("#view-devices .tool-btn").first.tap()
    page.keyboard.press("Escape")
    check(f"{case}: tap elsewhere hides the tooltip", tip_text(f) is None)
    page.keyboard.press("Escape")


# Firmware line of a device row: shown parts, tab stop and whether its text (a range over its
# contents, not the line box that spans the cell) stays inside the cell and left of the status pill
VERSION_LINE_JS = """l => { const r = e => e.getBoundingClientRect(), pill = l.closest('tr').querySelector('.status-cell .pill');
  const range = document.createRange(); range.selectNodeContents(l);
  const fits = l.scrollWidth <= l.clientWidth && range.getBoundingClientRect().right <= r(pill).left + 0.5;
  return {parts: [...l.children].map(s => s.textContent), tab: l.tabIndex, fits}; }"""


def _short_versions(c):
    """Firmware column (table and phone tile): a Gen2+ version with a build suffix is shown
    shortened with the full strings as tooltip and its text fits beside the status pill; a
    pre-release marker stays without tooltip; Gen1 keeps its version number with the full
    string as tooltip. State faked: a cut available version, a pre-release with a build suffix."""
    case, f, page, width = c.case, c.f, c.page, c.width
    def line(name):
        return f.locator("#dev-cards tr", has_text=name).first.locator("td.c-firmware .nowrap")
    def shown(name):
        return line(name).evaluate(VERSION_LINE_JS)
    def tip(name):
        target = line(name)
        target.scroll_into_view_if_needed()
        if width > 700:
            target.hover()
        else:
            page.wait_for_timeout(300)   # a re-render after the previous state request hides every tooltip
            target.tap()
        text = tip_text(f)
        if width > 700:
            page.mouse.move(5, 5)
        else:
            target.tap()
        return text
    bulb = shown("Carport")
    check(f"{case}: Gen2+ build suffix cut, text beside the status pill", bulb["parts"] == ["1.8.99", "→", "2.0.3"]
          and bulb["tab"] == 0 and bulb["fits"], str(bulb))
    text = tip("Carport")
    check(f"{case}: Gen2+ shortened version – full strings as tooltip",
          text == "Installed: 1.8.99-rgbcctbulbg3prod4 · Available: 2.0.3", str(text))
    beta = shown("Workshop")
    check(f"{case}: Gen2+ pre-release marker stays, no tooltip", beta["parts"] == ["1.4.0", "→", "1.6.0-beta1"] and beta["tab"] == -1,
          str(beta))
    gen1 = shown("Kids room")
    check(f"{case}: Gen1 version number as before", gen1["parts"] == ["1.14.0"] and gen1["tab"] == 0, str(gen1))
    text = tip("Kids room")
    check(f"{case}: Gen1 full version as tooltip", text == "Installed: 20230913-112003/v1.14.0-gcb84623", str(text))
    if width < 700:
        page.screenshot(path=c.out / f"{case}-short-version.png")

    def state(route):   # Carport offers a version with a build suffix, Workshop runs a pre-release with one
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
        s = route.fetch(headers=headers).json()
        for d in s["devices"]:
            if d["name"] == "Carport":
                d["offer_version"] = "2.0.3-rgbcctbulbg3prod5"
            elif d["name"] == "Workshop":
                d["version"] = "1.5.0-rc1-x"
        try:
            route.fulfill(json=s)
        except PlaywrightError:   # the app dropped this poll for a newer one while it was fetched
            pass

    page.route("**/api/state", state)
    refresh_state(page, f)
    bulb = shown("Carport")
    check(f"{case}: Gen2+ available version cut", bulb["parts"] == ["1.8.99", "→", "2.0.3"] and bulb["tab"] == 0 and bulb["fits"],
          str(bulb))
    text = tip("Carport")
    check(f"{case}: Gen2+ cut available version – full strings as tooltip",
          text == "Installed: 1.8.99-rgbcctbulbg3prod4 · Available: 2.0.3-rgbcctbulbg3prod5", str(text))
    beta = shown("Workshop")
    check(f"{case}: Gen2+ pre-release with build suffix keeps the marker", beta["parts"] == ["1.5.0-rc1", "→", "1.6.0-beta1"]
          and beta["tab"] == 0, str(beta))
    text = tip("Workshop")
    check(f"{case}: Gen2+ pre-release with build suffix – full strings as tooltip",
          text == "Installed: 1.5.0-rc1-x · Available: 1.6.0-beta1", str(text))
    page.unroute("**/api/state")
    refresh_state(page, f)


def _battery(c):
    """Battery devices: battery icon right after the name on the same line (table and
    tile) with a tooltip; a sleeping one shows the grey "Asleep" pill and a dimmed IP
    and is listed under "Asleep", not "Attention"; an awake one keeps its normal IP; the
    tooltip of the icon names where the battery device was recognised."""
    case, f, page, width = c.case, c.f, c.page, c.width
    def row(name):
        return f.locator("#dev-cards tr", has_text=name).first
    geo = row("Doorbell").evaluate("""r => { const n = r.querySelector('td.c-device .name').getBoundingClientRect(),
      b = r.querySelector('td.c-device .battery'), g = b && b.getBoundingClientRect(), ip = r.querySelector('td.c-ip .num');
      return {icon: !!b, after: !!g && g.left >= n.right - 1 && g.left - n.right <= 12,
        line: !!g && Math.abs((g.top + g.height / 2) - (n.top + n.height / 2)) < 3,
        dim: !!ip && ip.classList.contains('dim') && getComputedStyle(ip).opacity === '0.5',
        pill: r.querySelector('td.c-status .pill').textContent}; }""")
    check(f"{case}: battery icon right after the name", geo["icon"] and geo["after"] and geo["line"], str(geo))
    check(f"{case}: sleeping battery device – Asleep pill and dimmed IP", geo["pill"] == "Asleep" and geo["dim"], str(geo))
    pill = row("Doorbell").locator("td.c-status .pill")
    grey = pill.evaluate("""p => { const s = getComputedStyle(p);
      return [s.getPropertyValue('--tone').trim(), s.getPropertyValue('--secondary-text-color').trim()]; }""")
    check(f"{case}: Asleep pill grey", grey[0] == grey[1] and grey[0] != "", str(grey))
    awake = row("Carport").evaluate("r => [!!r.querySelector('.battery'), r.querySelector('td.c-ip .num').classList.contains('dim')]")
    check(f"{case}: awake battery device – icon, IP not dimmed", awake == [True, False], str(awake))
    check(f"{case}: no battery icon on other devices", row("Hall").locator(".battery").count() == 0)
    pick_filter(f, "devices", "Attention")
    check(f"{case}: Asleep is not listed under Attention", f.locator("#dev-cards tr", has_text="Doorbell").count() == 0)
    pick_filter(f, "devices", "Asleep")
    check(f"{case}: Asleep filter lists it", f.locator("#dev-cards tr", has_text="Doorbell").count() == 1)
    pick_filter(f, "devices", "All")
    icon = row("Doorbell").locator(".battery")
    icon.scroll_into_view_if_needed()
    if width > 700:
        icon.hover()
    else:
        page.wait_for_timeout(300)
        icon.tap()
    check(f"{case}: battery tooltip", tip_text(f) == "Battery device: reachable only while it is awake\nDetected from Home Assistant",
          str(tip_text(f)))
    page.screenshot(path=c.out / f"{case}-battery.png")
    if width > 700:
        page.mouse.move(5, 5)
        pill.hover()   # Asleep tooltip: wake-up hint and the last contact only
        wait_until(lambda: tip_text(f))
        lines = (tip_text(f) or "").split("\n")
        check(f"{case}: Asleep tooltip – wake-up hint and last contact only", len(lines) == 2
              and lines[0].startswith("Battery device asleep – wake it up") and lines[1].startswith("Last contact: 20"), str(lines))
        page.mouse.move(5, 5)
    else:
        f.locator("#view-devices .tool-btn").first.tap()
        page.keyboard.press("Escape")


SECTION_TITLES = ["Updates Available", "Recently Updated", "Beta Updates",
                  "Attention", "Not Checked", "Up-To-Date", "Asleep", "Ignored", "Removed", "Other Shellys"]
FILTER_LABELS = ["All", "Updates", "Recently updated", "Beta updates", "Scheduled", "Attention", "Not checked", "Up-To-Date", "Unprotected", "Cloud on",
                 "Access point on", "Debug log on", "Unknown", "On hold", "Asleep", "Ignored", "Removed", "Other Shellys"]


def _host_names(c):
    """Option "Resolve host names": off (demo) – no Host name column, no Columns or Sort
    entry; on – the column is shown once in this browser and can be hidden again."""
    case, f, page = c.case, c.f, c.page
    entry = f.locator('#cols-devices .sort-item[data-col="host_name"]')
    sort = f.locator('#view-devices .sort-menu .sort-item[data-value="host_name"]')

    def shown_in(tool, item):
        """Whether the entry is visible while its popover is open (closed popovers hide everything)."""
        f.locator(f'#view-devices .tool-btn[aria-label^="{tool}"]').click()
        visible = item.is_visible()
        page.keyboard.press("Escape")
        return visible
    check(f"{case}: option off – no Host name column, Columns or Sort entry", f.locator("#dev-cards th.c-host_name").count() == 0
          and not shown_in("Sort", sort) and (c.width <= 700 or not shown_in("Columns", entry)))

    def on(route):
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}  # no 304
        state = route.fetch(headers=headers).json()
        state["host_names"] = True
        route.fulfill(json=state)

    page.route("**/api/state", on)
    refresh_state(page, f)
    th = f.locator("#dev-cards th.c-host_name").first
    check(f"{case}: option on – Host name column shown and ticked in Columns", th.is_visible()
          and entry.get_attribute("aria-checked") == "true" and "shelly-" in f.locator(
              "#dev-cards td.c-host_name").all_inner_texts().__str__())
    page.unroute("**/api/state")
    refresh_state(page, f)


def _columns(c):
    """"Columns" (desktop): round icon at the right end of the toolbar, popover like sort and
    filter (title, check marks, "Reset columns" last), a click keeps it open, dot while the
    columns differ from the default."""
    case, f, page = c.case, c.f, c.page
    btn = f.locator('#view-devices .tb-extra .tool-btn[aria-label="Columns"]')
    geo = btn.evaluate("""b => { const r = b.getBoundingClientRect(), bar = b.closest('.toolbar').getBoundingClientRect();
      return {w: Math.round(r.width), right: Math.round(bar.right - r.right)}; }""")
    check(f"{case}: Columns as round icon at the right end", geo["w"] == 36 and geo["right"] <= 1, str(geo))
    btn.click()
    menu = f.evaluate("""() => { const m = document.getElementById('cols-devices');
      return {title: m.querySelector('.pop-title').textContent, last: [...m.querySelectorAll('.sort-item')].pop().textContent,
        checked: [...m.querySelectorAll('[data-col][aria-checked=true]')].map(b => b.dataset.col)}; }""")
    check(f"{case}: Columns popover – title, check marks, Reset last", menu["title"] == "Columns" and menu["last"] == "Reset columns"
          and "device" in menu["checked"] and "ntp" not in menu["checked"], str(menu))
    dot = lambda: btn.evaluate("b => b.classList.contains('has-value')")
    check(f"{case}: no dot with the default columns", not dot())
    f.locator('#cols-devices .sort-item[data-col="gen"]').click()
    check(f"{case}: a click hides the column, keeps the popover open and sets the dot",
          f.locator("#dev-cards th.c-gen").first.is_hidden() and f.locator("#cols.open").count() == 1 and dot())
    f.locator("#cols-devices .sort-item", has_text="Reset columns").click()
    check(f"{case}: Reset columns – column back, no dot", f.locator("#dev-cards th.c-gen").first.is_visible() and not dot())
    page.keyboard.press("Escape")
    _narrow_table(c)


SCROLL_JS = """() => { const s = document.querySelector('#dev-cards .dev-scroll'), r = e => e.getBoundingClientRect();
  return {wide: matchMedia('(min-width:701px)').matches, client: s.clientWidth, scroll: s.scrollWidth, left: s.scrollLeft,
    name: Math.round(r(s.querySelector('th.c-device')).width), overflow: getComputedStyle(s).overflowX}; }"""


def _narrow_table(c):
    """Narrow window: the table keeps its column widths plus 220 px for the name and
    scrolls sideways inside the card; a new rendering keeps the scroll position."""
    case, f, page = c.case, c.f, c.page
    size = page.viewport_size
    wide = f.evaluate(SCROLL_JS)
    check(f"{case}: wide window – the device table does not scroll", wide["scroll"] <= wide["client"], str(wide))
    page.set_viewport_size({"width": 860, "height": size["height"]})
    narrow = f.evaluate(SCROLL_JS)
    if narrow["wide"]:   # embedded in a narrow frame the phone tiles may apply: nothing to scroll then
        check(f"{case}: narrow window – the table scrolls sideways, the name keeps 220 px",
              narrow["overflow"] == "auto" and narrow["scroll"] > narrow["client"] and narrow["name"] == 220, str(narrow))
        f.evaluate("() => { document.querySelector('#dev-cards .dev-scroll').scrollLeft = 120; }")
        btn = f.locator('#view-devices .tb-extra .tool-btn[aria-label="Columns"]')
        btn.click()
        f.locator('#cols-devices .sort-item[data-col="ntp"]').click()
        more = f.evaluate(SCROLL_JS)
        check(f"{case}: narrow window – an added column widens the table, the scroll position stays",
              more["scroll"] > narrow["scroll"] and more["left"] == 120 and more["name"] == 220, str(more))
        f.locator("#cols-devices .sort-item", has_text="Reset columns").click()
        page.keyboard.press("Escape")
        # Scrolled to the menu column, the row menu stays open through a new rendering
        f.evaluate("() => { const s = document.querySelector('#dev-cards .dev-scroll'); s.scrollLeft = s.scrollWidth; }")
        page.wait_for_timeout(300)   # the scroll event passes before the menu opens
        f.locator("#dev-cards .card[data-section] td.c-menu button").first.click()
        f.wait_for_selector("#rowmenu button")
        before = f.evaluate(SCROLL_JS)["left"]
        # A new rendering without a click (that would close the menu): the search field's input event
        f.evaluate("() => document.getElementById('dev-search').dispatchEvent(new Event('input'))")
        page.wait_for_timeout(300)
        after = f.evaluate(SCROLL_JS)
        check(f"{case}: narrow window – a new rendering keeps the sideways position and the open row menu",
              before > 0 and after["left"] == before and f.locator("#rowmenu").is_visible(), f"{before} {after}")
        page.keyboard.press("Escape")
    page.set_viewport_size(size)


FADE_JS = """() => { const s = document.querySelector('#dev-cards .dev-scroll'), st = getComputedStyle(s);
  return {start: s.classList.contains('fade-start'), end: s.classList.contains('fade-end'), left: s.scrollLeft,
    rest: s.scrollWidth - s.clientWidth, mask: st.maskImage || st.webkitMaskImage, size: st.maskSize || st.webkitMaskSize,
    coarse: matchMedia('(pointer:coarse)').matches}; }"""


def _touch_fade(browser, out):
    """Soft edges of the sideways scrolling table: at 800 px on a touch screen (pointer: coarse) the frame
    carries fade-end at the start, both classes in the middle and fade-start at the end, with a two-layer
    mask (horizontal fade above, the lower 8 px with the bar unmasked); the open row menu is no part of
    the masked frame; with a mouse no mask; at 1440 px the table fits: no class. Own contexts on demo
    "features" (8805), screenshot of the middle position."""
    case, errors = "fade-800-touch", []

    def fresh(touch):
        """New light page at 800 px on the demo, page errors collected."""
        ctx = browser.new_context(viewport={"width": 800, "height": 900}, color_scheme="light", has_touch=touch)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(FEATURES + "/ui/")
        page.wait_for_selector("#dev-cards .dev-scroll")
        return ctx, page

    ctx, page = fresh(True)
    first = page.evaluate(FADE_JS)
    check(f"{case}: touch emulation matches pointer: coarse, the table scrolls", first["coarse"] and first["rest"] > 1, str(first))
    check(f"{case}: start – fade-end only, two-layer mask", not first["start"] and first["end"] and first["mask"].count("linear-gradient") == 2
          and "24px" in first["mask"] and first["size"] == "100% calc(100% - 8px), 100% 8px", str(first))
    page.evaluate("() => { const s = document.querySelector('#dev-cards .dev-scroll'); s.scrollLeft = (s.scrollWidth - s.clientWidth) / 2; }")
    middle = wait_until(lambda: (r := page.evaluate(FADE_JS))["start"] and r["end"] and r)
    check(f"{case}: middle – fade-start and fade-end", bool(middle), str(page.evaluate(FADE_JS)))
    # A viewport shot from the card's top: an element shot taller than the viewport is painted without the mask
    page.evaluate("() => document.querySelector('#dev-cards .card[data-section]').scrollIntoView()")
    page.screenshot(path=out / f"{case}-middle.png")
    page.evaluate("() => { const s = document.querySelector('#dev-cards .dev-scroll'); s.scrollLeft = s.scrollWidth; }")
    end = wait_until(lambda: (r := page.evaluate(FADE_JS))["start"] and not r["end"] and r)
    check(f"{case}: end – fade-start only", bool(end), str(page.evaluate(FADE_JS)))
    # The row menu opens outside the masked frame (fixed in the page): fully shown at the faded edge
    page.wait_for_timeout(300)   # the scroll event passes before the tap
    page.locator("#dev-cards .card[data-section] td.c-menu button").first.tap()
    page.wait_for_selector("#rowmenu button")
    outside = page.evaluate("() => { const m = document.getElementById('rowmenu'); return !m.closest('.dev-scroll') && getComputedStyle(m).maskImage === 'none'; }")
    check(f"{case}: the open row menu lies outside the masked frame", outside and page.locator("#rowmenu").is_visible())
    page.keyboard.press("Escape")
    # A new rendering keeps the classes of the kept position
    page.evaluate("() => document.getElementById('dev-search').dispatchEvent(new Event('input'))")
    kept = wait_until(lambda: (r := page.evaluate(FADE_JS))["start"] and not r["end"] and r)
    check(f"{case}: a new rendering keeps the classes", bool(kept), str(page.evaluate(FADE_JS)))
    page.set_viewport_size({"width": 1440, "height": 900})
    wide = wait_until(lambda: (r := page.evaluate(FADE_JS))["rest"] <= 1 and not r["start"] and not r["end"] and r)
    check("fade-1440-touch: the table fits – no class, no mask", bool(wide) and wide["mask"] == "none", str(page.evaluate(FADE_JS)))
    ctx.close()
    ctx, page = fresh(False)
    mouse = page.evaluate(FADE_JS)
    check("fade-800-mouse: pointer: fine – no mask", not mouse["coarse"] and mouse["rest"] > 1 and mouse["mask"] == "none", str(mouse))
    ctx.close()
    check(f"{case}: no page errors", not errors, "; ".join(errors[:3]))


def _sections(c):
    """Sections of the device list in their order with the read-only "Other Shellys",
    filter popover (one section, "Other Shellys" only), Removed marker with its tooltip
    and the row menu "Remove from list" (confirmation; removed only in the last case),
    "No usable address", the "Host name" column (see _host_names), the beta mark of a pre-release
    and the header checkbox above the row checkboxes."""
    case, f, page, out, width = c.case, c.f, c.page, c.out, c.width
    titles = [t.split(" · ")[0] for t in f.locator("#dev-cards .card-head h2").all_inner_texts()]
    check(f"{case}: sections in order, Other Shellys last", titles == SECTION_TITLES, str(titles))
    labels = [e[0] for e in filter_entries(f, "devices")]
    check(f"{case}: filter entries in the order of the sections", labels == FILTER_LABELS, str(labels))
    pick_filter(f, "devices", "Attention")
    heads = f.locator("#dev-cards .card-head h2").all_inner_texts()
    check(f"{case}: filter Attention shows only that section", len(heads) == 1 and heads[0].startswith("Attention"), str(heads))
    pick_filter(f, "devices", "Other Shellys")
    others = f.locator("#dev-cards .card")
    check(f"{case}: filter Other Shellys shows only that card", others.count() == 1
          and others.locator(".oth-row:not(.oth-head)").count() == 5, str(others.count()))
    page.screenshot(path=out / f"{case}-other-shellys.png")
    pick_filter(f, "devices", "All")
    where = f.locator(".oth-row", has_text="Bedroom thermostat").inner_text()
    check(f"{case}: other Shelly – kind and where to update", "BLU TRV" in where and "Living room hub" in where, where)
    # Removed: yellow marker, no Ignored marker, tooltip reachable / not reachable
    def removed_tip(name):
        pill = f.locator("#dev-cards tr", has_text=name).first.locator(".p-removed")
        pill.scroll_into_view_if_needed()
        if width > 700:
            page.mouse.move(1, 1)
            pill.hover()
        else:
            page.wait_for_timeout(300)
            pill.tap()
        text = wait_until(lambda: tip_text(f)) or ""
        if width < 700:
            pill.tap()   # a second tap hides it
        return text
    reach, gone = removed_tip("Sauna"), removed_tip("Dryer")
    check(f"{case}: Removed tooltip – still reachable", reach.startswith("Removed from Home Assistant / the Shelly integration, but still reachable")
          and "All actions stay available" not in reach and "backed up" in reach and "Install at" in reach, reach)
    check(f"{case}: Removed tooltip – no longer reachable", gone.startswith("Removed from Home Assistant / the Shelly integration and no longer reachable"), gone)
    page.mouse.move(1, 1)
    # No usable address: message instead of the IP, the reason below the name on wide screens
    guest = f.locator("#dev-cards tr", has_text="Guest room").first
    reason = guest.locator(".addr-reason")
    check(f"{case}: No usable address", guest.locator("td.c-ip").inner_text().strip() == "No usable address"
          and reason.is_visible() == (width > 700), guest.locator("td.c-ip").inner_text())
    # Pre-release (demo "features"): red "(beta)" – next to the title, inside HA on phones above the pills
    beta = f.evaluate("""() => { const b = document.querySelector('h1 .beta'), m = document.getElementById('meta');
      return b && {text: b.textContent, shown: b.getBoundingClientRect().height > 0,
        above: b.getBoundingClientRect().bottom <= m.getBoundingClientRect().top + 1}; }""")
    check(f"{case}: beta mark of a pre-release", bool(beta) and beta["text"] == "(beta)" and beta["shown"] and beta["above"], str(beta))
    if width > 700:
        _host_names(c)
        _columns(c)
        x = f.evaluate("""() => [document.querySelector('#dev-cards .card-head input'),
          document.querySelector('#dev-cards td.c-select input:not(.ghost)')].map(e => e.getBoundingClientRect().left)""")
        check(f"{case}: header checkbox above the row checkboxes", abs(x[0] - x[1]) < 0.5, str(x))
    # Row menu of a removed device: "Remove from list" instead of "Ignore device", with confirmation
    items = dict(menu_items(f, "Sauna"))
    check(f"{case}: removed device – Remove from list instead of Ignore", items.get("Remove from list") is False
          and "Ignore device" not in items, str(items))
    f.locator("#rowmenu button", has_text="Remove from list").click()
    d = dialog(f)
    check(f"{case}: Remove from list asks first", d["title"] == "Remove from list?" and [b[0] for b in d["buttons"]] == ["Cancel", "Remove"],
          str(d))
    if c.last:
        f.locator("#dlg-btns button", has_text="Remove").click()
        gone_row = wait_until(lambda: f.locator("#dev-cards tr", has_text="Sauna").count() == 0)
        check(f"{case}: removed device removed from the list", gone_row)
    else:
        f.locator("#dlg-btns button", has_text="Cancel").click()


def _recently_updated(c):
    """Card "Recently Updated" (demo: Bedroom shutter with a confirmed installation): between "Updates
    Available" and "Beta Updates", no head checkbox, no "Review & install", no row checkboxes; its own
    filter entry shows only this card; without such a device (state faked) there is no card."""
    case, f, page, out = c.case, c.f, c.page, c.out
    titles = [t.split(" · ")[0] for t in f.locator("#dev-cards .card-head h2").all_inner_texts()]
    at = titles.index("Recently Updated") if "Recently Updated" in titles else -1
    check(f"{case}: Recently Updated between Updates Available and Beta Updates", at > 0 and titles[at - 1] == "Updates Available"
          and titles[at + 1] == "Beta Updates", str(titles))
    card = _section_card(f, "Recently Updated")
    check(f"{case}: Recently Updated – no checkboxes, no Review & install", card.count() == 1 and card.locator("input[type=checkbox]").count() == 0
          and card.locator(".card-head button").count() == 0 and card.locator("tbody tr").count() >= 1, str(card.count()))
    entries = {e[0]: e[1] for e in filter_entries(f, "devices")}
    check(f"{case}: filter entry Recently updated with its count", entries.get("Recently updated") == "1", str(entries))
    pick_filter(f, "devices", "Recently updated")
    heads = f.locator("#dev-cards .card-head h2").all_inner_texts()
    rows = f.locator("#dev-cards tbody tr .name").all_inner_texts()
    check(f"{case}: filter Recently updated shows only that card", len(heads) == 1 and heads[0].startswith("Recently Updated")
          and rows == ["Bedroom shutter"], f"{heads} {rows}")
    page.screenshot(path=out / f"{case}-recently-updated.png")
    pick_filter(f, "devices", "All")

    def state(route):   # Bedroom shutter checked again: no device left in the section "updated"
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
        s = route.fetch(headers=headers).json()
        for dev in s["devices"]:
            if dev.get("section") == "updated":
                dev.update(section="up_to_date", updated=None, installed_recently=False, status_shown="up-to-date")
        try:
            route.fulfill(json=s)
        except PlaywrightError:   # unrouted (or the poll dropped) while it was fetched
            pass

    page.route("**/api/state", state)
    try:
        refresh_state(page, f)
        titles = [t.split(" · ")[0] for t in f.locator("#dev-cards .card-head h2").all_inner_texts()]
        check(f"{case}: no Recently Updated card without such a device", "Recently Updated" not in titles
              and titles[:2] == ["Updates Available", "Beta Updates"], str(titles))
    finally:
        page.unroute("**/api/state")
        refresh_state(page, f)


# Server text of a blocker (manager_core.BLOCKER_TEXTS) named by a check that could not start
CHECK_BLOCKED = "Check in progress – please try again afterwards"


def _is_device_probe(url):
    """URL of "Try again" of a device (not the certificate probe)."""
    return url.endswith("/probe") and not url.endswith("/certificate/probe")


def _try_again(c):
    """"Try again" of a device that did not answer (state and answers faked): the address from Home
    Assistant is new and the device answers there – the line "Check" says "New address – check started"
    (green) once the server started the check, else the reason (yellow, the server's blocker text);
    an answer without the step "check" shows the three lines only."""
    case, f, page, out = c.case, c.f, c.page, c.out
    answers = []
    moved = {"address": {"state": "ok", "ip": "192.168.1.99", "moved": True}, "port": {"state": "ok", "port": 80, "seconds": 0.02},
             "device": {"state": "ok", "seconds": 0.11}}

    def state(route):
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
        s = route.fetch(headers=headers).json()
        for dev in s["devices"]:
            if dev["name"] == "Kitchen light":
                dev.update(unreachable=True, status="error", message="Device not reachable", probe_blocker=None)
        try:
            route.fulfill(json=s)
        except PlaywrightError:   # unrouted (or the poll dropped) while it was fetched
            pass

    def probe(route):
        try:
            route.fulfill(json=answers.pop(0))
        except PlaywrightError:
            pass

    def lines():
        return f.evaluate("() => [...document.querySelectorAll('#dlg .probe-res>li')].map(li => [li.className, li.innerText.replace(/\\s+/g, ' ')])")

    page.route("**/api/state", state)
    page.route(_is_device_probe, probe)
    try:
        refresh_state(page, f)
        menu_items(f, "Kitchen light")
        f.locator("#rowmenu button", has_text="Device details").click()
        f.locator("#dlg .unreach").wait_for()
        again = f.locator("#dlg .unreach-btn button")
        for step, cls, text in ((None, None, None), ({"state": "ok"}, "ok", "Check New address – check started"),
                                ({"state": "skipped", "text": CHECK_BLOCKED}, "warn", f"Check Not available – {CHECK_BLOCKED}")):
            answers.append({**moved, **({"check": step} if step else {})})
            again.click()
            shown = wait_until(lambda: (x := lines()) and x[0][0] != "run" and len(x) >= 3 and x, timeout=8) or []
            check(f"{case}: Try again at a new address – {step['state'] if step else 'no check step'}", len(shown) == (4 if step else 3)
                  and "192.168.1.99 · from Home Assistant, new address" in shown[0][1]
                  and (not step or (shown[3][0] == cls and shown[3][1].strip() == text)), str(shown))
            if step and step["state"] == "ok":
                page.screenshot(path=out / f"{case}-try-again-check.png")
            wait_until(lambda: again.is_enabled(), timeout=5)
        with page.expect_response("**/api/state"):   # closing reloads the state: answered before the route goes
            f.locator("#dlg-btns button", has_text="Close").click()
    finally:
        page.unroute(_is_device_probe)
        page.unroute("**/api/state")
        refresh_state(page, f)


def _keep_listed(c):
    """Devices of the updates card stay there while they are checked again (the check
    resets their markers, the server keeps their section); their settings icons and the
    row menu are greyed out with the reason; phone tiles: the Ignored label as high as
    the status pill."""
    case, f, page = c.case, c.f, c.page
    checked = ("Fridge", "Office desk")

    def checking(route):
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}  # no 304
        state = route.fetch(headers=headers).json()
        for d in state["devices"]:
            if d["name"] in checked:   # what a running single check reports
                d.update(activity="checking", install_failed=None, updated=None, last_update=None,
                         install_blocker="checking", edit_blocker="checking", menu_blocker="checking")
        route.fulfill(json=state)

    page.route("**/api/state", checking)
    refresh_state(page, f)
    card = f.locator("#dev-cards .card").first
    for name in checked:
        row = card.locator("tr", has_text=name)
        check(f"{case}: {name} stays in the updates card while checked", row.count() == 1
              and row.locator(".pill").first.inner_text().startswith("Checking"))
    card.locator("tr", has_text="Fridge").screenshot(path=c.out / f"{case}-checking-kept.png")
    restart = card.locator("tr", has_text="Fridge").first.locator("button.act.restart")
    tip = restart.get_attribute("data-tip") or ""
    check(f"{case}: settings icons greyed out while checked", restart.count() == 1 and restart.is_disabled(), tip)
    items = dict(menu_items(f, "Fridge"))
    hints = f.locator("#rowmenu .menu-hint").all_inner_texts()
    check(f"{case}: row menu greyed out with the reason while checked", items.get("Check for updates") is True
          and items.get("Restart") is True and "Not available – Device is being checked" in hints, f"{items} {hints}")
    f.evaluate("() => document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'}))")
    page.unroute("**/api/state")
    refresh_state(page, f)
    if c.width < 700:
        sizes = f.evaluate("""() => { const t = [...document.querySelectorAll('#dev-cards .status-cell')]
          .find(e => e.querySelector('.p-ignored') && e.querySelector('button.pill'));
          if (!t) return null; const r = e => e.getBoundingClientRect().height;
          return {ignored: r(t.querySelector('.p-ignored')), pill: r(t.querySelector('button.pill'))}; }""")
        f.locator("#dev-cards tr.ignored").first.screenshot(path=c.out / f"{case}-ignored-tile.png")
        check(f"{case}: Ignored label as high as the status pill", sizes and abs(sizes["ignored"] - sizes["pill"]) < 1,
              str(sizes))


def _next_steps(c):
    """Stored version offered on a server error (risk acknowledgment) and the hint of
    an intermediate version in the installation dialog."""
    case, f = c.case, c.f
    card = f.locator("#dev-cards .card").first
    fallback = card.locator("tr", has_text="Entrance")
    check(f"{case}: store fallback in the updates card with checkbox and Install", fallback.count() == 1
          and fallback.locator(".pill").first.inner_text() == "Error"
          and fallback.locator("input[type=checkbox]:not(.ghost)").count() == 1 and fallback.locator("button.install").is_enabled())
    fallback.locator("button.install").click()
    d = dialog(f)
    approve = [b for b in d["buttons"] if b[0] == "Approve installation"]
    check(f"{case}: store fallback needs the risk acknowledgment", "at your own risk" in d["body"]
          and approve == [["Approve installation", True]], str(d["buttons"]))
    f.locator("#dlg-body label.check input[type=checkbox]").check()
    check(f"{case}: acknowledgment enables the approval",
          f.locator("#dlg-btns button", has_text="Approve installation").is_enabled())
    c.page.screenshot(path=c.out / f"{case}-install-store-fallback.png")
    f.locator("#dlg-btns button", has_text="Cancel").click()
    items = dict(menu_items(f, "Entrance"))
    hints = f.locator("#rowmenu .menu-hint").all_inner_texts()
    check(f"{case}: store fallback blocks the downgrade with the hint", items.get("Downgrade") is True
          and any("without the answer of the Shelly update server" in h for h in hints), f"{items} {hints}")
    f.evaluate("() => document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'}))")
    step = card.locator("tr", has_text="Heat pump")
    step.locator("button.install").click()
    d = dialog(f)
    check(f"{case}: intermediate version named in the installation dialog",
          "1.5.0 is an intermediate version on the way to 1.7.0" in d["body"], d["body"][-300:])
    c.page.screenshot(path=c.out / f"{case}-install-intermediate.png")
    f.locator("#dlg-btns button", has_text="Cancel").click()


def _layout(c):
    """Failed installation in the updates card, status dialog, installation dialog
    sections, tooltips on touch, phone tile alignment and the user in the log tile."""
    case, f, page, out, width = c.case, c.f, c.page, c.out, c.width
    card = f.locator("#dev-cards .card").first
    failed = card.locator("tr", has_text="Fridge")
    check(f"{case}: failed installation stays in the updates card with checkbox and Install", failed.count() == 1
          and failed.locator(".pill").first.inner_text() == "Error" and failed.locator("input[type=checkbox]:not(.ghost)").count() == 1
          and failed.locator("button.install").is_enabled())
    failed.locator("button.pill").click()
    pos = f.evaluate("""() => { const r = e => e.getBoundingClientRect(), m = document.querySelector('#dlg .dmsg'),
      p = document.querySelector('#dlg .dstatus .pill'); return {mid: Math.abs((r(m).top + r(m).height / 2) - (r(p).top + r(p).height / 2)),
      right: r(p).left >= r(m).right, title: document.getElementById('dlg-title').textContent,
      sections: [...document.querySelectorAll('#dlg .dsec h3')].map(h => h.textContent)}; }""")
    check(f"{case}: status dialog – message left, status right, sections", pos["right"] and pos["title"] == "Fridge"
          and pos["sections"] == ["Device health", "Firmware", "Device", "HTTPS certificate", "History", "Backups"], str(pos))
    page.screenshot(path=out / f"{case}-status-failed.png")
    f.locator("#dlg-x").click()
    tip_after_tap = None
    if width < 700:   # touch: a tap shows no tooltip
        card.locator("button.pill").first.tap()
        tip_after_tap = f.evaluate("document.getElementById('tip').hidden")
        f.locator("#dlg-x").click()
        check(f"{case}: no tooltip after a tap", tip_after_tap is True)
    card.locator("button.install").first.click()
    heads = f.evaluate("[...document.querySelectorAll('#dlg .dsec>h3, #dlg .dsec>summary')].map(h => h.textContent)")
    closed = f.evaluate("(() => { const d = document.querySelector('#dlg details.dsec'); return !!d && !d.open; })()")
    check(f"{case}: installation dialog in sections, changelog collapsed",
          heads == ["Device", "Firmware", "Before installing", "Start", "Changelog"] and closed, f"{heads} {closed}")
    page.screenshot(path=out / f"{case}-install-dialog.png")
    f.locator("#dlg-btns button", has_text="Cancel").click()
    if width < 700:   # phone tile: lines, flush button rows, Details button
        row = card.locator("tr", has_text="Attic fan")
        if not row.locator("td.c-details details").evaluate("d => d.open"):
            row.locator("td.c-details summary").click()
        row.locator(".act-strip.labeled").wait_for()
        geo = row.evaluate("""tr => { const r = e => e.getBoundingClientRect(), mid = e => r(e).top + r(e).height / 2;
          const q = s => tr.querySelector(s), strip = q('.act-strip.labeled'), buttons = [...strip.children];
          const rows = {}; buttons.forEach(b => { const t = Math.round(r(b).top); rows[t] = Math.max(rows[t] || 0, r(b).right); });
          return {check: Math.abs(mid(q('td.c-select input')) - mid(q('.name'))), menu: Math.abs(mid(q('td.c-menu button svg')) - mid(q('.name'))),
            status: Math.abs(mid(q('.status-cell .pill')) - mid(q('td.c-firmware .nowrap'))),
            ip: Math.abs(mid(q('td.c-ip a')) - mid(q('.shelly-name'))) < 4 && r(q('td.c-ip a')).right > r(q('.shelly-name')).right,
            details: {h: Math.round(r(q('td.c-details summary')).height), w: Math.round(r(q('td.c-details summary')).width),
                      full: Math.round(r(tr).width - r(q('td.c-details summary')).width),
                      border: getComputedStyle(q('td.c-details summary')).borderTopStyle},
            flush: Object.values(rows).map(x => Math.round(r(strip).right - x)),
            chevron: getComputedStyle(q('td.c-details summary'), '::after').borderRightStyle,
            top: Math.round(r(q('.name')).top - r(tr).top), bottom: Math.round(r(tr).bottom - r(q('dl.tile-kv')).bottom)}; }""")
        check(f"{case}: tile – checkbox and menu on the name line, IP right of the Shelly name, status on the firmware line",
              geo["check"] < 2 and geo["menu"] < 2 and geo["status"] < 2 and geo["ip"], str(geo))
        # Details: tonal button without line, 28 px, full content width (tile padding 12 px each side)
        det = geo["details"]
        check(f"{case}: tile – Details as tonal 28 px button over the content width",
              det["h"] == 28 and det["border"] == "none" and det["full"] <= 24, str(det))
        check(f"{case}: tile – every button row flush with the content width", all(x <= 1 for x in geo["flush"]), str(geo["flush"]))
        check(f"{case}: tile – details chevron, padding top = bottom", geo["chevron"] == "solid" and abs(geo["top"] - geo["bottom"]) <= 3,
              str(geo))
        row.screenshot(path=out / f"{case}-tile.png")
        row.locator("td.c-details summary").click()


# Running installations played by a route: one device per step of the status pill
STEPS = [
    {"step": "backup", "n": 1, "of": 6, "seconds": 4, "usual": 60, "late": False, "give_up": None, "attempt": None,
     "attempts": None, "rssi": None},
    {"step": "precheck", "n": 3, "of": 6, "seconds": 24, "usual": 5, "late": True, "give_up": 60, "attempt": 3,
     "attempts": 5, "rssi": -84},
    # Second pass of a two-step update: "Installing again …", the progress of the first pass ignored
    {"step": "install", "n": 4, "of": 6, "seconds": 40, "usual": 150, "late": False, "give_up": 180, "attempt": None,
     "attempts": None, "rssi": None, "second_pass": True},
    {"step": "verify", "n": 6, "of": 6, "seconds": 34, "usual": 30, "late": True, "give_up": 90, "attempt": None,
     "attempts": None, "rssi": None},
]


def _install_steps(c):
    """Status pill of a running installation: the step as text, blue with a spinner,
    yellow while it takes longer than usual; the tooltip (phones: the device details)
    explains the step, the time, the limit, the Wi-Fi signal and the versions. The second pass of
    a two-step update reads "Installing again …" without a percentage and adds its line."""
    case, f, page, out, width = c.case, c.f, c.page, c.out, c.width
    names = []

    def state(route):
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
        s = route.fetch(headers=headers).json()
        ready = [d for d in s["devices"] if d["status"] == "ready" and not d.get("planned") and not d.get("beta")]
        for d, step in zip(ready, STEPS, strict=False):
            d.update(status="installing", installing=True, install_step=step, ota_progress=42 if step["step"] == "install" else None)
            names.append(d["name"])
        route.fulfill(json=s)

    page.route("**/api/state", state)
    refresh_state(page, f)
    pills = {}
    for name in names[:len(STEPS)]:
        pill = f.locator("#dev-cards tr", has_text=name).first.locator(".status-cell .pill")
        pills[name] = (pill.inner_text().strip(), pill.get_attribute("class"), pill.locator(".spinner").count())
    # The demo has three ready devices: the first three steps are shown
    texts = [p[0] for p in pills.values()]
    check(f"{case}: install steps – pill texts", len(texts) >= 3
          and texts == ["Backup …", "Waiting for device …", "Installing again …", "Verifying …"][:len(texts)], str(pills))
    late = [("p-late" in p[1]) for p in pills.values()]
    check(f"{case}: install steps – yellow only when late, spinner", late == [False, True, False, True][:len(late)]
          and all("p-step" in p[1] and p[2] == 1 for p in pills.values()), str(pills))
    tones = f.evaluate("""() => { const root = getComputedStyle(document.documentElement), v = n => root.getPropertyValue(n).trim();
      return {primary: v('--primary-color'), warning: v('--warning-color'),
        pills: [...document.querySelectorAll('#dev-cards .status-cell .pill.p-step')].map(p => getComputedStyle(p).getPropertyValue('--tone').trim())}; }""")
    want = [tones["warning"] if x else tones["primary"] for x in late]
    check(f"{case}: install steps – primary colour, warning colour when late", tones["pills"] == want, str(tones))
    page.screenshot(path=out / f"{case}-install-steps.png")
    waiting = f.locator("#dev-cards tr", has_text=names[1]).first.locator(".status-cell .pill")
    if width > 700:
        waiting.hover()
        wait_until(lambda: tip_text(f))
        tip = tip_text(f) or ""
        # The seconds count on in the browser from the value of the state (24 s here)
        quiet = re.search(r"No answer for (\d+) s – longer than expected \(usually under 5 s\)", tip)
        check(f"{case}: install steps – tooltip lines", bool(quiet) and int(quiet.group(1)) >= 24 and all(x in tip for x in (
            "Step 3 of 6: checking the Shelly before the update command",
            "Attempt 3 of 5 · the app gives up after 60 s", "Wi-Fi signal at the start: −84 dBm (weak)", "Target: ")), tip)
        page.screenshot(path=out / f"{case}-install-steps-tip.png")
        page.mouse.move(0, 0)
        f.locator("#dev-cards tr", has_text=names[2]).first.locator(".status-cell .pill").hover()
        wait_until(lambda: "two-step" in (tip_text(f) or ""))
        tip = tip_text(f) or ""
        lines = tip.split("\n")
        running = re.fullmatch(r"Running for (\d+) s \(usually under 150 s\)", lines[1]) if len(lines) > 1 else None
        check(f"{case}: install steps – second pass lines in order", len(lines) >= 5 and running and int(running.group(1)) >= 40
            and lines[0] == "Step 4 of 6: the Shelly installs the update a second time (two-step update)"
            and lines[2].startswith("Two-step update: the Shelly restarted on ")
            and lines[2].endswith(" and installs the update again. Do not switch it off.")
            and lines[3].startswith("Installed: ") and lines[4].startswith("Target: "), tip)
        page.mouse.move(0, 0)
    else:
        waiting.click()
        f.locator("#dlg").wait_for()
        body = dialog(f)["body"]
        check(f"{case}: install steps – phone details show the step lines", "Step 3 of 6" in body and "Attempt 3 of 5" in body, body[:300])
        page.screenshot(path=out / f"{case}-install-steps-details.png")
        page.keyboard.press("Escape")
    page.unroute("**/api/state")
    refresh_state(page, f)


def _download_line(c):
    """Line "Download server" of the installation dialog: green with the date after a complete
    download by this Shelly (demo: Kitchen light) or another one (Heat pump sees Hall's), for
    several devices "A Shelly …"; without any download and test the yellow line, and so after a failed test
    newer than the download; "Test now" on each."""
    case, f, page = c.case, c.f, c.page

    def line(name=None):
        if name:
            row = f.locator("#dev-cards tr", has_text=name).first
            row.scroll_into_view_if_needed()
            row.locator("button.install").click()
        f.locator("#dlg-body .prechk").wait_for()
        li = f.locator("#dlg-body .prechk > li", has_text="Download server")
        got = (li.get_attribute("class"), li.inner_text(), li.locator("button", has_text="Test now").count()) if li.count() == 1 else None
        f.locator("#dlg-btns button", has_text="Cancel").click()
        return got

    date = r"\d{4}-\d\d-\d\d \d\d:\d\d"
    own, other = line("Kitchen light"), line("Heat pump")
    check(f"{case}: download line – this Shelly loaded, green, Test now", bool(own) and own[0] == "ok" and own[2] == 1
          and re.search(rf"This Shelly loaded from the server on {date}\.", own[1]), str(own))
    check(f"{case}: download line – another Shelly loaded, green, Test now", bool(other) and other[0] == "ok" and other[2] == 1
          and re.search(rf"Another Shelly loaded from the server on {date}\.", other[1]), str(other))
    updates = f.locator("#dev-cards .card[data-section=updates]")
    every = updates.locator(".card-head input[type=checkbox]")
    every.check()
    updates.locator(".card-head button", has_text="Review & install").click()
    several = line()
    every.uncheck()
    check(f"{case}: download line – several devices: a Shelly loaded", bool(several) and several[0] == "ok"
          and re.search(rf"A Shelly loaded from the server on {date}\.", several[1]), str(several))

    failed = {}   # empty: no download and no test with the current address; else this newer failed test

    def state(route):
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
        s = route.fetch(headers=headers).json()
        if failed:
            s.update(connection_test={**failed, "url": s["download_base"]["url"]})
        else:
            s.update(last_download=None, connection_test=None)
            for d in s["devices"]:
                d["served_ok"] = None
        try:
            route.fulfill(json=s)
        except PlaywrightError:   # the app dropped this poll for a newer one while it was fetched
            pass

    page.route("**/api/state", state)
    refresh_state(page, f)
    untested = line("Kitchen light")
    check(f"{case}: download line – yellow without a download or test", bool(untested) and untested[0] == "warn" and untested[2] == 1
          and "The connection was not tested yet." in untested[1], str(untested))
    failed.update(ok=False, at=4102444800, device="Hall", error="Timeout")   # 2100-01-01: newer than every download
    refresh_state(page, f)
    newer = line("Kitchen light")
    check(f"{case}: download line – a newer failed test wins over the download (yellow)", bool(newer) and newer[0] == "warn"
          and newer[2] == 1 and "The last connection test failed." in newer[1], str(newer))
    page.unroute("**/api/state")
    refresh_state(page, f)


def _test_now_device(c):
    """"Test now" of the line "Download server" in the installation dialog: one device that can
    run the test (demo: Kitchen light) is preselected in "Test device" (still changeable); several
    devices, or one that is not in test_devices (state faked), keep "Automatic"."""
    case, f, page = c.case, c.f, c.page

    def picked(name=None):
        if name:
            row = f.locator("#dev-cards tr", has_text=name).first
            row.scroll_into_view_if_needed()
            row.locator("button.install").click()
        f.locator("#dlg-body .prechk > li", has_text="Download server").locator("button", has_text="Test now").click()
        select = f.locator("#dlg-body select")
        select.wait_for()
        got = select.evaluate("s => ({value: s.value, text: s.selectedOptions[0].textContent, options: s.options.length})")
        f.locator("#dlg-btns button", has_text="Cancel").click()
        return got

    one = picked("Kitchen light")
    check(f"{case}: Test now – one device preselected", one["value"] != "" and one["text"].startswith("Kitchen light")
          and one["options"] > 2, str(one))
    updates = f.locator("#dev-cards .card[data-section=updates]")
    every = updates.locator(".card-head input[type=checkbox]")
    every.check()
    updates.locator(".card-head button", has_text="Review & install").click()
    several = picked()
    every.uncheck()
    check(f"{case}: Test now – several devices: Automatic", several["value"] == "" and several["text"].startswith("Automatic"),
          str(several))

    def state(route):   # Kitchen light cannot run the test now
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
        s = route.fetch(headers=headers).json()
        kitchen = next(d["id"] for d in s["devices"] if d["name"] == "Kitchen light")
        s["test_devices"] = [x for x in s["test_devices"] if x != kitchen]
        try:
            route.fulfill(json=s)
        except PlaywrightError:   # the app dropped this poll for a newer one while it was fetched
            pass

    page.route("**/api/state", state)
    refresh_state(page, f)
    absent = picked("Kitchen light")
    check(f"{case}: Test now – device not in test_devices: Automatic", absent["value"] == "" and absent["text"].startswith("Automatic"),
          str(absent))
    page.unroute("**/api/state")
    refresh_state(page, f)


# Fourth common cause of a device that did not answer (firmware 1.7.1 pings its gateway)
GATEWAY_CAUSE = ("The router blocks pings (ICMP) or isolates Wi-Fi clients: since firmware 1.7.1 a Shelly pings its gateway "
                 "and drops off Wi-Fi when it gets no answer.")
CERT_PILL_JS = """name => { const row = [...document.querySelectorAll('#dev-cards tr')].find(r => r.querySelector('.name')?.textContent === name);
  const p = row && row.querySelector('.status-cell .pill'); if (!p) return null;
  const cs = getComputedStyle(p), root = getComputedStyle(document.documentElement), r = p.getBoundingClientRect();
  const box = (p.closest('.dev-scroll') || p.closest('.card')).getBoundingClientRect();
  return {text: p.textContent, cls: p.className, tag: p.tagName, tone: cs.getPropertyValue('--tone').trim(),
    warning: root.getPropertyValue('--warning-color').trim(), error: root.getPropertyValue('--error-color').trim(),
    animation: cs.animationName, duration: cs.animationDuration, count: cs.animationIterationCount, delay: parseFloat(cs.animationDelay),
    install: row.querySelectorAll('button.install').length, lock: p.querySelectorAll('svg').length,
    inside: r.top - 5 >= box.top && r.bottom + 5 <= box.bottom && r.left - 5 >= box.left && r.right + 5 <= box.right}; }"""


def _open_certificate(f, opener, title):
    """Open a certificate dialog (it reads the certificate first); returns the dialog once its fingerprint is shown."""
    opener.scroll_into_view_if_needed()
    opener.click()
    wait_until(lambda: dialog(f)["title"] == title and "SHA-256" in dialog(f)["body"])
    return dialog(f)


def _https_off(c):
    """HTTPS switched off (demo: Pool pump): red pill with an exclamation mark, no Install, the red
    line above the list (one device: it opens the dialog), "Back to HTTP?" with Close and the red
    button only with the tick; confirming sends confirm and acknowledged and shows the toast."""
    case, f, page, out = c.case, c.f, c.page, c.out
    pool = f.evaluate(CERT_PILL_JS, "Pool pump")
    check(f"{case}: HTTPS switched off – red pill with exclamation mark, no Install", bool(pool) and pool["text"] == "HTTPS switched off"
          and "p-cert-off" in pool["cls"] and pool["tone"] == pool["error"] and pool["lock"] == 1 and pool["install"] == 0, str(pool))
    line = f.locator("#dev-cards button.cert-hint-off")
    check(f"{case}: HTTPS switched off – own red line above the list", line.count() == 1
          and line.inner_text().startswith("1 Shelly no longer answers over HTTPS"), str(line.all_inner_texts()))
    line.click()
    wait_until(lambda: dialog(f)["title"] == "Back to HTTP?")
    d = dialog(f)
    check(f"{case}: Back to HTTP – content", all(x in d["body"] for x in (
        "“Pool pump” refuses HTTPS, but the same Shelly answers over plain HTTP at 192.168.1.14.", "Trusted since 2026-11-30".upper(),
        "Expected after a factory reset", "I understand that the password of this Shelly is then sent unencrypted in my network")), d["body"][:500])
    go = f.locator("#dlg-btns button").last
    check(f"{case}: Back to HTTP – Close, red button disabled until ticked", [b[0] for b in d["buttons"]] == ["Close", "Back to HTTP"]
          and d["buttons"][-1][1] and "danger" in go.get_attribute("class"), str(d["buttons"]))
    f.locator("#dlg-body input[type=checkbox]").check()
    check(f"{case}: Back to HTTP – enabled after the tick", go.is_enabled())
    check(f"{case}: no overflow (Back to HTTP)", f.evaluate(OVERFLOW_JS) <= 0)
    page.screenshot(path=out / f"{case}-certificates-https-off.png")
    sent = []

    def answer(route):
        sent.append(route.request.post_data_json)
        route.fulfill(json={"http": True})

    page.route("**/certificate/http", answer)
    go.click()
    toast = wait_until(lambda: f.evaluate("() => !document.getElementById('dlg').open && document.getElementById('toast').textContent"))
    check(f"{case}: Back to HTTP – sends confirm and acknowledged, toast", sent == [{"confirm": True, "acknowledged": True}]
          and toast == "Pool pump: back to HTTP", f"{sent} {toast}")
    page.unroute("**/certificate/http")


def _certificates(c):
    """Shellys reached over HTTPS (demo: Boiler and Basement not trusted yet, Wallbox meter changed,
    Pool pump with HTTPS switched off): pill (lock, yellow / red, pulsing ring, none under
    reduced motion, not clipped), no Install, the tooltip, the hint line and "Trust n certificates?",
    the dialogs "Trust this certificate?" (tick optional), "Certificate changed" and "Back to HTTP?"
    (tick required), the red line of HTTPS switched off, the row "Certificate" and the head pill of
    the device details, the fourth common cause and the port of "Try again"."""
    case, f, page, out, width = c.case, c.f, c.page, c.out, c.width
    boiler, wallbox = f.evaluate(CERT_PILL_JS, "Boiler"), f.evaluate(CERT_PILL_JS, "Wallbox meter")
    check(f"{case}: certificate pill – yellow “Trust certificate” with lock, no Install", bool(boiler) and boiler["text"] == "Trust certificate"
          and boiler["tag"] == "BUTTON" and "p-cert-untrusted" in boiler["cls"] and boiler["tone"] == boiler["warning"]
          and boiler["lock"] == 1 and boiler["install"] == 0, str(boiler))
    check(f"{case}: certificate pill – red “Certificate changed”", bool(wallbox) and wallbox["text"] == "Certificate changed"
          and "p-cert-changed" in wallbox["cls"] and wallbox["tone"] == wallbox["error"] and wallbox["install"] == 0, str(wallbox))
    check(f"{case}: certificate pill – ring pulses (1.6 s, phase from the clock), not clipped", all(
        p and p["animation"] == "cert-pulse" and p["duration"] == "1.6s" and p["count"] == "infinite" and -1.6 <= p["delay"] <= 0 and p["inside"]
        for p in (boiler, wallbox)), f"{boiler} {wallbox}")
    page.emulate_media(reduced_motion="reduce")
    still = f.evaluate(CERT_PILL_JS, "Boiler")
    page.emulate_media(reduced_motion="no-preference")
    check(f"{case}: certificate pill – no animation under reduced motion", still and still["animation"] == "none", str(still))
    pill = f.locator("#dev-cards tr", has_text="Boiler").first.locator(".status-cell .pill")
    if width > 700:
        pill.scroll_into_view_if_needed()
        pill.hover()
        tip = wait_until(lambda: tip_text(f)) or ""
        check(f"{case}: certificate pill – tooltip with the status and “Click to review”",
              tip.startswith("The Shelly only accepts HTTPS and its certificate is not trusted yet") and tip.endswith("Click to review"), tip)
        page.mouse.move(1, 1)
    # Hint line above the list: two devices not trusted yet (the changed one is not counted) -> "Trust 2 certificates?"
    hint = f.locator("#dev-cards button.cert-hint:not(.cert-hint-off)")
    check(f"{case}: hint line above the list", hint.count() == 1 and hint.inner_text().startswith("2 Shellys need their certificates trusted"),
          hint.all_inner_texts().__str__())
    page.screenshot(path=out / f"{case}-certificates.png")
    hint.click()
    f.locator("#dlg table.cert-table").wait_for()
    d = dialog(f)
    rows = f.locator("#dlg table.cert-table tbody tr").all_inner_texts()
    check(f"{case}: Trust 2 certificates – title, table, buttons", d["title"] == "Trust 2 certificates?" and len(rows) == 2
          and rows[0].startswith("Basement") and "…" in rows[0] and [b[0] for b in d["buttons"]] == ["Cancel", "Trust all 2"], f"{d} {rows}")
    check(f"{case}: Trust all disabled until ticked", d["buttons"][-1][1], str(d["buttons"]))
    f.locator("#dlg-body input[type=checkbox]").check()
    check(f"{case}: Trust all enabled after the tick", not dialog(f)["buttons"][-1][1])
    check(f"{case}: no overflow (Trust 2 certificates)", f.evaluate(OVERFLOW_JS) <= 0)
    page.screenshot(path=out / f"{case}-certificates-bulk.png")
    f.locator("#dlg-btns button", has_text="Cancel").click()
    # "Trust this certificate?": the tick is optional
    d = _open_certificate(f, pill, "Trust this certificate?")
    check(f"{case}: Trust this certificate – content", all(x in d["body"] for x in (
        "“Boiler” (SNSW-001X16EU) only accepts encrypted connections (HTTPS).", "Issued by", "2025-03-01 to 2045-03-01",
        "I have compared the fingerprint with the Shelly (optional but recommended)")), d["body"][:400])
    check(f"{case}: Trust this certificate – enabled without the tick", [b[0] for b in d["buttons"]] == ["Cancel", "Trust certificate"]
          and not d["buttons"][-1][1] and "primary" in f.locator("#dlg-btns button").last.get_attribute("class"), str(d["buttons"]))
    page.screenshot(path=out / f"{case}-certificates-trust.png")
    f.locator("#dlg-btns button", has_text="Cancel").click()
    # "Certificate changed": the tick is required, red button, Close
    d = _open_certificate(f, f.locator("#dev-cards tr", has_text="Wallbox meter").first.locator(".status-cell .pill"), "Certificate changed")
    check(f"{case}: Certificate changed – content", all(x in d["body"] for x in (
        "presents a different certificate than the one you trusted", "Trusted since 2026-11-30".upper(), "Presented now".upper(),
        "2026-12-02 to 2046-12-02", "do not trust it", "I know why the certificate changed")), d["body"][:500])
    go = f.locator("#dlg-btns button").last
    check(f"{case}: Certificate changed – Close, red button disabled until ticked", [b[0] for b in d["buttons"]] == ["Close", "Trust new certificate"]
          and d["buttons"][-1][1] and "danger" in go.get_attribute("class"), str(d["buttons"]))
    f.locator("#dlg-body input[type=checkbox]").check()
    check(f"{case}: Certificate changed – enabled after the tick", go.is_enabled())
    page.screenshot(path=out / f"{case}-certificates-changed.png")
    f.locator("#dlg-btns button", has_text="Close").click()
    _https_off(c)
    # Device details: the head pill and the row "Certificate"
    menu_items(f, "Boiler")
    f.locator("#rowmenu button", has_text="Device details").click()
    f.locator("#dlg .dstatus").wait_for()
    d = dialog(f)
    head = f.locator("#dlg .dstatus .pill")
    check(f"{case}: device details – certificate pill and section", "p-cert-untrusted" in (head.get_attribute("class") or "")
          and "HTTPS CERTIFICATE\nStatus\nNot trusted yet" in d["body"] and "Install update" not in str(d["buttons"]), d["body"][:400])
    f.locator("#dlg-btns button", has_text="Close").click()
    # Not reachable (state faked): four common causes, the port of the origin (Hall: https with a trusted certificate)
    def state(route):
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
        s = route.fetch(headers=headers).json()
        for dev in s["devices"]:
            if dev["name"] in ("Hall", "Kitchen light"):
                dev.update(unreachable=True, status="error", message="Device not reachable")
            if dev["name"] == "Hall":
                dev.update(web_url="https://192.168.1.12/", cert={"state": "trusted", "sha256": "AB:" * 31 + "CD", "since": "2026-11-30", "seen": None})
        route.fulfill(json=s)

    page.route("**/api/state", state)
    refresh_state(page, f)
    notes = {}
    for name in ("Hall", "Kitchen light"):
        menu_items(f, name)
        f.locator("#rowmenu button", has_text="Device details").click()
        f.locator("#dlg .unreach").wait_for()
        notes[name] = (f.locator("#dlg .causes li").all_inner_texts(), f.locator("#dlg .unreach-btn .sub").inner_text(), dialog(f)["body"])
        if name == "Hall":
            page.screenshot(path=out / f"{case}-not-reachable.png")
        with page.expect_response("**/api/state"):   # closing reloads the state: answered before the route goes
            f.locator("#dlg-btns button", has_text="Close").click()
    causes, note, body = notes["Hall"]
    check(f"{case}: not reachable – four causes, the gateway ping last", len(causes) == 4 and causes[-1] == GATEWAY_CAUSE, str(causes))
    check(f"{case}: not reachable – port 443 for HTTPS, certificate trusted", note.startswith("Checks the address, port 443 and the answer time")
          and "HTTPS CERTIFICATE\nStatus\nTrusted since 2026-11-30" in body, f"{note} {body[:300]}")
    check(f"{case}: not reachable – port 80 for HTTP, no certificate", notes["Kitchen light"][1].startswith("Checks the address, port 80 ")
          and "HTTPS CERTIFICATE\nStatus\nNone – the Shelly is reached over HTTP" in notes["Kitchen light"][2], notes["Kitchen light"][1])
    page.unroute("**/api/state")
    refresh_state(page, f)


# Section "HTTPS certificate" of the device details: headings of the dialog, its rows and buttons
CERT_SECTION_JS = """() => { const s = [...document.querySelectorAll('#dlg .dsec')].find(x => x.querySelector('h3')?.textContent === 'HTTPS certificate');
  const heads = [...document.querySelectorAll('#dlg .dsec>h3')].map(h => h.textContent);
  if (!s) return {heads, section: null};
  return {heads, rows: s.querySelector('dl').innerText, mono: !!s.querySelector('dd.mono.sha'),
    buttons: [...s.querySelectorAll('.cert-btns button')].map(b => [b.textContent, b.disabled, b.dataset.tip || ''])}; }"""
# Title icon of the open dialog (class ti-<name>)
TITLE_ICON_JS = "() => [...(document.querySelector('#dlg-title svg')?.classList || [])].find(c => c.startsWith('ti-')) || null"
# Lines of the progress dialog: [state class, title]
STEPS_JS = "() => [...document.querySelectorAll('#dlg .prechk>li')].map(li => [li.className, li.querySelector('strong').textContent])"


# Action icon "HTTPS" per demo device: icon class, strip pill, strip tone, buttons of the section, start of the tooltip
HTTPS_CASES = (("Office desk", "c-good", "Trusted", "t-good", ["Replace certificate", "Remove certificate"], "HTTPS: on – used by the app"),
               ("Boiler", "c-warn", "Trust certificate", "t-warn", [], "HTTPS: on – the certificate is not trusted yet"),
               ("Wallbox meter", "c-warn", "Certificate changed", "t-warn", [], "HTTPS: on – the certificate changed"),
               ("Pool pump", "c-warn", "HTTPS switched off", "t-warn", [], "HTTPS: switched off on the Shelly"),
               ("Bedroom shutter", "c-plain", "Not set up", "t-neutral", ["Set up HTTPS certificate"], "HTTPS: not set up"),
               ("Terrace", "c-warn", "Not used", "t-warn", ["Set up HTTPS certificate"],
                "HTTPS: on on the Shelly – not used by the app, it is reached over HTTP"),
               ("Garden plug", "c-plain", "Not available", "t-off", [], "HTTPS: not available – Gen1 Shellys have no HTTPS"))
# Section "HTTPS certificate" of the open popup: present, its buttons
HTTPS_POPUP_JS = """() => { const s = [...document.querySelectorAll('#dlg .dsec')].find(x => x.querySelector('h3')?.textContent === 'HTTPS certificate');
  const p = document.querySelector('#dlg-body .fstrip .fs-pill');
  return {section: !!s, rows: s ? s.querySelector('dl').innerText : '', buttons: s ? [...s.querySelectorAll('.cert-btns button')].map(b => b.textContent) : [],
    others: document.querySelectorAll('#dlg .dsec').length, pillButton: !!p && p.tagName === 'BUTTON'}; }"""


def _https_action(c):
    """Action icon "HTTPS" (certificate) and the row menu entry "HTTPS": colour per state (green trusted,
    yellow to review or on on the Shelly but not used, neutral not set up, greyed out not available),
    tooltip per state; both open the popup "HTTPS – <name>" with the status strip (a certificate to
    review: its pill as the button) and only the section "HTTPS certificate" with its buttons, which
    open the existing dialogs; Set up of a Shelly with HTTPS not used shows the yellow hint in step 1."""
    case, f, page, out, width = c.case, c.f, c.page, c.out, c.width

    def action(name):
        row = f.locator("#dev-cards tr", has_text=name).first
        if width < 700:
            det = row.locator("td.c-details details")
            if not det.evaluate("d => d.open"):
                row.locator("td.c-details summary").click()
            return row.locator(".act-strip.labeled button.act.https")
        return row.locator("td.c-action button.act.https")

    for name, cls, pill, tone, buttons, tip in HTTPS_CASES:
        icon = action(name)
        icon.scroll_into_view_if_needed()
        klass, label = icon.get_attribute("class"), icon.get_attribute("aria-label") or ""
        path = icon.locator("path").get_attribute("d")
        check(f"{case}: HTTPS icon of {name} – {cls}, tooltip", cls in klass and label.startswith(tip) and path.startswith("M4,3C2.89,3")
              and (icon.get_attribute("aria-disabled") == "true") == (pill == "Not available"), f"{klass} {label}")
        for way in ("action", "menu"):
            if way == "action":
                title, strip, body, btns = _popup(f, action(name))
            else:
                items = dict(menu_items(f, name))
                check(f"{case}: row menu of {name} has the enabled entry HTTPS", items.get("HTTPS") is False, str(items))
                f.locator("#rowmenu button", has_text="HTTPS").click()
                f.wait_for_selector("#dlg-body .fstrip")
                d = dialog(f)
                title, body, btns = d["title"], d["body"], d["buttons"]
                strip = f.evaluate("() => { const s = document.querySelector('#dlg-body .fstrip'), p = s.querySelector('.fs-pill');"
                                   " return {name: s.querySelector('.fs-name').textContent, pill: p ? p.textContent : null, tone: s.className}; }")
            sec = f.evaluate(HTTPS_POPUP_JS)
            check(f"{case}: HTTPS popup of {name} from the {way}", title == f"HTTPS – {name}" and strip and strip["name"] == "HTTPS"
                  and strip["pill"] == pill and tone in strip["tone"] and sec["section"] and sec["others"] == 1 and sec["buttons"] == buttons
                  and sec["pillButton"] == (tone == "t-warn" and not buttons) and [b[0] for b in btns] == ["Close"]
                  and (pill != "Not available" or "Gen1 Shellys have no HTTPS" in body), f"{title} {strip} {sec} {body[:200]}")
            if way == "action" and name in ("Office desk", "Garden plug"):
                check(f"{case}: no overflow (HTTPS popup)", f.evaluate(OVERFLOW_JS) <= 0)
                page.screenshot(path=out / f"{case}-https-{name.split()[0].lower()}.png")
            f.locator("#dlg-btns button", has_text="Close").click()
    # The buttons of the popup open the existing dialogs
    _popup(f, action("Bedroom shutter"))
    f.locator("#dlg .cert-btns button", has_text="Set up HTTPS certificate").click()
    check(f"{case}: HTTPS popup – Set up opens “Set up HTTPS certificate?”", wait_until(lambda: dialog(f)["title"] == "Set up HTTPS certificate?"))
    f.locator("#dlg-btns button", has_text="Cancel").click()
    # HTTPS on on the Shelly but not used (demo: Terrace): Set up keeps its offer, step 1 has the yellow hint first
    _popup(f, action("Terrace"))
    f.locator("#dlg .cert-btns button", has_text="Set up HTTPS certificate").click()
    wait_until(lambda: dialog(f)["title"] == "Set up HTTPS certificate?")
    boxes = f.locator("#dlg-body .warnbox")
    check(f"{case}: Set up of a Shelly with HTTPS not used – yellow hint first, no tick, Continue enabled", boxes.count() == 2
          and boxes.first.inner_text().strip() == "HTTPS is already on on this Shelly. Setting up replaces its present certificate with one "
          "created by the app." and "danger" not in (boxes.first.get_attribute("class") or "")
          and f.locator("#dlg-body input[type=checkbox]").count() == 0
          and f.locator("#dlg-btns button", has_text="Continue").is_enabled(), str(boxes.all_inner_texts()))
    if width > 700:
        check(f"{case}: no overflow (Set up with HTTPS not used)", f.evaluate(OVERFLOW_JS) <= 0)
        page.screenshot(path=out / f"{case}-https-unused-setup.png")
    f.locator("#dlg-btns button", has_text="Cancel").click()
    # HTTPS on on the Shelly but no set-up offer (state faked: Terrace ignored): greyed out "Not available"
    # with its reason, not "Not used"

    def ignored(route):
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
        s = route.fetch(headers=headers).json()
        for dev in s["devices"]:
            if dev["name"] == "Terrace":
                dev.update(ignored=True, cert_offer=None)
        try:
            route.fulfill(json=s)
        except PlaywrightError:   # unrouted (or the poll dropped) while it was fetched
            pass

    page.route("**/api/state", ignored)
    refresh_state(page, f)
    icon = action("Terrace")
    icon.scroll_into_view_if_needed()
    klass, label = icon.get_attribute("class") or "", icon.get_attribute("aria-label") or ""
    check(f"{case}: HTTPS icon of an ignored Shelly with HTTPS on – greyed out, not “Not used”", "c-plain" in klass and "c-warn" not in klass
          and icon.get_attribute("aria-disabled") == "true" and label == "HTTPS: not available – the device is ignored", f"{klass} {label}")
    title, strip, body, btns = _popup(f, icon)
    sec = f.evaluate(HTTPS_POPUP_JS)
    check(f"{case}: HTTPS popup of an ignored Shelly with HTTPS on – “Not available” with its reason", strip and strip["pill"] == "Not available"
          and "t-off" in strip["tone"] and "HTTPS: not available – the device is ignored" in body and sec["buttons"] == [],
          f"{strip} {sec} {body[:200]}")
    f.locator("#dlg-btns button", has_text="Close").click()
    page.unroute("**/api/state")
    refresh_state(page, f)
    _popup(f, action("Office desk"))
    f.locator("#dlg .cert-btns button", has_text="Remove certificate").click()
    check(f"{case}: HTTPS popup – Remove opens “Remove HTTPS certificate?”", wait_until(lambda: dialog(f)["title"] == "Remove HTTPS certificate?"))
    f.locator("#dlg-btns button", has_text="Cancel").click()
    if width < 700:   # close the tile details opened here
        for name, *_rest in HTTPS_CASES:
            row = f.locator("#dev-cards tr", has_text=name).first
            if row.locator("td.c-details details").evaluate("d => d.open"):
                row.locator("td.c-details summary").click()


def _cert_details(f, name):
    """Open the device details of name; returns the section "HTTPS certificate" (CERT_SECTION_JS). A list
    drawn anew meanwhile (a new state after a job) is waited for once."""
    try:
        menu_items(f, name)
    except PlaywrightError:
        getattr(f, "page", f).wait_for_timeout(500)
        menu_items(f, name)
    f.locator("#rowmenu button", has_text="Device details").click()
    f.locator("#dlg .dstatus").wait_for()
    return f.evaluate(CERT_SECTION_JS)


def _cert_open(f, name, button, title):
    """Open the device details of name and click a button of its section; returns the dialog once it shows title."""
    _cert_details(f, name)
    f.locator("#dlg .cert-btns button", has_text=button).click()
    wait_until(lambda: dialog(f)["title"] == title)
    return dialog(f)


def _cert_job(c, name, button, title, tick, go):
    """Start a certificate job of name through both steps (button of the section, Continue, tick,
    the red button); returns once the progress dialog shows its steps."""
    f = c.f
    _cert_open(f, name, button, title)
    f.locator("#dlg-btns button", has_text="Continue").click()
    wait_until(lambda: tick in dialog(f)["body"])
    f.locator("#dlg-body input[type=checkbox]").check()
    f.locator("#dlg-btns button", has_text=go).click()
    wait_until(lambda: len(f.evaluate(STEPS_JS)) >= 2 and [b[0] for b in dialog(f)["buttons"]] == ["Close"])


def _cert_result(f, timeout=25):
    """Wait until the progress dialog shows its result (no check list any more); returns the dialog."""
    wait_until(lambda: not f.evaluate(STEPS_JS) and dialog(f)["title"], timeout=timeout)
    return dialog(f)


# Server text of a blocker of the certificate actions (manager_checks.CERT_JOB_RUNNING) and its German translation
CERT_JOB_RUNNING = "Another certificate action is running – wait until it has ended"
CERT_JOB_RUNNING_DE = "Eine andere Zertifikatsaktion läuft – warte, bis sie beendet ist"
# Server texts of a failed certificate job (manager_installs)
CERT_MISMATCH = "The Shelly presents a different certificate than the one just created – nothing was pinned"
CERT_TIMEOUT = "The Shelly did not answer over HTTPS after its restart – nothing was pinned; check it again later"
# Browser storage key of the language choice (i18n.js)
LANGUAGE_KEY = "shelly-firmware-manager:language"
# Browser storage key of the certificate job a tab started (certificates.js JOB_KEY, sessionStorage)
CERT_JOB_KEY = "shelly-firmware-manager:cert-job"
# Toast shown now (null while hidden)
TOAST_JS = "() => { const t = document.getElementById('toast'); return !t.hidden && t.textContent || null; }"


def _cert_blocked(route):
    """State with the server's blocker text in cert_blocker of Office desk."""
    headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
    s = route.fetch(headers=headers).json()
    for dev in s["devices"]:
        if dev["name"] == "Office desk":
            dev["cert_blocker"] = CERT_JOB_RUNNING
    try:
        route.fulfill(json=s)
    except PlaywrightError:   # unrouted (or the poll dropped) while it was fetched
        pass


def _cert_blocked_german(c):
    """The blocker tooltip of the certificate buttons in German (own page with the stored language choice)."""
    script = f"localStorage.setItem({json.dumps(LANGUAGE_KEY)}, {json.dumps(json.dumps('de'))})"
    ctx, page, f, _errors = open_page(c.page.context.browser, FEATURES, c.width, "light", False, ignore=("/health",), init=script)
    page.route("**/api/state", _cert_blocked)
    refresh_state(page, f)
    button = f.locator('button[aria-label="Aktionen für Office desk"]').first
    button.scroll_into_view_if_needed()
    page.wait_for_timeout(300)
    button.click()
    f.locator("#rowmenu button", has_text="Gerätedetails").click()
    f.locator("#dlg .cert-btns button").first.wait_for()
    tips = [b.get_attribute("data-tip") for b in f.locator("#dlg .cert-btns button").all()]
    check(f"{c.case}: certificate blocker translated (German)", tips and all(t == f"Nicht verfügbar – {CERT_JOB_RUNNING_DE}" for t in tips), str(tips))
    ctx.close()


# Sentence of "Remove HTTPS certificate?" step 1 for a Shelly with a password (certificates.js)
PASSWORD_SENTENCE = "The password of the Shelly then travels unencrypted in your network."
# Hints of the result of a setup or replacement (certificates.js showResult)
HA_HINTS = ("The Shelly keeps HTTP on: Home Assistant keeps using HTTP, only this app uses HTTPS with the trusted certificate.",
            "Tip: “Reconfigure” the Shelly integration with port 443 and “Verify SSL certificate” off – encrypted, no certificate check.")


def _remove_password(c):
    """"Remove HTTPS certificate?" step 1, line "Shelly without a factory certificate": the sentence on the
    unencrypted password only for a device with a password – stored in the app (password_set) or
    protection on (auth_enabled); state faked for Office desk."""
    case, f, page = c.case, c.f, c.page

    def faked(field):   # state handler with field on (a handler with a second argument would get the request)
        def state(route):
            headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
            s = route.fetch(headers=headers).json()
            for dev in s["devices"]:
                if dev["name"] == "Office desk":
                    dev.update({"password_set": False, "auth_enabled": False, "cert_blocker": None, field: True})
            try:
                route.fulfill(json=s)
            except PlaywrightError:   # unrouted (or the poll dropped) while it was fetched
                pass
        return state

    for field in ("password_set", "auth_enabled"):
        page.route("**/api/state", faked(field))
        try:
            refresh_state(page, f)
            _cert_open(f, "Office desk", "Remove certificate", "Remove HTTPS certificate?")
            after = f.locator("#dlg ul.cert-after > li.warn").all_inner_texts()
            check(f"{case}: Remove – step 1: password sentence with {field}", len(after) == 2 and PASSWORD_SENTENCE in after[1], str(after))
            f.locator("#dlg-btns button", has_text="Cancel").click()
        finally:
            page.unroute("**/api/state")
    refresh_state(page, f)


def _cert_faked(c):
    """Certificate jobs on a faked server (every viewport; the demo's devices are not changed): the
    start routes answer {"started": true}, the state carries the faked cert_job, the close route
    is counted. A setup closed before the state named the job still ends with the error toast
    and the close; a replacement survives a reload of the page (the progress opens again by
    itself) and fails with the device named first and the hint of a replacement; a setup that
    timed out shows its hint; a replacement that worked shows the new certificate and the hints on
    HTTP and Home Assistant; a removal shows two steps and, with a factory certificate afterwards,
    the blue "Review certificate" that opens "Trust this certificate?"; a removal that ended on HTTP
    (the device no longer shows HTTPS switched off) shows "HTTPS off" with Close only."""
    case, f, page, out = c.case, c.f, c.page, c.out
    fake = {"job": None}
    closed = []

    def state(route):
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
        s = route.fetch(headers=headers).json()
        s["cert_job"] = dict(fake["job"]) if fake["job"] else None
        try:
            route.fulfill(json=s)
        except PlaywrightError:   # unrouted (or the poll dropped) while it was fetched
            pass

    def close(route):
        closed.append(route.request.url)
        fake["job"] = fake["job"] if fake["job"] and not fake["job"]["finished"] else None
        route.fulfill(json={"closed": True})

    ids = f.evaluate("async () => Object.fromEntries((await (await fetch('api/state')).json()).devices.map(d => [d.name, d.id]))")
    page.route("**/api/state", state)
    page.route("**/certificate/create", lambda r: r.fulfill(json={"started": True}))
    page.route("**/certificate/remove", lambda r: r.fulfill(json={"started": True}))
    page.route("**/certificate/close", close)
    page.route("**/certificate/probe", lambda r: r.fulfill(json={"state": "untrusted", "seen": {
        "sha256": ":".join(["AB"] * 32), "issuer": "CN=Shelly Device CA, O=Allterco Robotics", "not_before": "2026-01-01", "not_after": "2036-01-01"}}))

    def job(name, kind, **fields):
        return {"id": ids[name], "device": name, "kind": kind, "step": "send", "finished": False, "ok": False, "error": None, "sha256": None,
                "not_before": None, "not_after": None, "after": None, **fields}

    try:
        # Setup closed before the state named the job: the toast still comes at its end, then the job is closed
        _cert_job(c, "Bedroom shutter", "Set up HTTPS certificate", "Set up HTTPS certificate?", "I understand that the key", "Set up certificate")
        f.locator("#dlg-btns button", has_text="Close").click()
        stored = wait_until(lambda: f.evaluate(f"() => JSON.parse(sessionStorage.getItem({json.dumps(CERT_JOB_KEY)}))"), timeout=5)
        check(f"{case}: job closed before the state named it – remembered by the device ID", stored == {"id": ids["Bedroom shutter"], "toast": True},
              str(stored))
        fake["job"] = job("Bedroom shutter", "setup", step="restart")
        refresh_state(page, f)
        fake["job"] = job("Bedroom shutter", "setup", step="restart", finished=True, error=CERT_TIMEOUT)
        refresh_state(page, f)
        toast = wait_until(lambda: f.evaluate(TOAST_JS), timeout=5)
        check(f"{case}: closed early – error toast at the end, job closed", toast == f"Bedroom shutter: certificate action failed – {CERT_TIMEOUT}"
              and wait_until(lambda: len(closed) == 1, timeout=5), f"{toast} {closed}")
        # Replace, the page loaded anew while it runs: the progress opens again by itself, then the error with the device first
        fake["job"] = None
        _cert_job(c, "Office desk", "Replace certificate", "Replace HTTPS certificate?", "Replace the existing certificate", "Replace certificate")
        fake["job"] = job("Office desk", "replace", step="send")
        with f.expect_navigation():
            f.evaluate("() => { setTimeout(() => location.reload(), 0); }")
        f.wait_for_selector("#dev-cards table")
        reopened = wait_until(lambda: dialog(f)["title"] == "Replace HTTPS certificate?" and len(f.evaluate(STEPS_JS)) == 4, timeout=10)
        steps = f.evaluate(STEPS_JS)
        check(f"{case}: reload while the job runs – the progress opens again", reopened and steps[1] == ["run", "Send both to the Shelly"]
              and "Over HTTPS to" in dialog(f)["body"], str(steps))
        check(f"{case}: no overflow (certificate progress)", f.evaluate(OVERFLOW_JS) <= 0)
        page.screenshot(path=out / f"{case}-cert-progress-faked.png")
        fake["job"] = job("Office desk", "replace", step="verify", finished=True, error=CERT_MISMATCH)
        d = _cert_result(f, timeout=10)
        check(f"{case}: replace failed – device named first, hint of a replacement", d["title"] == "Replace HTTPS certificate?"
              and f"“Office desk”: {CERT_MISMATCH}" in d["body"]
              and "The Shelly now presents another certificate; review it in its status (“Certificate changed”)." in d["body"]
              and "TLS configuration" not in d["body"], d["body"])
        page.screenshot(path=out / f"{case}-cert-replace-failed.png")
        with page.expect_request("**/certificate/close"):
            f.locator("#dlg-btns button", has_text="Close").click()
        # Setup that timed out: its hint
        _cert_job(c, "Bedroom shutter", "Set up HTTPS certificate", "Set up HTTPS certificate?", "I understand that the key", "Set up certificate")
        fake["job"] = job("Bedroom shutter", "setup", step="restart", finished=True, error=CERT_TIMEOUT)
        d = _cert_result(f, timeout=10)
        check(f"{case}: setup timed out – device named first and its hint", f"“Bedroom shutter”: {CERT_TIMEOUT}" in d["body"]
              and "if it answers over HTTPS, the app asks you to trust its certificate." in d["body"], d["body"])
        with page.expect_request("**/certificate/close"):
            f.locator("#dlg-btns button", has_text="Close").click()
        # Replacement that worked: the new certificate, the hints on HTTP and Home Assistant, Close only
        _cert_job(c, "Office desk", "Replace certificate", "Replace HTTPS certificate?", "Replace the existing certificate", "Replace certificate")
        fake["job"] = job("Office desk", "replace", step="verify", finished=True, ok=True, sha256="ab" * 32, not_before="2026-12-13",
                          not_after="2036-12-13")
        d = _cert_result(f, timeout=10)
        check(f"{case}: replace – result with the new certificate and the Home Assistant hints",
              "“Office desk” now presents its new certificate. The app trusts only the new one." in d["body"]
              and "2026-12-13 to 2036-12-13" in d["body"] and all(h in d["body"] for h in HA_HINTS) and [b[0] for b in d["buttons"]] == ["Close"],
              d["body"])
        page.screenshot(path=out / f"{case}-cert-replaced-faked.png")
        with page.expect_request("**/certificate/close"):
            f.locator("#dlg-btns button", has_text="Close").click()
        # Removal that ended on HTTP: the server went straight back to HTTP – "HTTPS off", Close only
        _cert_job(c, "Office desk", "Remove certificate", "Remove HTTPS certificate?", "Remove the certificate and no longer trust it",
                  "Remove certificate")
        fake["job"] = job("Office desk", "remove", step="restart", finished=True, ok=True, after="http")
        d = _cert_result(f, timeout=10)
        check(f"{case}: remove – ended on HTTP: HTTPS off, Close only", "Certificate removed. HTTPS is now off on “Office desk”; the app "
              "reaches the Shelly over plain HTTP at 192.168.1.15 again." in d["body"] and [b[0] for b in d["buttons"]] == ["Close"]
              and f.evaluate(TITLE_ICON_JS) == "ti-delete", str(d))
        with page.expect_request("**/certificate/close"):
            f.locator("#dlg-btns button", has_text="Close").click()
        # Removal: two steps; a factory certificate afterwards – blue "Review certificate" opens "Trust this certificate?"
        _cert_job(c, "Office desk", "Remove certificate", "Remove HTTPS certificate?", "Remove the certificate and no longer trust it",
                  "Remove certificate")
        fake["job"] = job("Office desk", "remove", step="restart")
        steps = wait_until(lambda: (s := f.evaluate(STEPS_JS)) and s[1][0] == "run" and s, timeout=10)
        check(f"{case}: remove – two steps, the restart running", steps
              and [s[1] for s in steps] == ["Remove the certificate from the Shelly", "Restart the Shelly"] and steps[0][0] == "ok"
              and "Then read what it presents: its factory certificate or plain HTTP" in dialog(f)["body"], str(steps))
        page.screenshot(path=out / f"{case}-cert-remove-progress.png")
        fake["job"] = job("Office desk", "remove", step="restart", finished=True, ok=True, after="factory")
        d = _cert_result(f, timeout=10)
        check(f"{case}: remove – factory certificate afterwards, blue Review certificate",
              "Certificate removed. “Office desk” fell back to its factory certificate" in d["body"]
              and [b[0] for b in d["buttons"]] == ["Close", "Review certificate"]
              and "primary" in f.locator("#dlg-btns button").last.get_attribute("class") and f.evaluate(TITLE_ICON_JS) == "ti-delete", str(d))
        page.screenshot(path=out / f"{case}-cert-removed-factory.png")
        with page.expect_request("**/certificate/close"):
            f.locator("#dlg-btns button", has_text="Review certificate").click()
        check(f"{case}: Review certificate opens Trust this certificate?", wait_until(lambda: dialog(f)["title"] == "Trust this certificate?"
              and "Trust certificate" in [b[0] for b in dialog(f)["buttons"]], timeout=10), str(dialog(f)))
        f.locator("#dlg-x").click()
        check(f"{case}: certificate jobs forgotten in the tab", f.evaluate(f"() => sessionStorage.getItem({json.dumps(CERT_JOB_KEY)})") is None)
    finally:
        fake["job"] = None
        for url in ("**/certificate/create", "**/certificate/remove", "**/certificate/close", "**/certificate/probe"):
            page.unroute(url)
        page.unroute("**/api/state")
        refresh_state(page, f)


def _cert_actions(c):
    """HTTPS certificate made by the app (demo: Bedroom shutter over HTTP with firmware 2.0.1 and
    a Shelly in memory, Office desk over HTTPS with its trusted factory certificate): the section
    "HTTPS certificate" after "Device" (no row "Certificate" there; HTTP: none, HTTPS: status,
    origin, SHA-256 and the buttons), greyed out with the reason as tooltip while cert_blocker names
    one (state faked); "Set up HTTPS certificate?", "Replace HTTPS certificate?" (factory: yellow
    warning, no hint about an unencrypted key) and "Remove HTTPS certificate?" (red trash icon,
    "Afterwards", factory warning): step 1 blue Continue, step 2 the required tick and the red
    button, Back returns. The last viewport runs the jobs on the demo's backend: the first setup
    ends with "different certificate" (error and hint), the second one with the new certificate,
    a replacement closed while it runs ends with a toast, the removal (no factory certificate) goes
    straight back to HTTP: "HTTPS is off" with Close only, the device offers the setup again. Step 1 of
    the removal names the unencrypted password only for a device with a password (_remove_password)."""
    case, f, page, out = c.case, c.f, c.page, c.out
    # Device reached over HTTP: status "None", the setup button; no row "Certificate" in "Device"
    sec = _cert_details(f, "Bedroom shutter")
    body = dialog(f)["body"]
    check(f"{case}: certificate section after Device, HTTP: none and the setup button",
          sec["heads"][-4:] == ["Device", "HTTPS certificate", "History", "Backups"]
          and sec["rows"] == "Status\nNone – the Shelly is reached over HTTP" and sec["buttons"] == [["Set up HTTPS certificate", False, ""]]
          and "Certificate\n" not in body.split("HTTPS CERTIFICATE")[0], str(sec))
    page.screenshot(path=out / f"{case}-cert-section-http.png")
    f.locator("#dlg .cert-btns button").click()
    wait_until(lambda: dialog(f)["title"] == "Set up HTTPS certificate?")
    d = dialog(f)
    check(f"{case}: Set up – step 1: lock, explanation, new certificate, yellow key hint, blue Continue",
          f.evaluate(TITLE_ICON_JS) == "ti-lock" and all(x in d["body"] for x in (
              "The app creates a certificate for “Bedroom shutter” (SNSW-001X16EU), stores it on the Shelly and restarts it.",
              "NEW CERTIFICATE", "Bedroom shutter · 192.168.1.16", "Self-signed, EC P-256", "IP address 192.168.1.16", "10 years",
              "The private key is sent to the Shelly once without encryption", "The app never stores or logs it.",
              "nothing is trusted and the Shelly stays on HTTP"))
          and f.locator("#dlg .warnbox").count() == 1 and [b[0] for b in d["buttons"]] == ["Cancel", "Continue"]
          and "primary" in f.locator("#dlg-btns button").last.get_attribute("class"), d["body"][:600])
    check(f"{case}: no overflow (Set up HTTPS certificate)", f.evaluate(OVERFLOW_JS) <= 0)
    page.screenshot(path=out / f"{case}-cert-setup-1.png")
    f.locator("#dlg-btns button", has_text="Continue").click()
    wait_until(lambda: "I understand that the key is sent unencrypted once" in dialog(f)["body"])
    d = dialog(f)
    go = f.locator("#dlg-btns button").last
    check(f"{case}: Set up – step 2: question, required tick, Back and red button", "Set up the certificate on “Bedroom shutter” now?" in d["body"]
          and [b[0] for b in d["buttons"]] == ["Back", "Set up certificate"] and d["buttons"][-1][1] and "danger" in go.get_attribute("class"),
          str(d))
    check(f"{case}: Set up – step 2: the required tick inside its label", f.locator("#dlg-body label.check input[type=checkbox]").count() == 1)
    f.locator("#dlg-body input[type=checkbox]").check()
    check(f"{case}: Set up – enabled after the tick", go.is_enabled())
    page.screenshot(path=out / f"{case}-cert-setup-2.png")
    f.locator("#dlg-btns button", has_text="Back").click()
    check(f"{case}: Set up – Back returns to step 1", wait_until(lambda: "NEW CERTIFICATE" in dialog(f)["body"]))
    f.locator("#dlg-btns button", has_text="Continue").click()
    wait_until(lambda: "I understand that the key is sent unencrypted once" in dialog(f)["body"])
    f.locator("#dlg-x").click()
    check(f"{case}: Set up – the X of step 2 returns to step 1", wait_until(lambda: "NEW CERTIFICATE" in dialog(f)["body"])
          and dialog(f)["title"] == "Set up HTTPS certificate?")
    f.locator("#dlg-btns button", has_text="Cancel").click()
    # Trusted factory certificate: status, origin, fingerprint, Replace and Remove
    sec = _cert_details(f, "Office desk")
    check(f"{case}: certificate section – trusted factory certificate with Replace and Remove", sec["rows"].startswith(
        "Status\nTrusted since 2026-11-30\nOrigin\nFactory certificate (Shelly)\nSHA-256\n1D:4C:51:F8") and sec["mono"]
          and [b[:2] for b in sec["buttons"]] == [["Replace certificate", False], ["Remove certificate", False]], str(sec))
    page.screenshot(path=out / f"{case}-cert-section-https.png")
    f.locator("#dlg .cert-btns button", has_text="Replace certificate").click()
    wait_until(lambda: dialog(f)["title"] == "Replace HTTPS certificate?")
    d = dialog(f)
    check(f"{case}: Replace – step 1: current and new certificate, factory warning, no key hint", all(x in d["body"] for x in (
        "CURRENT CERTIFICATE", "Issued by\nCN=Shelly Device CA, O=Allterco Robotics", "Trusted since\n2026-11-30", "NEW CERTIFICATE",
        "This is the factory certificate of the Shelly.", "“Remove certificate” brings it back.", "sent over the trusted HTTPS connection"))
          and "without encryption" not in d["body"] and [b[0] for b in d["buttons"]] == ["Cancel", "Continue"], d["body"][:700])
    page.screenshot(path=out / f"{case}-cert-replace-1.png")
    f.locator("#dlg-btns button", has_text="Continue").click()
    wait_until(lambda: "Replace the existing certificate" in dialog(f)["body"])
    d = dialog(f)
    check(f"{case}: Replace – step 2: tick, red Replace certificate", "The certificate trusted since 2026-11-30 is no longer accepted afterwards." in d["body"]
          and [b[0] for b in d["buttons"]] == ["Back", "Replace certificate"] and d["buttons"][-1][1], str(d))
    page.screenshot(path=out / f"{case}-cert-replace-2.png")
    f.locator("#dlg-btns button", has_text="Back").click()
    wait_until(lambda: "CURRENT CERTIFICATE" in dialog(f)["body"])
    f.locator("#dlg-btns button", has_text="Cancel").click()
    d = _cert_open(f, "Office desk", "Remove certificate", "Remove HTTPS certificate?")
    after = f.locator("#dlg ul.cert-after > li.warn").all_inner_texts()
    check(f"{case}: Remove – step 1: trash icon, both outcomes, factory warning", f.evaluate(TITLE_ICON_JS) == "ti-delete"
          and len(after) == 2 and after[0].startswith("Shelly with a factory certificate") and after[1].startswith("Shelly without a factory certificate")
          and "Removing it changes nothing in the end" in d["body"] and "Until you trust it, nothing is checked" in after[0]
          and "Until you confirm" not in d["body"], f"{after} {d['body'][:300]}")
    check(f"{case}: Remove – step 1: straight back to HTTP, no password sentence without a password",
          len(after) == 2 and "HTTPS is off; the app reaches the Shelly over HTTP again." in after[1] and PASSWORD_SENTENCE not in after[1], str(after))
    check(f"{case}: no overflow (Remove HTTPS certificate)", f.evaluate(OVERFLOW_JS) <= 0)
    page.screenshot(path=out / f"{case}-cert-remove-1.png")
    f.locator("#dlg-btns button", has_text="Continue").click()
    wait_until(lambda: "Remove the certificate and no longer trust it" in dialog(f)["body"])
    d = dialog(f)
    check(f"{case}: Remove – step 2: tick, red Remove certificate", "This cannot be undone." in d["body"]
          and [b[0] for b in d["buttons"]] == ["Back", "Remove certificate"] and d["buttons"][-1][1]
          and f.evaluate(TITLE_ICON_JS) == "ti-delete", str(d))
    page.screenshot(path=out / f"{case}-cert-remove-2.png")
    f.locator("#dlg-btns button", has_text="Back").click()
    wait_until(lambda: "AFTERWARDS" in dialog(f)["body"])
    f.locator("#dlg-btns button", has_text="Cancel").click()

    _remove_password(c)
    # cert_blocker (state faked: a server text, translated through serverText): the buttons are greyed out with the reason as tooltip
    page.route("**/api/state", _cert_blocked)
    refresh_state(page, f)
    sec = _cert_details(f, "Office desk")
    check(f"{case}: certificate buttons greyed out with the server's reason", [b[1] for b in sec["buttons"]] == [True, True]
          and all(b[2] == f"Not available – {CERT_JOB_RUNNING}" for b in sec["buttons"]), str(sec["buttons"]))
    with page.expect_response("**/api/state"):   # closing reloads the state: answered before the route goes
        f.locator("#dlg-btns button", has_text="Close").click()
    page.unroute("**/api/state")
    refresh_state(page, f)
    if c.index == 0:
        _cert_blocked_german(c)
    if c.width < 700:   # phone tile: its details show no certificate rows (the section is in the dialog only)
        row = f.locator("#dev-cards tr", has_text="Office desk").first
        row.locator("td.c-details summary").click()
        text = wait_until(lambda: row.locator("td.c-details details[open]").count() and row.locator("td.c-details").inner_text())
        check(f"{case}: phone tile details without certificate rows", text and "Certificate\n" not in text and "SHA-256" not in text
              and "HTTPS certificate" not in text, str(text)[:300])
        row.locator("td.c-details summary").click()
    _cert_faked(c)
    if not c.last:
        return
    # The jobs on the demo's backend. First setup: the Shelly presents another certificate after its restart
    _cert_job(c, "Bedroom shutter", "Set up HTTPS certificate", "Set up HTTPS certificate?", "I understand that the key", "Set up certificate")
    steps = f.evaluate(STEPS_JS)
    check(f"{case}: progress – four steps, the running one with a spinner", [s[1] for s in steps] == [
        "Create key and certificate", "Send both to the Shelly", "Restart the Shelly", "Read the certificate over HTTPS and compare it"]
          and any(s[0] == "run" for s in steps) and "Over HTTP to 192.168.1.16" in dialog(f)["body"], str(steps))
    wait_until(lambda: any(s == ["run", "Restart the Shelly"] for s in f.evaluate(STEPS_JS)), timeout=10)
    page.screenshot(path=out / f"{case}-cert-progress.png")
    d = _cert_result(f)
    check(f"{case}: setup – different certificate: error and hint, nothing pinned", d["title"] == "Set up HTTPS certificate?"
          and "The Shelly presents a different certificate than the one just created – nothing was pinned" in d["body"]
          and "Settings → TLS configuration" in d["body"] and [b[0] for b in d["buttons"]] == ["Close"], str(d))
    page.screenshot(path=out / f"{case}-cert-mismatch.png")
    with page.expect_response("**/certificate/close"):
        f.locator("#dlg-btns button", has_text="Close").click()
    # Second setup: the certificate just created, pinned without the trust dialog
    _cert_job(c, "Bedroom shutter", "Set up HTTPS certificate", "Set up HTTPS certificate?", "I understand that the key", "Set up certificate")
    d = _cert_result(f)
    check(f"{case}: setup – result with the new certificate", "“Bedroom shutter” now answers over HTTPS. The app trusts its new certificate." in d["body"]
          and "Bedroom shutter · 192.168.1.16" in d["body"] and re.search(r"Valid\n\d{4}-\d\d-\d\d to \d{4}-\d\d-\d\d", d["body"])
          and re.search(r"SHA-256\n([0-9A-F]{2}:){31}[0-9A-F]{2}", d["body"]) and all(h in d["body"] for h in HA_HINTS), d["body"])
    page.screenshot(path=out / f"{case}-cert-result.png")
    with page.expect_response("**/certificate/close"):
        f.locator("#dlg-btns button", has_text="Close").click()
    sec = _cert_details(f, "Bedroom shutter")
    check(f"{case}: section after the setup – trusted, created by this app, Replace and Remove",
          sec["rows"].startswith("Status\nTrusted since ") and "Origin\nCreated by this app\nSHA-256\n" in sec["rows"]
          and [b[0] for b in sec["buttons"]] == ["Replace certificate", "Remove certificate"], str(sec))
    f.locator("#dlg-btns button", has_text="Close").click()
    # Replace, the dialog closed while it runs: a toast at its end, the job is closed
    _cert_job(c, "Bedroom shutter", "Replace certificate", "Replace HTTPS certificate?", "Replace the existing certificate", "Replace certificate")
    check(f"{case}: replace – sent over HTTPS", "Over HTTPS to 192.168.1.16" in dialog(f)["body"], dialog(f)["body"][:300])
    f.locator("#dlg-btns button", has_text="Close").click()
    toast = wait_until(lambda: f.evaluate("() => { const t = document.getElementById('toast'); return !t.hidden && t.textContent; }"), timeout=25)
    job = wait_until(lambda: f.evaluate("async () => (await (await fetch('api/state')).json()).cert_job") is None, timeout=5)
    check(f"{case}: replace closed while running – toast at its end, job closed", toast == "Bedroom shutter: certificate replaced" and job, str(toast))
    # Remove: no factory certificate below it – HTTPS is off and the app is straight back on HTTP (Close only)
    _cert_job(c, "Bedroom shutter", "Remove certificate", "Remove HTTPS certificate?", "Remove the certificate and no longer trust it",
              "Remove certificate")
    check(f"{case}: remove – two steps, the restart reads what the Shelly presents", [s[1] for s in f.evaluate(STEPS_JS)] == [
        "Remove the certificate from the Shelly", "Restart the Shelly"]
          and "Then read what it presents: its factory certificate or plain HTTP" in dialog(f)["body"], str(f.evaluate(STEPS_JS)))
    d = _cert_result(f, timeout=30)
    check(f"{case}: remove – HTTPS off, straight back to HTTP, Close only", "Certificate removed. HTTPS is now off on “Bedroom shutter”; the app "
          "reaches the Shelly over plain HTTP at 192.168.1.16 again." in d["body"] and [b[0] for b in d["buttons"]] == ["Close"]
          and f.evaluate(TITLE_ICON_JS) == "ti-delete", str(d))
    page.screenshot(path=out / f"{case}-cert-removed.png")
    with page.expect_response("**/certificate/close"):
        f.locator("#dlg-btns button", has_text="Close").click()
    sec = _cert_details(f, "Bedroom shutter")
    check(f"{case}: after the removal – back on HTTP, the device offers the setup again", sec["rows"] == "Status\nNone – the Shelly is reached over HTTP"
          and [b[0] for b in sec["buttons"]] == ["Set up HTTPS certificate"], str(sec))
    f.locator("#dlg-btns button", has_text="Close").click()


HEALTH_JS = """() => { const s = document.querySelector('#dlg .health'); if (!s) return null;
  const tiles = [...s.querySelectorAll('.health-tile')], r = t => t.getBoundingClientRect();
  return {first: s.previousElementSibling?.classList.contains('dstatus') && s.nextElementSibling?.querySelector('h3')?.textContent === 'Firmware',
    title: s.querySelector('h3').textContent, read: s.querySelector('.health-read').textContent,
    again: s.querySelector('.health-again')?.getAttribute('aria-label') || '', note: s.querySelector('.health-note')?.textContent || '',
    noteWarn: !!s.querySelector('.health-note.warnc > svg'), height: Math.round(r(s.querySelector('.health-body')).height),
    tiles: tiles.map(t => ({label: t.querySelector('.health-label').textContent, value: t.querySelector('strong').textContent,
      sub: t.querySelector('.health-sub')?.textContent || '', tone: t.className.replace('health-tile', '').trim(),
      alarm: !!t.querySelector('strong.health-alarm > svg'), top: Math.round(r(t).top), left: Math.round(r(t).left),
      width: Math.round(r(t).width)}))}; }"""


def _device_health(c):
    """Section "Device health" of the device details (demo values of qa/demo.py HEALTH): first
    section before Firmware, read time and "Read again"; tiles of a normal device (one row on
    the desktop, two columns with a full-width last tile on phones), a weak signal, a reported
    overtemperature, a battery device asleep (no request), a device that does not answer
    ("Not readable", yellow), a running check (state faked: "Not available", no request), the
    reading state of a slow device; not in the phone tile."""
    case, f, page, width = c.case, c.f, c.page, c.width
    asked = []
    page.on("request", lambda r: asked.append(r.url) if r.url.endswith("/health") else None)

    def details(name, ready="#dlg .health-tiles, #dlg .health-note:not(.health-wait)"):
        menu_items(f, name)
        f.locator("#rowmenu button", has_text="Device details").click()
        f.locator("#dlg .dstatus").wait_for()
        if ready:
            f.locator(ready).first.wait_for()
        return f.evaluate(HEALTH_JS)

    def close():
        f.locator("#dlg-btns button", has_text="Close").click()

    h = details("Kitchen light")
    tiles = h["tiles"]
    check(f"{case}: health – first section before Firmware, read time and Read again",
          h["first"] and h["title"] == "Device health" and re.fullmatch(r"Read \d\d:\d\d:\d\d", h["read"]) and h["again"] == "Read again", str(h)[:300])
    check(f"{case}: health – normal device tiles", [(t["label"], t["value"], t["tone"]) for t in tiles]
          == [("Wi-Fi signal", "−58 dBm", "h-ok"), ("Uptime", "12 days 4 h", ""), ("Temperature", "47.2 °C", "")]
          and tiles[0]["sub"] == "good" and re.fullmatch(r"since \d{4}-\d\d-\d\d \d\d:\d\d", tiles[1]["sub"])
          and not any(t["alarm"] for t in tiles), str(tiles))
    if width > 700:
        check(f"{case}: health – one row of equal width", len({t["top"] for t in tiles}) == 1
              and max(t["width"] for t in tiles) - min(t["width"] for t in tiles) <= 1, str(tiles))
    else:
        check(f"{case}: health – two columns, the single last tile spans both", tiles[0]["top"] == tiles[1]["top"] < tiles[2]["top"]
              and tiles[2]["left"] == tiles[0]["left"] and tiles[2]["width"] > tiles[0]["width"] * 1.8, str(tiles))
    page.screenshot(path=c.out / f"{case}-health.png")
    before = len(asked)
    f.locator("#dlg .health-again").click()
    f.locator("#dlg .health-tiles").wait_for()
    check(f"{case}: health – Read again reads once more", len(asked) == before + 1, str(asked[-3:]))
    close()
    tiles = details("Heat pump")["tiles"]
    check(f"{case}: health – weak signal: yellow tile, triangle, sub weak", tiles[0]["value"] == "−84 dBm" and tiles[0]["tone"] == "h-warn"
          and tiles[0]["alarm"] and tiles[0]["sub"] == "weak", str(tiles[:1]))
    close()
    tiles = details("Sauna")["tiles"]
    hot = [t for t in tiles if t["label"] == "Temperature"]
    check(f"{case}: health – overtemperature: red tile, triangle, no text after it", hot and hot[0]["tone"] == "h-err" and hot[0]["alarm"]
          and hot[0]["value"] == "96.8 °C" and hot[0]["sub"] == "", str(hot))
    if c.index == 0:
        page.screenshot(path=c.out / f"{case}-health-overtemp.png")
    close()
    before = len(asked)
    h = details("Doorbell")
    check(f"{case}: health – asleep: note, Read again stays, no request", h["note"] == "The device is asleep. Its values can be read only while it is awake."
          and h["again"] == "Read again" and not h["tiles"] and len(asked) == before, str(h)[:300])
    close()
    h = details("Office desk", "#dlg .health-note.warnc")
    check(f"{case}: health – not readable: yellow line with triangle", h["note"] == "Not readable – Device not reachable: timeout"
          and h["noteWarn"] and h["read"] == "", str(h)[:300])
    close()
    h = details("Hall", "#dlg .health-wait")
    check(f"{case}: health – reading: spinner, one tile row reserved", h["note"] == "Reading …" and h["height"] >= 60, str(h)[:200])
    close()

    def state(route):
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
        s = route.fetch(headers=headers).json()
        for dev in s["devices"]:
            if dev["name"] == "Terrace":
                dev["edit_blocker"] = "checking"
        try:
            route.fulfill(json=s)
        except PlaywrightError:   # unrouted (or the poll dropped) while it was fetched
            pass

    page.route("**/api/state", state)
    refresh_state(page, f)
    before = len(asked)
    h = details("Terrace")
    check(f"{case}: health – during a check: Not available, no request", h["note"] == "Not available – Device is being checked"
          and len(asked) == before, str(h)[:200])
    with page.expect_response("**/api/state"):   # closing reloads the state: answered before the route goes
        close()
    page.unroute("**/api/state")
    refresh_state(page, f)
    if width <= 700:
        check(f"{case}: health – not in the phone tile", f.locator("#dev-cards .health").count() == 0)
