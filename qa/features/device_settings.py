"""Feature suite device_settings: one setting on multiple devices and the views around it
(demo "features" on 8805; every write is answered here, the demo state is not changed):
- Settings tab: cards "Device Settings" (after "Device Passwords"), "Home Assistant" (three
  options, the last two greyed out while the first is off, the three entities) and the row
  "Action icons" of the card "Display" (opens the list of the Devices tab). "Start installations
  with an event": the popup with its required tick, Escape and Cancel take the tick back, the
  save sends it; only a save that switches an option off carries "confirm" (answers played).
- NTP server in the dialog: no devices while the field is empty, a device the user unticked
  stays unticked while the server is typed (also over "already set") and after "Back".
- Dialog "Device settings" from the Settings tab: starts with "Choose action" (nothing else
  shown, Continue greyed out), the switch values unticked and the devices shown once a value
  is chosen; tick list with "already …" and the collapsed "n not possible" (sub line "Gen n",
  lowercase reasons: asleep, not reachable – state faked – and an error of the device itself at
  the last check; a device with an error of the update server stays selectable),
  hints and the yellow Bluetooth proxy box, confirmation with "Back" (ticks kept), "Working on …"
  with a spinner, result with "restart required" and "Restart now" (toast); the dialog is held
  while the run works (X, Escape) and free again after a failed request.
- The progress line of a full check that waits for a running certificate run (state faked).
- "Settings are being changed" as the reason of a greyed-out action icon (state faked).
- The button "Turn off/on on multiple devices" in a single-device popup (preset choice).
- "HTTPS certificate" in the same dialog: list, confirmation with the required tick, progress
  of the run ("device x of n") and its result with the full fingerprints (state faked); the
  reasons of devices not fine at their last check (two of them faked to take a certificate).
- The failure of a single set-up whose certificate was sent: "Certificate sent to the Shelly".
- The log entry of a run (expandable per device) on a desktop and a phone tile.
- Phones: tile buttons follow the chosen action icons; the tab strip scrolls sideways.
- "Set default config" beside "Back up now" (Backups & Config tab): list, password section,
  progress and result with a blue Close, a password that could not be stored (state faked). Devices that cannot keep a default
  configuration: the reason in "n not possible"; the ⋮ menu keeps the entry greyed out with
  it only while a password is stored.
Screenshots <width>-<view>.png go to the shots directory."""

import json
import re
from types import SimpleNamespace

from playwright.sync_api import Error as PlaywrightError

from features.base import (
    FEATURES,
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

SHUTTER, TERRACE, KITCHEN, LIVING, HALL, FRIDGE, GUEST = (f"{i:032x}" for i in (6, 11, 0, 1, 2, 14, 19))
# Devices that cannot keep a default configuration (_dc_devices): firmware 2.2.2 with and without a stored password, battery
LOST, NEVER, BATTERY = "Wallbox meter", "Boiler", "Carport"
SHA_A = ":".join(f"{b:02X}" for b in bytes(range(10, 42)))
SHA_B = ":".join(f"{b:02X}" for b in bytes(range(100, 132)))
SETTINGS = ["NTP server", "Eco mode", "Cloud", "Bluetooth", "Websocket debug log", "Access point", "HTTPS certificate"]
CHOOSE = "Choose action"   # first entry of the setting list opened from the Settings tab
# Reasons of devices not fine at their last check (asleep, marker unreachable, an error of the device itself)
ASLEEP = "battery device asleep – wake it up and check it first"
UNREACHABLE = "not reachable at the last check – check it first"
DEVICE_ERROR = "error at the last check – check it first"
UNSUPPORTED = "not supported by this device"   # skip text of the server (SETTING_TEXTS["unsupported"])
GENERAL = "Every device is set and read back on its own. No device is restarted automatically."
CERT_TIMEOUT = "The Shelly did not answer over HTTPS after its restart – nothing was pinned; check it again later"
JOB_KEY = "shelly-firmware-manager:cert-job"   # sessionStorage key of the certificate job of a tab (certificates.js)
# Per-device results of a faked run of "Device settings" (Eco mode on)
RESULTS = [{"id": KITCHEN, "name": "Kitchen light", "result": "ok", "message": "", "restart_required": True},
           {"id": LIVING, "name": "Living room ceiling with a really long device name", "result": "ok", "message": "",
            "restart_required": False},
           {"id": HALL, "name": "Hall", "result": "error", "message": "Device not reachable: timeout – nothing changed",
            "restart_required": False},
           {"id": SHUTTER, "name": "Bedroom shutter", "result": "skipped", "message": UNSUPPORTED,
            "restart_required": False}]


def _fulfill(route, **answer):
    """Answer a request; a request the page gave up meanwhile (a newer poll) stays as it is."""
    try:
        route.fulfill(**answer)
    except PlaywrightError as err:
        if "already handled" not in str(err) and "closed" not in str(err):
            raise


def _health(d):
    """Fridge not reachable at its last check (marker unreachable; in the demo its error came with
    a failed installation, which does not block): every setting the device has gets the code
    "unreachable", as the server gives it; Fridge and Guest room (address error of the device
    itself, marker device_failed in the demo) could take an HTTPS certificate otherwise."""
    if d["id"] == FRIDGE:
        blockers = d.get("setting_blocker") or {}
        d.update(unreachable=True, health_blocker="unreachable", setting_blocker={
            k: v if v in ("gen1", "unsupported", "ble_auto") else "unreachable" for k, v in blockers.items()})
    if d["id"] in (FRIDGE, GUEST):
        d["cert_offer"] = "setup"


def _fake_state(page, fake, devices=None, edit=None):
    """Answer /api/state with the demo's state plus the values of fake; devices: per device
    ID values merged into that device (both dicts changed by the caller); edit: called with
    every device afterwards."""

    def state(route):
        try:
            headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
            s = route.fetch(headers=headers).json()
        except PlaywrightError:
            return   # page closed or the request given up
        s.update(fake)
        for d in s.get("devices", []):
            d.update((devices or {}).get(d["id"], {}))
            if edit:
                edit(d)
        _fulfill(route, json=s)

    page.route("**/api/state", state)


def _shot(c, name, node=None):
    """Screenshot <width>-<name>.png of the viewport (or of one node)."""
    path = c.out / f"{c.width}-{name}.png"
    (node.screenshot(path=path) if node is not None else c.page.screenshot(path=path))


def _settings_cards(c):
    """Cards "Device Settings", "Home Assistant" and the row "Action icons" of "Display"."""
    case, f = c.case, c.f
    f.click("#tab-settings")
    f.wait_for_selector("#set-device-settings")
    card = f.locator("#view-settings .card", has=f.locator(".card-head h2", has_text="Device Settings")).first
    text = card.inner_text()
    check(f"{case}: card Device Settings – hint and button", "Apply one setting to multiple devices in one step:" in text
          and f.locator("#set-device-settings").inner_text().strip() == "Device settings", text[:200])
    card.scroll_into_view_if_needed()
    _shot(c, "settings-device-settings", card)
    ha = f.locator("#view-settings .card", has=f.locator(".card-head h2", has_text="Home Assistant")).first
    ids = f.locator(".ha-entities code").all_inner_texts()
    check(f"{case}: card Home Assistant – the three entities", ids == ["sensor.shelly_firmware_manager_updates",
          "sensor.shelly_firmware_manager_last_check", "binary_sensor.shelly_firmware_manager_busy"], str(ids))
    details, event = f.locator("#opt-ha_sensor_details"), f.locator("#opt-ha_install_event")
    off = details.is_disabled() and event.is_disabled()
    f.locator("#opt-ha_sensors").check()
    on = details.is_enabled() and event.is_enabled()
    ha.scroll_into_view_if_needed()
    _shot(c, "settings-home-assistant", ha)
    f.locator("#opt-ha_sensors").uncheck()
    check(f"{case}: Device list and install event greyed out while the sensors are off", off and on and details.is_disabled()
          and event.is_disabled())
    check(f"{case}: Home Assistant texts", "Every Home Assistant user sees them, and Home Assistant records their history." in ha.inner_text()
          and "The device names then also appear in Home Assistant and its history." in ha.inner_text(), ha.inner_text()[:300])
    display = f.locator("#view-settings .card", has=f.locator(".card-head h2", has_text="Display")).first
    button = f.locator("#set-action-icons")
    check(f"{case}: Display – row Action icons with Choose icons", "Action icons" in display.inner_text()
          and button.inner_text().strip() == "Choose icons", display.inner_text()[:200])
    display.scroll_into_view_if_needed()
    button.click()
    shown = wait_until(lambda: f.locator("#act-icons").is_visible())
    check(f"{case}: Choose icons opens the list of action icons", shown)
    _shot(c, "settings-action-icons")
    c.page.keyboard.press("Escape")
    check(f"{case}: no overflow (settings)", f.evaluate(OVERFLOW_JS) <= 0)


def _install_event(c):
    """Option "Start installations with an event": the popup (red "Enable" only with its tick; Escape and Cancel take
    the tick back), the save that sends it, and "confirm" only in a save that switches an option off. The saved options
    are played here, the demo keeps its own."""
    case, f, page = c.case, c.f, c.page
    saved, posted = {}, []

    def settings(route):
        if route.request.method == "POST":
            posted.append(route.request.post_data_json)
            saved.update({k: v for k, v in posted[-1].items() if k != "confirm"})
            _fulfill(route, json={"changed": list(saved), "restarting": False})
            return
        try:
            _fulfill(route, json={**route.fetch().json(), **saved})
        except PlaywrightError:
            pass   # page closed or the request given up

    def save():
        """Save the form; returns the body of the request."""
        count = len(posted)
        f.locator("#settings-form .form-actions-top button.primary").click()
        wait_until(lambda: dialog(f)["title"] == "Save settings?")
        f.locator("#dlg-btns button", has_text="Save").click()
        wait_until(lambda: closed() and len(posted) > count)
        return posted[-1] if len(posted) > count else {}

    def closed():
        return not f.evaluate("() => document.getElementById('dlg').open")

    page.route("**/api/settings", settings)
    f.click("#tab-devices")
    f.click("#tab-settings")
    event = f.locator("#opt-ha_install_event")
    event.wait_for()
    f.locator("#opt-ha_sensors").check()
    event.click()
    wait_until(lambda: not closed())
    d = dialog(f)
    check(f"{case}: install event – popup names the event and the risk, Enable needs the tick",
          d["title"] == "Start installations with an event?" and "“shelly_firmware_manager_install”" in d["body"]
          and "without asking again" in d["body"] and "Applies only after saving." in d["body"]
          and d["buttons"] == [["Cancel", False], ["Enable", True]]
          and "danger" in (f.locator("#dlg-btns button").last.get_attribute("class") or ""), str(d))
    _shot(c, "settings-install-event")
    page.keyboard.press("Escape")
    check(f"{case}: install event – Escape takes the tick back", wait_until(closed) and not event.is_checked())
    event.click()
    f.locator("#dlg-btns button", has_text="Cancel").click()
    check(f"{case}: install event – Cancel takes the tick back", wait_until(closed) and not event.is_checked())
    event.click()
    f.locator("#dlg-body input[type=checkbox]").check()
    f.locator("#dlg-btns button", has_text="Enable").click()
    check(f"{case}: install event – enabled with the tick", wait_until(closed) and event.is_checked())
    body = save()
    check(f"{case}: install event – the save sends it, without confirm", body == {"ha_sensors": True, "ha_install_event": True}, str(body))
    event.uncheck()
    event.check()
    check(f"{case}: install event – back to the saved value: no popup", closed() and event.is_checked())
    event.uncheck()
    body = save()
    check(f"{case}: an option switched off – the save carries confirm", body == {"ha_install_event": False, "confirm": True}, str(body))
    page.unroute("**/api/settings")
    f.click("#tab-devices")


def _rows(f):
    """Rows of the tick list of the open dialog: [(name, sub, right text, ticked, disabled)]."""
    return f.evaluate("""() => [...document.querySelectorAll('#dlg-body .bulk-row')].map(r => [
      r.querySelector('.name').textContent, r.querySelector('.bulk-dev .sub').textContent, r.lastElementChild.textContent,
      r.querySelector('input').checked, r.querySelector('input').disabled])""")


def _device_settings(c):
    """Dialog "Device settings" from the Settings tab: "Choose action" first, value, hints, not
    possible (Gen n, lowercase reasons), Bluetooth proxy box, confirmation with Back, progress
    with spinner, result with restart required and "Restart now"."""
    case, f, page = c.case, c.f, c.page
    _fake_state(page, {}, edit=_health)
    f.click("#tab-settings")
    refresh_state(page, f)
    f.locator("#set-device-settings").click()
    select = f.locator("#dlg-body select")
    select.wait_for()
    d = dialog(f)
    options = f.evaluate("() => [...document.querySelector('#dlg-body select').options].map(o => o.textContent)")
    check(f"{case}: Device settings – title, Choose action first, nothing preset", d["title"] == "Device settings"
          and options == [CHOOSE, *SETTINGS] and select.input_value() == "" and select.get_attribute("aria-label") == "Setting",
          f"{d['title']} {options} {select.input_value()}")
    check(f"{case}: Choose action – no value, devices or hint, Continue greyed out",
          not f.locator("input[name=ds-value]").first.is_visible() and not f.locator("#dlg-body .bulk-row").first.is_visible()
          and GENERAL not in d["body"] and d["buttons"] == [["Cancel", False], ["Continue", True]], f"{d['buttons']} {d['body'][:200]}")
    _shot(c, "ds-start")
    select.select_option("cloud")
    options = f.evaluate("() => [...document.querySelector('#dlg-body select').options].map(o => o.textContent)")
    unticked = not any(f.locator(f"input[name=ds-value][value={v}]").is_checked() for v in ("on", "off"))
    check(f"{case}: Cloud chosen – Choose action gone, values unticked, devices hidden, Continue greyed out", options == SETTINGS
          and unticked and f.locator("input[name=ds-value]").first.is_visible() and not f.locator("#dlg-body .bulk-row").first.is_visible()
          and dialog(f)["buttons"][-1] == ["Continue", True], f"{options} {unticked} {dialog(f)['buttons']}")
    f.locator("#dlg-body label", has_text="Turn off").first.click()
    f.wait_for_selector("#dlg-body .bulk-row")
    d = dialog(f)
    check(f"{case}: Turn off chosen – devices, general hint, Continue", f.locator("input[name=ds-value][value=off]").is_checked()
          and GENERAL in d["body"] and d["buttons"] == [["Cancel", False], ["Continue", False]], f"{d['buttons']} {d['body'][-300:]}")
    rows = _rows(f)
    entrance = [r for r in rows if r[0] == "Entrance"]
    check(f"{case}: error of the update server at the last check (Entrance, stored version offered) – still selectable",
          len(entrance) == 1 and entrance[0][2] == "→ turn off" and entrance[0][3] and not entrance[0][4], str(entrance))
    head = f.locator("#dlg-body .bulk-all").inner_text()
    go = [r for r in rows if r[2] == "→ turn off"]
    same = [r for r in rows if r[2] == "already off"]
    check(f"{case}: rows – fit ones ticked, 'already off' unticked after them", go and all(r[3] for r in go) and same
          and not any(r[3] for r in same) and rows.index(same[0]) > rows.index(go[-1]) and go[0][1].startswith("Gen ")
          and " · now: On" in go[0][1], str(rows[:6]))
    check(f"{case}: head tick counts the fit devices", head.strip().startswith(f"All devices that fit ({len(go)} of 23)"), head)
    check(f"{case}: devices removed from Home Assistant are not listed", len(rows) == 23 and not {"Dryer", "Sauna"} & {r[0] for r in rows},
          str(len(rows)))
    off = f.locator("#dlg-body details.bulk-off")
    summary = off.locator("summary").inner_text()
    check(f"{case}: not possible collapsed with reasons", not off.evaluate("d => d.open") and summary.endswith("not possible"), summary)
    _shot(c, "ds-dialog")
    off.locator("summary").click()
    unfit = [r for r in _rows(f) if r[4]]
    reasons = {r[2] for r in unfit}
    check(f"{case}: reasons of the devices not possible (lowercase, also asleep, not reachable, error)",
          {ASLEEP, UNREACHABLE, DEVICE_ERROR, "value unknown – reload device info"} <= reasons
          and all(r[0].islower() for r in reasons), str(sorted(reasons - {ASLEEP, UNREACHABLE, DEVICE_ERROR})))
    check(f"{case}: rows not possible – only Gen n below the name", unfit and all(re.fullmatch(r"Gen \d", r[1]) for r in unfit),
          str([r[1] for r in unfit][:5]))
    off.scroll_into_view_if_needed()
    _shot(c, "ds-not-possible")
    # Bluetooth off with the proxy device ticked: yellow box
    f.locator("#dlg-body select").select_option("ble")
    f.locator("#dlg-body .bulk-row", has_text="Living room").locator("input").check()   # the Bluetooth proxy of Home Assistant
    box = f.locator("#dlg-body .warnbox:visible").all_inner_texts()
    check(f"{case}: Bluetooth off – proxy box", any("as a Bluetooth proxy" in b for b in box)
          and "Only the global Bluetooth switch is changed." in dialog(f)["body"], str(box))
    # NTP: a text field, rows "→ set"; access point: fixed "Off"
    f.locator("#dlg-body select").select_option("ntp")
    f.locator("#dlg-body input[type=text]").fill("pool.ntp.org")
    check(f"{case}: NTP – field and → set", any(r[2] == "→ set" for r in _rows(f))
          and "Host name or IP address of the time server" in dialog(f)["body"], str(_rows(f)[:2]))
    f.locator("#dlg-body select").select_option("ap")
    body = dialog(f)["body"]
    check(f"{case}: Access point – only Off", "For multiple devices the access point can only be turned off." in body
          and not f.locator("input[name=ds-value]").first.is_visible(), body[:300])
    # Eco mode on → confirmation → working → result
    f.locator("#dlg-body select").select_option("eco")
    f.locator("#dlg-body label", has_text="Turn on").first.click()
    ticked = [r[0] for r in _rows(f) if r[3]]
    f.locator("#dlg-btns button", has_text="Continue").click()
    wait_until(lambda: "Apply to" in str(dialog(f)["buttons"]))
    d = dialog(f)
    n = len(ticked)
    check(f"{case}: confirmation – question, names, value list, Back, red button",
          f"Turn Eco mode on on {n} devices?" in d["body"] and ticked[0] in d["body"] and "New value" in d["body"]
          and [b[0] for b in d["buttons"]] == ["Back", f"Apply to {n} devices"]
          and "danger" in f.locator("#dlg-btns button").last.get_attribute("class"), f"{d['buttons']} {d['body'][:300]}")
    _shot(c, "ds-confirm")
    f.locator("#dlg-btns button", has_text="Back").click()
    wait_until(lambda: dialog(f)["title"] == "Device settings" and f.locator("#dlg-body .bulk-row").first.is_visible())
    check(f"{case}: Back – the dialog again with Eco mode, Turn on and the same ticks", select.input_value() == "eco"
          and f.locator("input[name=ds-value][value=on]").is_checked() and [r[0] for r in _rows(f) if r[3]] == ticked,
          f"{select.input_value()} {[r[0] for r in _rows(f) if r[3]][:5]}")
    f.locator("#dlg-btns button", has_text="Continue").click()
    wait_until(lambda: "Apply to" in str(dialog(f)["buttons"]))
    held, sent = [], []

    def settings(route):
        sent.append(route.request.post_data_json)
        held.append(route)   # answered below, after the progress was seen

    page.route("**/api/devices/settings", settings)
    f.locator("#dlg-btns button").last.click()
    working = wait_until(lambda: held and f"Working on {n} devices" in dialog(f)["body"])
    spinner = f.locator("#dlg-body div.progress[role=status] span.spinner")
    check(f"{case}: Working on n devices … with a spinner", working and spinner.is_visible(), dialog(f)["body"][:100])
    _shot(c, "ds-working")
    body = sent[0] if sent else {}
    check(f"{case}: request – setting, value, devices, confirm", body.get("setting") == "eco" and body.get("value") is True
          and len(body.get("devices", [])) == n and body.get("confirm") is True, str(body)[:200])
    if held:
        _fulfill(held[0], json={"results": RESULTS})
    wait_until(lambda: dialog(f)["title"] == "Device settings – result")
    d = dialog(f)
    check(f"{case}: result – line, counts, rows", "Eco mode → On" in d["body"] and "2 done · 1 failed · 1 skipped" in d["body"]
          and "Saved and read back · restart required to apply" in d["body"] and "Device not reachable: timeout – nothing changed" in d["body"]
          and f"Skipped: {UNSUPPORTED}" in d["body"], d["body"][:500])
    box = f.locator("#dlg-body .warnbox").all_inner_texts()
    check(f"{case}: result – yellow box names the device, Close and red Restart now",
          len(box) == 1 and "1 device reports that a restart is required to apply the change: Kitchen light." in box[0]
          and [b[0] for b in d["buttons"]] == ["Close", "Restart now"], f"{box} {d['buttons']}")
    _shot(c, "ds-result")
    restarted = []

    def restart(route):
        restarted.append((route.request.url, route.request.post_data_json))
        _fulfill(route, json={"ok": True})

    page.route("**/api/devices/*/restart", restart)
    f.locator("#dlg-btns button", has_text="Restart now").click()
    toast = wait_until(lambda: "Restart sent to 1 device" in f.evaluate(
        "() => [...document.querySelectorAll('.toast')].map(t => t.textContent).join(' | ')"))
    check(f"{case}: Restart now – exactly the device with confirm, dialog closed, toast", toast and len(restarted) == 1
          and KITCHEN in restarted[0][0] and restarted[0][1] == {"confirm": True}
          and not f.evaluate("() => document.getElementById('dlg').open"), str(restarted))
    f.evaluate("() => { document.getElementById('toast').hidden = true; }")   # not in the next screenshots
    page.unroute("**/api/devices/settings")
    page.unroute("**/api/devices/*/restart")
    page.unroute("**/api/state")
    refresh_state(page, f)


def _ntp_ticks(c):
    """NTP server in "Device settings": the devices show once a server is typed; a device the user unticked stays so
    while the server is typed, also over the server it has already, and after "Back"."""
    case, f = c.case, c.f

    def ticks():
        """Hall and Kitchen light: (text on the right, ticked)."""
        return [(r[2], r[3]) for name in ("Hall", "Kitchen light") for r in _rows(f) if r[0] == name]

    f.click("#tab-settings")
    f.locator("#set-device-settings").click()
    f.locator("#dlg-body select").select_option("ntp")
    server = f.locator("#dlg-body input[type=text]")
    rows = f.locator("#dlg-body .bulk-row")
    check(f"{case}: NTP empty – no devices, Continue greyed out", server.is_visible() and not rows.first.is_visible()
          and dialog(f)["buttons"][-1] == ["Continue", True], str(dialog(f)["buttons"]))
    server.fill("time.loca")
    check(f"{case}: NTP typed – the devices show", rows.first.is_visible() and ticks() == [("→ set", True)] * 2, str(ticks()))
    rows.filter(has_text="Hall").locator("input").uncheck()
    server.fill("time.local")
    same = ticks()
    server.fill("time.local.example")
    apart = [("→ set", False), ("→ set", True)]
    check(f"{case}: NTP – an unticked device stays unticked over 'already set'", same == [("already set", False)] * 2 and ticks() == apart,
          f"{same} {ticks()}")
    f.locator("#dlg-btns button", has_text="Continue").click()
    wait_until(lambda: "Apply to" in str(dialog(f)["buttons"]))
    f.locator("#dlg-btns button", has_text="Back").click()
    wait_until(lambda: rows.first.is_visible())
    back = ticks()
    server.fill("time.local")
    server.fill("time.example")
    check(f"{case}: NTP – unticked after Back and while typing on", back == apart and ticks() == apart, f"{back} {ticks()}")
    f.locator("#dlg-btns button", has_text="Cancel").click()


def _held_while_working(c):
    """The dialog stays while a run of "Device settings" works: X and Escape (also again and
    again) do nothing, "Close" is greyed out; a failed request shows its error and frees it."""
    case, f, page = c.case, c.f, c.page
    f.click("#tab-settings")
    f.locator("#set-device-settings").click()
    f.locator("#dlg-body select").select_option("eco")
    f.locator("#dlg-body label", has_text="Turn on").first.click()
    f.wait_for_selector("#dlg-body .bulk-row")
    f.locator("#dlg-btns button", has_text="Continue").click()
    wait_until(lambda: "Apply to" in str(dialog(f)["buttons"]))
    held = []
    page.route("**/api/devices/settings", lambda r: held.append(r))   # given up below, after the dialog was tried to close
    f.locator("#dlg-btns button").last.click()
    wait_until(lambda: "Working on " in dialog(f)["body"] and held)
    f.locator("#dlg-x").click()
    for _ in range(3):
        page.keyboard.press("Escape")
        page.wait_for_timeout(100)   # a close by the browser would open the dialog again
    d = dialog(f)
    check(f"{case}: held while the run works – X and Escape do nothing, Close greyed out", f.evaluate("() => document.getElementById('dlg').open")
          and "Working on " in d["body"] and d["buttons"] == [["Close", True]], f"{d['body'][:100]} {d['buttons']}")
    if held:
        try:
            held[0].abort()
        except PlaywrightError:
            pass   # the page gave the request up meanwhile
    error = wait_until(lambda: f.locator("#dlg-body .msg-error").count() == 1)
    check(f"{case}: failed request – error with Close", error and dialog(f)["buttons"] == [["Close", False]], str(dialog(f)["buttons"]))
    page.keyboard.press("Escape")
    check(f"{case}: failed request – the dialog closes again", wait_until(lambda: not f.evaluate("() => document.getElementById('dlg').open")))
    page.unroute("**/api/devices/settings")


def _check_waits(c):
    """A full check that waits for a running certificate run (state faked): its progress line says so."""
    case, f, page = c.case, c.f, c.page
    _fake_state(page, {"progress": {"kind": "manual", "total": 0, "done": 0, "errors": 0, "phase": "certificates"}})
    f.click("#tab-devices")
    refresh_state(page, f)
    line = f.locator("#progress-text")
    wait_until(line.is_visible)
    check(f"{case}: full check waits – progress line", line.inner_text() == "Checking devices · waiting until the HTTPS certificates are set up",
          line.inner_text())
    check(f"{case}: no overflow (waiting check)", f.evaluate(OVERFLOW_JS) <= 0)
    _shot(c, "check-waits")
    page.unroute("**/api/state")
    refresh_state(page, f)


def _setting_blocker(c):
    """While settings of a device are being changed (edit_blocker "setting", state faked) its
    action icons are greyed out with the reason "Settings are being changed"."""
    case, f, page = c.case, c.f, c.page
    _fake_state(page, {}, {HALL: {"edit_blocker": "setting", "install_blocker": "setting", "menu_blocker": "setting"}})
    f.click("#tab-devices")
    refresh_state(page, f)
    icon = f.locator("#dev-cards tr", has_text="Hall").first.locator("td.c-action [aria-label^='Cloud']")
    shown = wait_until(lambda: "Settings are being changed" in (icon.get_attribute("aria-label") or ""))
    check(f"{case}: blocker – Settings are being changed", shown and "Not available – Settings are being changed"
          in icon.get_attribute("aria-label"), str(icon.get_attribute("aria-label")))
    page.unroute("**/api/state")
    refresh_state(page, f)


def _popup_entry(c):
    """The button "Turn … on multiple devices" in the Cloud popup of a device opens "Device
    settings" with Cloud and the popup's target value preset."""
    case, f, page = c.case, c.f, c.page
    page.route("**/settings/refresh", lambda r: _fulfill(r, json={"cloud": True, "cloud_connected": False, "ntp": "time.local"}))
    f.click("#tab-devices")
    row = f.locator("#dev-cards tr", has_text="Hall").first
    if c.width < 700:
        if not row.locator("td.c-details details").evaluate("d => d.open"):
            row.locator("td.c-details summary").click()
        icon = row.locator(".act-strip.labeled [aria-label^='Cloud']")
    else:
        icon = row.locator("td.c-action [aria-label^='Cloud']")
    icon.click()
    f.wait_for_selector("#dlg-body button.ds-multi")
    d = dialog(f)
    button = f.locator("#dlg-body button.ds-multi")
    check(f"{case}: Cloud popup – Turn off on multiple devices, button row unchanged",
          button.inner_text().strip() == "Turn off on multiple devices" and [b[0] for b in d["buttons"]] == ["Cancel", "Turn off"],
          f"{button.inner_text()} {d['buttons']}")
    _shot(c, "popup-multi")
    button.click()
    wait_until(lambda: dialog(f)["title"] == "Device settings")
    check(f"{case}: popup entry – Cloud and Turn off preset", f.locator("#dlg-body select").input_value() == "cloud"
          and f.locator("input[name=ds-value][value=off]").is_checked())
    f.locator("#dlg-btns button", has_text="Cancel").click()
    page.unroute("**/settings/refresh")
    if c.width < 700:
        row.locator("td.c-details summary").click()


def _https_run(c):
    """"HTTPS certificate" in "Device settings": list, yellow box, confirmation with the
    required tick, progress and result of the run (state faked)."""
    case, f, page = c.case, c.f, c.page
    fake = {}
    _fake_state(page, fake, edit=_health)
    f.click("#tab-settings")
    refresh_state(page, f)
    f.locator("#set-device-settings").click()
    f.locator("#dlg-body select").wait_for()
    f.locator("#dlg-body select").select_option("https")
    f.wait_for_selector("#dlg-body .bulk-row")
    rows = _rows(f)
    go = [r[0] for r in rows if r[3]]
    reasons = {r[2] for r in rows if r[4]}
    check(f"{case}: HTTPS – the two devices that fit", sorted(go) == ["Bedroom shutter", "Terrace"]
          and dict((r[0], r[2]) for r in rows)["Terrace"] == "→ set up – replaces its present certificate"
          and dict((r[0], r[2]) for r in rows)["Bedroom shutter"] == "→ set up certificate", str(rows[:3]))
    check(f"{case}: HTTPS – reasons not possible", {"needs firmware 2.0 or later", "already reached over HTTPS", "not on Gen 1"} <= reasons,
          str(reasons))
    named = dict((r[0], r[2]) for r in rows)
    check(f"{case}: HTTPS – devices not fine at their last check", named.get("Fridge") == UNREACHABLE
          and named.get("Guest room") == DEVICE_ERROR, f"{named.get('Fridge')} / {named.get('Guest room')}")
    body = dialog(f)["body"]
    check(f"{case}: HTTPS – no new value, explanation and yellow box", not f.locator("input[name=ds-value]").first.is_visible()
          and "The app creates an own certificate with an own key for every chosen Shelly" in body
          and "Each private key is sent to its Shelly once without encryption" in f.locator("#dlg-body .warnbox").inner_text(), body[:300])
    _shot(c, "https-list")
    off = f.locator("#dlg-body details.bulk-off")
    off.locator("summary").click()
    f.locator("#dlg-body .bulk-row", has_text="Fridge").scroll_into_view_if_needed()
    _shot(c, "https-not-possible")
    off.locator("summary").click()
    f.locator("#dlg-btns button", has_text="Continue").click()
    wait_until(lambda: dialog(f)["title"] == "Set up HTTPS certificates?")
    d = dialog(f)
    check(f"{case}: HTTPS confirmation – tick required, Back, red button", d["buttons"] == [["Back", False], ["Set up on 2 devices", True]]
          and "I understand that each key is sent unencrypted once" in d["body"], str(d["buttons"]))
    f.locator("#dlg-body label", has_text="I understand").click()
    _shot(c, "https-confirm")
    posted = []

    def create(route):
        posted.append(route.request.post_data_json)
        # The run as the state names it right after the start: Bedroom shutter done, Terrace sending its key
        fake["cert_job"] = {"id": TERRACE, "device": "Terrace", "kind": "setup", "step": "send", "ok": False, "error": None,
                            "sha256": None, "not_before": None, "not_after": None, "after": None, "finished": False,
                            "run": {"total": 2, "index": 2, "pending": [],
                                    "results": [{"id": SHUTTER, "name": "Bedroom shutter", "result": "ok", "message": "", "sha256": SHA_A,
                                                 "not_before": "2026-12-19", "not_after": "2036-12-17", "sent": True}]}}
        _fulfill(route, json={"started": True, "total": 2}, headers={"Cache-Control": "no-store"})

    closed = []
    page.route("**/api/devices/certificates/create", create)
    page.route("**/api/devices/certificate/close", lambda r: (closed.append(1), _fulfill(r, json={"ok": True})))
    f.locator("#dlg-btns button", has_text="Set up on 2 devices").click()
    wait_until(lambda: "Send both to the Shelly" in dialog(f)["body"], 8)
    d = dialog(f)
    check(f"{case}: HTTPS run – request with the tick", posted and posted[0].get("acknowledged") is True
          and sorted(posted[0].get("devices", [])) == sorted([SHUTTER, TERRACE]), str(posted)[:200])
    check(f"{case}: HTTPS run – progress device 2 of 2, Done, running device with its steps",
          "Setting up certificates … device 2 of 2" in d["body"] and "DONE" in d["body"].upper() and "Send both to the Shelly" in d["body"]
          and "Answers over HTTPS · certificate trusted · " in d["body"] and [b[0] for b in d["buttons"]] == ["Close"], d["body"][:400])
    _shot(c, "https-progress")
    fake["cert_job"] = dict(fake["cert_job"], finished=True, ok=False, error="Device not reachable: timeout", sha256=SHA_B,
                            run={"total": 2, "index": 2, "pending": [], "results": [*fake["cert_job"]["run"]["results"],
                                 {"id": TERRACE, "name": "Terrace", "result": "error", "message": CERT_TIMEOUT, "sha256": SHA_B,
                                  "not_before": "2026-12-19", "not_after": "2036-12-17", "sent": True}]})
    refresh_state(page, f)
    wait_until(lambda: dialog(f)["title"] == "Set up HTTPS certificates – result", 8)
    d = dialog(f)
    check(f"{case}: HTTPS result – full fingerprints, sent certificate of the failed device, hints",
          SHA_A in d["body"] and SHA_B in d["body"] and "Certificate sent: SHA-256" in d["body"] and "1 done · 1 failed · 0 skipped" in d["body"]
          and "The Shellys keep HTTP on" in d["body"], d["body"][:600])
    _shot(c, "https-result")
    f.locator("#dlg-btns button", has_text="Close").click()
    gone = wait_until(lambda: closed and not f.evaluate("() => document.getElementById('dlg').open"))
    check(f"{case}: HTTPS result – Close forgets the run", gone, f"{closed} {dialog(f)['title']}")
    fake.clear()
    page.unroute("**/api/devices/certificates/create")
    page.unroute("**/api/devices/certificate/close")
    page.unroute("**/api/state")


def _cert_sent(browser, c):
    """Failed set-up of one device after its certificate was sent: section "Certificate sent
    to the Shelly" with device, validity and fingerprint, and its hint (state faked; the
    dialog opens again for the job this tab started)."""
    case = c.case
    script = f"sessionStorage.setItem({json.dumps(JOB_KEY)}, {json.dumps(json.dumps({'id': SHUTTER, 'toast': False}))})"
    ctx, page, f, errors = open_page(browser, FEATURES, c.width, "light", c.embedded, init=script)
    fake = {"cert_job": {"id": SHUTTER, "device": "Bedroom shutter", "kind": "setup", "step": "verify", "ok": False, "error": CERT_TIMEOUT,
                         "sha256": SHA_A, "not_before": "2026-12-19", "not_after": "2036-12-17", "after": None, "finished": True, "run": None}}
    _fake_state(page, fake)
    page.route("**/api/devices/certificate/close", lambda r: _fulfill(r, json={"ok": True}))
    refresh_state(page, f)
    wait_until(lambda: "CERTIFICATE SENT TO THE SHELLY" in dialog(f)["body"].upper(), 8)
    d = dialog(f)
    check(f"{case}: failed set-up – Certificate sent to the Shelly with device, validity and fingerprint",
          "CERTIFICATE SENT TO THE SHELLY" in d["body"].upper() and "Bedroom shutter · 192.168.1.16" in d["body"] and SHA_A in d["body"]
          and "This is the certificate the app created and sent; it is not trusted yet." in d["body"], d["body"][:500])
    c2 = SimpleNamespace(**{**vars(c), "page": page, "f": f})
    _shot(c2, "cert-sent")
    f.locator("#dlg-btns button", has_text="Close").click()
    check(f"{case}: no console errors (certificate sent)", not errors, "; ".join(errors[:3]))
    ctx.close()


def _log_entry(c):
    """The log entry of a run of "Device settings": line, expandable per device (desktop), and
    the phone tile with the findings."""
    case, f = c.case, c.f
    f.click("#tab-logs")
    entry = f.locator("#log-list .log, #log-list .log-m", has_text="Eco mode: on").first
    entry.wait_for()
    text = entry.inner_text()
    check(f"{case}: log entry of the run", "4 devices" in text and "2 changed · 1 failed · 1 skipped" in text
          and (c.width < 700 or "Multiple devices · Eco mode: on · 4 devices" in text), text[:300])
    if c.width > 700:
        entry.locator("summary").first.click()
    else:
        entry.click()
    wait_until(lambda: "Hall: failed – Device not reachable: timeout" in f.locator("#log-list, #dlg").first.inner_text()
               or "Hall: failed" in dialog(f)["body"])
    shown = entry.inner_text() + (dialog(f)["body"] if c.width < 700 else "")
    check(f"{case}: findings per device", "Attic fan: off → on · restart required" in shown
          and f"Garden plug: skipped – {UNSUPPORTED}" in shown
          and "Hall: failed – Device not reachable: timeout" in shown, shown[:500])
    _shot(c, "log-setting-run", entry if c.width > 700 else None)
    if c.width < 700 and f.evaluate("() => document.getElementById('dlg').open"):
        c.page.keyboard.press("Escape")


def _tile_icons(c):
    """Phones: the buttons in the details of a tile follow the chosen action icons (Cloud
    hidden, a menu entry shown) in the chosen order; the choice is reset afterwards."""
    case, f, page = c.case, c.f, c.page
    f.click("#tab-settings")
    f.locator("#set-action-icons").click()
    f.wait_for_selector("#act-icons .act-pick")
    picks = f.evaluate("""() => [...document.querySelectorAll('#act-icons .act-row:not([hidden]) .act-pick')].map(p =>
      [p.textContent, p.getAttribute('aria-checked') === 'true'])""")
    added = next((label for label, on in picks if not on), None)
    f.locator("#act-icons .act-pick", has_text="Cloud").click()
    if added:
        f.locator("#act-icons .act-pick", has_text=added).click()
    shown = f.evaluate("""() => [...document.querySelectorAll('#act-icons .act-row:not([hidden]) .act-pick')]
      .filter(p => p.getAttribute('aria-checked') === 'true').map(p => p.textContent)""")
    page.keyboard.press("Escape")
    f.click("#tab-devices")
    row = f.locator("#dev-cards tr", has_text="Hall").first
    if not row.locator("td.c-details details").evaluate("d => d.open"):
        row.locator("td.c-details summary").click()
    row.locator(".act-strip.labeled > *").first.wait_for()   # the details are filled after the click
    labels = row.locator(".act-strip.labeled > *").all_inner_texts()
    check(f"{case}: tile buttons follow the chosen icons (Cloud hidden, {added} shown, same order)",
          added and "Cloud" not in labels and labels[-1] == added and len(labels) == len(shown), f"{labels[-3:]} {len(labels)} / {shown[-3:]}")
    row.scroll_into_view_if_needed()
    _shot(c, "tile-icons", row)
    row.locator("td.c-details summary").click()
    f.click("#tab-settings")
    f.locator("#set-action-icons").click()
    f.locator("#act-icons button", has_text="Reset action icons").click()
    page.keyboard.press("Escape")


def _tab_strip(c):
    """Tab "Backups & Config": full name on every width; at 360 px the strip scrolls sideways
    and the active tab is scrolled into view."""
    case, f, page = c.case, c.f, c.page
    check(f"{case}: tab Backups & Config", f.locator("#tab-backups").inner_text().strip() == "Backups & Config",
          f.locator("#tab-backups").inner_text())
    for tab in ("settings", "backups", "devices"):
        f.locator(f"#tab-{tab}").click()
        page.wait_for_timeout(300)   # the strip scrolls the active tab into view smoothly
        info = f.evaluate(TAB_STRIP_JS)
        # At 360 px the full name "Backups & Config" does not fit beside the icons: the strip scrolls
        check(f"{case}: tab strip – active tab {tab} in view", tabs_fit(info, c.width) and (c.width > 700 or tab != "backups" or info["scrolls"]),
              str(info))
        if tab == "backups":
            _shot(c, "tabs-backups")
    check(f"{case}: no overflow (tabs)", f.evaluate(OVERFLOW_JS) <= 0)


def _dc_devices():
    """Default configuration states per device ID for "Set default config": without one (ticked),
    with one and its stored password, with one without it, firmware too old, unknown, busy;
    not supported although the firmware is new enough (2.2.2; LOST with a stored password, NEVER
    without one) and by a battery device (BATTERY, firmware below 2.2.0: only the flag tells it
    from "firmware too old")."""
    def dc(supported, exists, stored=False):
        return {"default_config": {"supported": supported, "exists": exists, "created": 1765000000 if exists else None, "error": None,
                                   "max_size": 65536, "read": 1766000000, "password_stored": stored}, "default_config_blocker": None}
    devices = {f"{i:032x}": dc(False, None) for i in range(25)}
    devices.update({f"{0:032x}": dc(True, False), f"{1:032x}": dc(True, False), f"{2:032x}": dc(True, True, True),
                    f"{3:032x}": dc(True, True, False), f"{6:032x}": dc(None, None), f"{11:032x}": dc(True, False)})
    devices[f"{11:032x}"]["default_config_blocker"] = "restarting"
    devices[f"{23:032x}"] = {**dc(False, None, True), "version": "2.2.2", "battery": False}
    devices[f"{15:032x}"] = {**dc(False, None), "version": "2.2.2", "battery": False}
    devices[f"{21:032x}"] = {**dc(False, None), "version": "1.4.0", "battery": True}
    return devices


def _default_config_menu(c):
    """Entry "Default configuration" of the ⋮ menu (state faked by _default_config): usable on a
    device with one, greyed out with the reason below it on a device that can no longer keep one
    while its password is stored, no entry on one without a stored password."""
    case, f = c.case, c.f
    close = "() => document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'}))"
    entry = "Default configuration"
    f.click("#tab-devices")
    refresh_state(c.page, f)
    items = dict(menu_items(f, "Hall"))
    check(f"{case}: ⋮ menu – Default configuration usable on a supported device", items.get(entry) is False, str(items))
    f.evaluate(close)
    items = dict(menu_items(f, LOST))
    button = f.locator("#rowmenu button", has_text=entry)
    reason = button.evaluate("b => (b.nextElementSibling || {}).textContent") if button.count() == 1 else None
    check(f"{case}: ⋮ menu – entry greyed out with its reason while a password is stored", items.get(entry) is True
          and reason == f"Not available – {UNSUPPORTED}", f"{items} {reason}")
    if button.count():
        button.scroll_into_view_if_needed()
    _shot(c, "dc-menu-unsupported")
    f.evaluate(close)
    for name in (NEVER, BATTERY):
        items = dict(menu_items(f, name))
        check(f"{case}: ⋮ menu – no entry without a stored password ({name})", items and entry not in items, str(items))
        f.evaluate(close)


def _default_config(c):
    """"Set default config" beside "Back up now" (state and answers faked): the button, tick list
    with "n not possible", password section only with a ticked device without one, the
    required tick, progress and result with a blue Close."""
    case, f, page = c.case, c.f, c.page
    fake = {"default_config_manage": True, "default_config_passwords_store": True, "backup_job": None}
    _fake_state(page, fake, _dc_devices())
    _default_config_menu(c)
    f.click("#tab-backups")
    refresh_state(page, f)
    config = f.locator("#bk-config")
    wait_until(config.is_visible)
    check(f"{case}: Set default config – button right of Back up now", config.inner_text().strip() == "Set default config"
          and config.is_enabled() and config.evaluate("b => (b.previousElementSibling || {}).id") == "bk-now"
          and config.locator("svg").count() == 1, config.inner_text())
    _shot(c, "tabs-backups-config")
    _shot(c, "bk-toolbar", config.locator("xpath=.."))
    config.click()
    f.wait_for_selector("#dlg-body .bulk-row")
    d = dialog(f)
    check(f"{case}: Set default config – title, no backup type, buttons", d["title"] == "Set default config"
          and f.locator("#dlg-body input[name=bk-type]").count() == 0 and [b[0] for b in d["buttons"]] == ["Cancel", "Set on 2 devices"],
          f"{d['title']} {d['buttons']}")
    rows = _rows(f)
    names = {r[0]: r for r in rows}
    check(f"{case}: default configuration – rows", names["Kitchen light"][2] == "→ set default configuration" and names["Kitchen light"][3]
          and names["Hall"][2].startswith("set on ") and names["Hall"][2].endswith("tick to replace it") and not names["Hall"][3],
          str(rows[:4]))
    reasons = {r[2] for r in rows if r[4]}
    check(f"{case}: default configuration – reasons not possible", {
        "needs firmware 2.2.0 or later", "status unknown – check first", "busy or not reachable – try again later",
        "set – its password is not stored in this app; replace it in the dialog of the device"} <= reasons, str(reasons))
    check(f"{case}: default configuration – not supported although the firmware is new enough, and by a battery device",   # Doorbell: the demo's own battery device
          [(r[0], r[4]) for r in rows if r[2] == UNSUPPORTED] == [(n, True) for n in sorted((LOST, NEVER, BATTERY, "Doorbell"))],
          str([r for r in rows if r[2] == UNSUPPORTED]))
    head = f.locator("#dlg-body .bulk-all").inner_text().strip()
    check(f"{case}: head tick – devices without a default configuration", head.startswith("All devices without a default configuration (2 of"),
          head)
    password = f.locator("#dlg-body input[type=password]")
    check(f"{case}: password section shown while a device without one is ticked", password.first.is_visible() and password.count() == 2)
    _shot(c, "dc-list")
    off = f.locator("#dlg-body details.bulk-off")
    summary = off.locator("summary").inner_text()
    check(f"{case}: default configuration – count of the devices not possible", summary == "20 not possible"
          and sum(r[4] for r in rows) == 20 and len(rows) == 23, f"{summary} {len(rows)}")
    off.locator("summary").click()
    off.locator(".bulk-row", has_text=LOST).scroll_into_view_if_needed()
    _shot(c, "dc-not-possible")
    off.locator("summary").click()
    button = f.locator("#dlg-btns button").last
    check(f"{case}: Set on 2 devices disabled until tick and passwords", button.inner_text() == "Set on 2 devices" and button.is_disabled(),
          button.inner_text())
    password.nth(0).fill("Secret-Default-1")
    password.nth(1).fill("Secret-Default-1")
    f.locator("#dlg-body label", has_text="I understand that the devices restart now").click()
    f.locator("#dlg-body .bulk-row", has_text="Hall").locator("input").check()
    check(f"{case}: Hall ticked – replace with the current setup", "→ replace with the current setup" in
          f.locator("#dlg-body .bulk-row", has_text="Hall").inner_text() and button.inner_text() == "Set on 3 devices" and button.is_enabled())
    password.first.scroll_into_view_if_needed()
    _shot(c, "dc-password")
    posted = []
    job = {"kind": "default_config", "total": 3, "done": 1, "finished": False, "password_stored": True,
           "devices": [{"id": KITCHEN, "name": "Kitchen light"}, {"id": LIVING, "name": "Living room ceiling with a really long device name"},
                       {"id": HALL, "name": "Hall"}],
           "steps": {LIVING: "restart"},
           "results": [{"id": KITCHEN, "device": "Kitchen light", "result": "set", "severity": "success", "detail": "", "too_big": None,
                        "created": 1766100000}]}

    def run(route):
        posted.append(route.request.post_data_json)
        fake["backup_job"] = job
        _fulfill(route, json={"started": True, "total": 3}, headers={"Cache-Control": "no-store"})

    page.route("**/api/backups/run", run)
    page.route("**/api/backups/run/clear", lambda r: _fulfill(r, json={"ok": True}))
    button.click()
    wait_until(lambda: "Setting default configurations … 1 of 3 devices" in dialog(f)["body"], 8)
    body = posted[0] if posted else {}
    check(f"{case}: request – type, devices, password, acknowledged", body.get("type") == "default_config" and len(body.get("devices", [])) == 3
          and body.get("password") == "Secret-Default-1" and body.get("acknowledged") is True, str({k: v for k, v in body.items() if k != "password"}))
    d = dialog(f)
    check(f"{case}: default configuration – progress", d["title"] == "Set default config"
          and "Default configuration set · confirmed by the device" in d["body"]
          and "Restart – waiting for the device …" in d["body"], d["body"][:400])
    _shot(c, "dc-progress")
    fake["backup_job"] = dict(job, done=3, finished=True, steps={}, results=[*job["results"],
        {"id": LIVING, "device": "Living room ceiling with a really long device name", "result": "set", "severity": "success", "detail": "",
         "too_big": None, "created": 1766100100},
        {"id": HALL, "device": "Hall", "result": "replaced", "severity": "success", "detail": "", "too_big": None, "created": 1766100200}])
    refresh_state(page, f)
    wait_until(lambda: "now have a default configuration" in dialog(f)["body"], 8)
    d = dialog(f)
    check(f"{case}: default configuration – result", "3 of 3 devices now have a default configuration of today's setup (1 replaced)." in d["body"]
          and "Replaced with the current setup · confirmed by the device" in d["body"]
          and "The new password is stored encrypted in this app and used automatically." in d["body"], d["body"][:500])
    close = f.locator("#dlg-btns button", has_text="Close")
    check(f"{case}: default configuration – result title and blue Close", d["title"] == "Set default config"
          and "primary" in (close.get_attribute("class") or ""), f"{d['title']} {close.get_attribute('class')}")
    _shot(c, "dc-result")
    # The password of one device could not be stored: its yellow line, no hint that it is stored
    stored = "The new password is stored encrypted in this app and used automatically."
    fake["backup_job"] = dict(job, total=2, done=2, finished=True, steps={}, devices=job["devices"][:2], results=[
        dict(job["results"][0], severity="warning", detail="Could not be stored: No space left on device – details in the app log"),
        {"id": LIVING, "device": "Living room ceiling with a really long device name", "result": "set", "severity": "success", "detail": "",
         "too_big": None, "created": 1766100100}])
    f.locator("#dlg-btns button", has_text="Close").click()
    wait_until(lambda: not f.evaluate("() => document.getElementById('dlg').open"))
    refresh_state(page, f)
    config.click()
    wait_until(lambda: "2 of 2 devices now have" in dialog(f)["body"], 8)
    warned = f.locator("#dlg-body li.warn").all_inner_texts()
    body = dialog(f)["body"]
    check(f"{case}: default configuration – password not stored: yellow line with the reason, no hint that it is stored",
          len(warned) == 1 and "Kitchen light" in warned[0] and "The password could not be stored in this app – keep it in a safe place." in warned[0]
          and "No space left on device" in warned[0] and stored not in body and "this app does not store it" not in body, f"{warned} {body[:500]}")
    _shot(c, "dc-not-stored")
    fake["backup_job"] = None
    f.locator("#dlg-btns button", has_text="Close").click()
    page.unroute("**/api/backups/run")
    page.unroute("**/api/backups/run/clear")
    page.unroute("**/api/state")


def device_settings(browser, out):
    """Desktop 1280 px and phone 360 px (embedded), light; nothing is saved in the demo."""
    for width, embedded in ((1280, False), (360, True)):
        case = f"device-settings-{width}{'-embedded' if embedded else ''}"
        ctx, page, f, errors = open_page(browser, FEATURES, width, "light", embedded)
        c = SimpleNamespace(case=case, f=f, page=page, out=out, width=width, embedded=embedded)
        _settings_cards(c)
        _install_event(c)
        _device_settings(c)
        _ntp_ticks(c)
        _held_while_working(c)
        _check_waits(c)
        _popup_entry(c)
        if width > 700:
            _setting_blocker(c)
        _https_run(c)
        _log_entry(c)
        _tab_strip(c)
        if width < 700:
            _tile_icons(c)
        _default_config(c)
        check(f"{case}: no console errors", not errors, "; ".join(errors[:3]))
        ctx.close()
        _cert_sent(browser, c)
