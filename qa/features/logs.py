"""Firmware store suite, Logs tab area (demo "features" on 8805; the last case changes the demo state), and the
suite log_kinds: every entry kind of the fixture log_kinds.json rendered against the text snapshot log_kinds.txt."""

import json
from pathlib import Path

from features.base import IDLE, OVERFLOW_JS, check, dialog, refresh_state, wait_until

HERE = Path(__file__).resolve().parent
KINDS_FIXTURE = HERE / "log_kinds.json"   # one entry per kind and variant, old formats included
KINDS_SNAPSHOT = HERE / "log_kinds.txt"   # their rendering; deleted -> written again from the current code
# Text outline of the log list: day lines, then per entry its DOM (tags, classes, text, open state, delete button)
# and its visible text with every details element opened
OUTLINE_JS = """() => {
  const tag = n => n.tagName.toLowerCase() + [...n.classList].filter(c => c !== "unread").map(c => "." + c).join("")
    + (n.tagName === "DETAILS" ? (n.open ? " open" : " closed") : "") + (n.disabled ? " disabled" : "")
    + (n.dataset.key ? ` key=${n.dataset.key}` : "") + (n.getAttribute("aria-label") ? ` aria=${n.getAttribute("aria-label")}` : "");
  const walk = (n, depth, out) => {
    if (n.nodeType === 3) { out.push("  ".repeat(depth) + JSON.stringify(n.textContent)); return; }
    out.push("  ".repeat(depth) + tag(n));
    if (n.tagName !== "svg") [...n.childNodes].forEach(c => walk(c, depth + 1, out));
  };
  const out = [];
  for (const n of document.querySelectorAll("#log-list > *")) {
    if (n.classList.contains("day")) { out.push("# " + n.textContent); continue; }
    for (const e of n.children) {
      out.push("## entry");
      walk(e, 0, out);
      e.querySelectorAll("details").forEach(d => { d.open = true; });
      out.push("-- text", ...e.innerText.split("\\n").map(l => "| " + l));
    }
  }
  return out.join("\\n") + "\\n";
}"""


def _logs_after_check(c):
    """Logs tab open while a check runs: the log is fetched again as soon as the check
    has ended (no tab change needed), not only after the 30 s refresh."""
    case, f, page = c.case, c.f, c.page
    phase = {"busy": True}

    def state(route):
        headers = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
        s = route.fetch(headers=headers).json()
        if phase["busy"]:
            s["progress"] = {"kind": "all", "phase": "devices", "done": 1, "total": 25}
        else:
            s["last_scan"] = (s.get("last_scan") or 0) + 60
        route.fulfill(json=s)

    requests = []
    page.on("request", lambda r: "/api/logs" in r.url and requests.append(r.url))
    page.route("**/api/state", state)
    refresh_state(page, f)   # check running
    busy = len(requests)
    phase["busy"] = False
    refresh_state(page, f)   # check ended
    ended = wait_until(lambda: len(requests) > busy)
    page.unroute("**/api/state")
    check(f"{case}: Logs tab fetches the log when a check ends", busy == 0 and ended, f"{busy} / {len(requests)}")
    refresh_state(page, f)


def _logs(c):
    """Logs tab: no device groups, coloured findings, deleting an entry / the whole log (last case)."""
    case, f, page, out, last = c.case, c.f, c.page, c.out, c.last
    # Logs – no group bar, findings coloured by severity, delete one entry / all (last case)
    f.locator("#tab-logs").click()
    entries = f.locator("#log-list .log, #log-list .log-m")
    entries.first.wait_for()
    _logs_after_check(c)
    total = entries.count()
    check(f"{case}: entries of one device are not grouped (no side bar)", f.locator("#log-list [class*=grp]").count() == 0)
    check(f"{case}: delete icon per entry", f.locator("#log-list .log-del").count() == total, str(total))
    f.locator("#log-quiet").check()   # "Hide successful entries": warnings and errors stay
    sev = f.evaluate("[...document.querySelectorAll('#log-list .tag[class*=sev-]')].map(t => t.className)")
    check(f"{case}: Hide successful entries leaves warnings and errors only",
          sev and len(sev) < total and not any("sev-success" in s for s in sev), f"{len(sev)} / {total}")
    f.locator("#log-quiet").uncheck()
    wait_until(lambda: entries.count() == total)
    if c.width > 700:   # new log texts: check after an intermediate version, unverified installation
        text = f.locator("#log-list").inner_text()
        check(f"{case}: check after an intermediate version and unverified installation in the log",
              "After-intermediate-version check" in text and "Not verified by the update server" in text)
    if c.width > 700:   # desktop rows: user name and delete icon on one line
        offsets = f.evaluate("""() => [...document.querySelectorAll('#log-list .log')].filter(r => r.querySelector('.user').textContent)
          .map(r => { const m = e => { const b = e.getBoundingClientRect(); return b.top + b.height / 2; };
            const icon = r.querySelector('.log-del svg'); return Math.abs(m(r.querySelector('.user')) - m(icon)); })""")
        check(f"{case}: user name and delete icon on one line", offsets and max(offsets) < 1.5, str(offsets[:5]))
    else:   # phone tiles: user top right, beside the first summary line
        pos = f.evaluate("""() => { const t = document.querySelector('#log-list .log-m summary .first'), r = e => e.getBoundingClientRect();
          const u = t.querySelector('.user'), x = t.firstChild, tile = t.closest('.log-m');
          return {line: Math.abs(r(u).bottom - r(x).bottom) < 4, right: r(tile).right - r(u).right < 20, user: u.textContent}; }""")
        check(f"{case}: log tile – user top right beside the first line", pos["line"] and pos["right"] and pos["user"], str(pos))
    scheduled = f.locator("#log-list .log, #log-list .log-m", has_text="Firmware downloaded").first
    check(f"{case}: download names the user of its check", "Schedule" in scheduled.inner_text() if c.width > 700 else True)
    f.locator("#log-list summary", has_text="30.7 s").first.click()
    colours = f.evaluate("""() => { const ul = [...document.querySelectorAll('#log-list ul')].find(u => u.textContent.includes('Sauna'));
      return [...ul.children].map(li => li.className); }""")
    check(f"{case}: findings coloured by their own severity, then the ignored devices",
          colours == ["okc", "warnc", "bad", "neutral", "neutral"], str(colours))
    plain = f.evaluate("""() => { const li = [...document.querySelectorAll('#log-list li.neutral')]
        .find(l => l.textContent.startsWith('Garage door: ignored')), body = getComputedStyle(document.body).color;
      return !!li && getComputedStyle(li).color === body; }""")
    check(f"{case}: ignored devices in the normal text colour", plain)
    summary = f.locator("#log-list summary", has_text="30.7 s").first.inner_text()
    check(f"{case}: ignored devices counted in the summary", "2 ignored" in summary, summary)
    check(f"{case}: no overflow (logs)", f.evaluate(OVERFLOW_JS) <= 0)
    page.screenshot(path=out / f"{case}-logs.png", full_page=True)
    f.locator("#log-list .log-del").last.click()
    check(f"{case}: delete entry asks first", dialog(f)["title"] == "Delete log entry?")
    if last:
        f.locator("#dlg-btns button", has_text="Delete").click()
        check(f"{case}: entry deleted", wait_until(lambda: entries.count() == total - 1), str(entries.count()))
        f.locator("#log-clear").click()
        d = dialog(f)
        check(f"{case}: clear asks first", d["title"] == "Delete all logs?" and str(total - 1) in d["body"], d["body"][:120])
        f.locator("#dlg-btns button", has_text="Delete all").click()
        wait_until(lambda: entries.count() == 1)
        check(f"{case}: log cleared, one entry names the user", entries.count() == 1 and "Log cleared" in entries.first.inner_text(),
              entries.first.inner_text()[:80])
        page.screenshot(path=out / f"{case}-logs-cleared.png")
    else:
        f.locator("#dlg-btns button", has_text="Cancel").click()


def log_kinds(browser, out):
    """Every log entry kind and variant (fixture served for /api/logs, so the demo log stays as it is) on a
    desktop (1440 px, rows) and a phone (360 px, tiles), compared with the stored snapshot."""
    entries = json.loads(KINDS_FIXTURE.read_text())
    text = ""
    for width in (1440, 360):
        ctx = browser.new_context(viewport={"width": width, "height": 900}, has_touch=width <= 700, timezone_id="UTC", locale="en-US")
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e, errs=errors: errs.append(str(e)))
        page.route("**/api/logs", lambda route: route.fulfill(json=entries))
        page.goto(IDLE + "/ui/")
        page.wait_for_selector("#dev-cards table")
        page.locator("#tab-logs").click()
        rows = page.locator("#log-list .log, #log-list .log-m")
        count = len(entries["entries"])
        shown = wait_until(lambda rows=rows, count=count: rows.count() == count)
        check(f"log-kinds-{width}: all fixture entries shown", shown, f"{rows.count()} / {count}")
        text += f"### {width} px\n" + page.evaluate(OUTLINE_JS)
        check(f"log-kinds-{width}: no page errors", not errors, "; ".join(errors[:3]))
        ctx.close()
    if not KINDS_SNAPSHOT.exists():
        KINDS_SNAPSHOT.write_text(text)
        check("log kinds: snapshot written – review and commit it", False, str(KINDS_SNAPSHOT))
        return
    want = KINDS_SNAPSHOT.read_text()
    diff = ""
    if text != want:   # the first differing line; the whole rendering goes to the screenshot folder
        (out / "log_kinds-actual.txt").write_text(text)
        got, wanted = text.splitlines(), want.splitlines()
        diff = next((f"line {i + 1}: {a!r} != {b!r}" for i, (a, b) in enumerate(zip(got, wanted, strict=False)) if a != b),
                    f"{len(got)} / {len(wanted)} lines")
    check("log kinds: rendering equals the snapshot", text == want, diff)
