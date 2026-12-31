"""Feature suite firmware_store: runs the area checks of devices, firmware_tab and logs per viewport
(demos "features" 8805, "idle" 8801, "missing" 8804)."""

from types import SimpleNamespace

from features.base import (
    FEATURES,
    FULL,
    IDLE,
    MISSING,
    OVERFLOW_JS,
    check,
    menu_items,
    open_page,
    pick_filter,
    tip_text,
    wait_until,
)
from features.devices import (
    _action_popups,
    _battery,
    _cert_actions,
    _certificates,
    _device_health,
    _device_list,
    _download_line,
    _https_action,
    _install_steps,
    _keep_listed,
    _layout,
    _name_tips,
    _next_steps,
    _recently_updated,
    _sections,
    _security_strip,
    _short_versions,
    _test_now_device,
    _touch_fade,
    _try_again,
)
from features.firmware_tab import _downgrade, _firmware_delete_and_upload, _firmware_tab, _sorting_and_downgrade
from features.logs import _logs

# Browser storage: only "Downgrade" chosen in "Action icons" (devices.js)
DOWNGRADE_ICON = """localStorage.setItem("shelly-firmware-manager:actionIcons", JSON.stringify({order: ["downgrade"], hidden: []}));"""


def _reason_on_tap(c):
    """Phones: a tap on a greyed-out action icon (Downgrade without a stored older version) shows its reason."""
    row = c.f.locator("#dev-cards tr", has_text="Hall").first
    row.locator("td.c-details summary").click()
    icon = row.locator(".act-strip.labeled button", has_text="Downgrade")
    icon.scroll_into_view_if_needed()
    icon.tap(force=True)   # disabled: Playwright would wait for it to be usable
    wait_until(lambda: tip_text(c.f))
    tip = tip_text(c.f) or ""
    check(f"{c.case}: tap on the greyed-out Downgrade icon shows the reason", icon.is_disabled() and tip.startswith("Downgrade\n")
          and "No older version" in tip, tip)


def firmware_store(browser, out, phone):
    """Device list, downgrade, Firmware tab and Logs tab – one helper per area (the last
    case changes the demo state). Two suites run at the same time, each with its own demos:
    phone True the phone viewports (360 px embedded, --full also 430 px dark) and the soft
    edges of the table, False the desktop ones (1440 px dark, --full also light)."""
    cases = (((360, "light", True), (430, "dark", False), (1440, "dark", False), (1440, "light", False)) if FULL
             else ((360, "light", True), (1440, "dark", False)))
    if phone:
        _touch_fade(browser, out)
    for index, (width, scheme, embedded) in enumerate(cases):
        if (width <= 700) != phone:
            continue
        last = index == len(cases) - 1
        case = f"features-{width}-{scheme}{'-embedded' if embedded else ''}"
        entry = "Downgrade"
        if index == 0:   # No stored older version (demo "idle") -> entry disabled, no dialog
            ctx, page, f, errors = open_page(browser, IDLE, width, scheme, embedded, init=DOWNGRADE_ICON)
            _reason_on_tap(SimpleNamespace(case=case, f=f))
            items = dict(menu_items(f, "Hall"))
            check(f"{case}: downgrade disabled without a stored older version", items.get(entry) is True, str(items))
            ctx.close()
            # Option "Allow downgrades" off (demo "missing"): no menu entry, no Firmware-tab icon
            ctx, page, f, errors = open_page(browser, MISSING, width, scheme, embedded)
            items = dict(menu_items(f, "Hall"))
            check(f"{case}: downgrade off – no menu entry", entry not in items, str(items))
            page.screenshot(path=out / f"{case}-downgrade-off.png")
            page.keyboard.press("Escape")
            f.click("#tab-firmware")
            pick_filter(f, "firmware", "All")
            icons = f.locator(".fw-row .actions button[aria-label^='Downgrade to']").count()
            check(f"{case}: downgrade off – no downgrade icon", icons == 0, str(icons))
            ctx.close()
        # The demo's Office desk does not answer the device health read: its 409 is expected
        ctx, page, f, errors = open_page(browser, FEATURES, width, scheme, embedded, ignore=("/upload/confirm", "/password/state", "/health"))

        c = SimpleNamespace(case=case, f=f, page=page, out=out, width=width, index=index, last=last, errors=errors)
        _device_list(c)
        _recently_updated(c)
        _security_strip(c)
        _layout(c)
        _keep_listed(c)
        _action_popups(c)
        _https_action(c)
        _name_tips(c)
        _short_versions(c)
        _battery(c)
        _device_health(c)
        _sections(c)
        _certificates(c)
        _try_again(c)
        _cert_actions(c)
        _install_steps(c)
        _download_line(c)
        _test_now_device(c)
        _next_steps(c)
        _downgrade(c)
        rows = _firmware_tab(c)
        _sorting_and_downgrade(c)
        _firmware_delete_and_upload(c, rows)
        _logs(c)

        check(f"{case}: no overflow", f.evaluate(OVERFLOW_JS) <= 0)
        check(f"{case}: no console errors", not errors, "; ".join(errors[:3]))
        ctx.close()
