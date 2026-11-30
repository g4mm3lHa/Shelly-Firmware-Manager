// Certificates of Shellys reached over HTTPS: the status pill that asks for a review, the
// dialogs "Trust this certificate?", "Certificate changed" and "Trust n certificates?", the
// hint line above the device list and the text of the row "Certificate" of the device details.
// The server names the state of every device in the field cert (null for HTTP):
// {state: trusted|untrusted|changed, sha256 (pinned, "AB:CD:…"), since, seen {sha256, issuer,
// not_before, not_after} (the certificate presented at the last failed attempt)}.
import {
  api, box, checkbox, closeModal, confirmDialog, devUrl, el, icon, message, messageBody, modal, modalOpen, section, shaRow, t, tn, toast,
  valueList, warnBox,
} from "./core.js";
import {serverText} from "./server-texts.js";

// ---- State
/** True while the certificate of the device needs the user's review (not trusted yet or changed). */
export const needsReview = d => !!d && !!d.cert && (d.cert.state === "untrusted" || d.cert.state === "changed");
/** Devices whose certificate is not trusted yet and that are neither ignored nor removed
 *  (the hint line and "Trust all"; a changed certificate is always reviewed on its own). */
const waiting = devices => (devices || []).filter(d => d.cert && d.cert.state === "untrusted" && !d.ignored && !d.removed);
/** Text of the row "Certificate" of the device details (null for a device reached over HTTP). */
export function certificateState(d) {
  if (!d.cert) return null;
  if (d.cert.state === "changed") return t("Changed");
  if (d.cert.state === "untrusted") return t("Not trusted yet");
  return d.cert.since ? t("Trusted since {date}", {date: d.cert.since}) : t("Trusted");
}
// Lower-case hex of a fingerprint in "AB:CD:…" notation (the form the server takes)
const hexOf = sha => sha.replace(/:/g, "").toLowerCase();
// Start and end of a fingerprint ("4A:9C:E1:07…0B:CE") for the table of "Trust all"
const shortSha = sha => { const g = sha.split(":"); return `${g.slice(0, 4).join(":")}…${g.slice(-2).join(":")}`; };
// Validity of a certificate ("2025-03-01 to 2045-03-01"); null while a date is unknown
const validity = seen => seen.not_before && seen.not_after ? t("{from} to {to}", {from: seen.not_before, to: seen.not_after}) : null;

// ---- Status pill
// Length of one pulse of the ring around the pill (style.css: animation cert-pulse)
const PULSE_MS = 1600;
/** Status pill of a device whose certificate needs a review: lock icon, yellow "Trust
 *  certificate" (not trusted yet) or red "Certificate changed"; a click opens the matching
 *  dialog. The ring pulses (CSS); the negative delay keeps its phase across re-renderings. */
export function certPill(d) {
  const changed = d.cert.state === "changed";
  const p = el("button", null, "pill p-cert " + (changed ? "p-cert-changed" : "p-cert-untrusted"));
  p.type = "button";
  p.append(icon("lock"), el("span", changed ? t("Certificate changed") : t("Trust certificate")));
  p.style.animationDelay = `-${Date.now() % PULSE_MS}ms`;
  p.onclick = () => openCertificate(d);
  return p;
}

// ---- Hint line
/** Line above the device list while at least one certificate is not trusted yet ("n Shellys
 *  need their certificates trusted"): one device opens its dialog, several "Trust all". Null without one. */
export function certificateLine(devices) {
  const list = waiting(devices);
  if (!list.length) return null;
  const b = el("button", null, "cert-hint"); b.type = "button";
  b.append(icon("lock"), el("span", tn(list.length, "1 Shelly needs its certificate trusted", "{n} Shellys need their certificates trusted")),
    el("span", t("Review"), "cert-hint-link"));
  b.onclick = () => list.length === 1 ? openCertificate(list[0]) : openBulkTrust(list);
  return b;
}

// ---- Dialogs of one device
const TRUST_TITLE = () => t("Trust this certificate?");
const CHANGED_TITLE = () => t("Certificate changed");
/** Review the certificate of a device: reads it from the Shelly first (the probe route), then
 *  "Trust this certificate?" or "Certificate changed" with the certificate just read. */
export async function openCertificate(d) {
  const changed = d.cert && d.cert.state === "changed", title = changed ? CHANGED_TITLE() : TRUST_TITLE(), titleIcon = changed ? "alert" : "lock";
  const wait = el("p", t("Reading the certificate from the Shelly …"), "hint");
  modal(title, [wait], [{text: t("Cancel")}], titleIcon);
  let cert;
  try {
    cert = await api(`${devUrl(d)}/certificate/probe`, {});
  } catch (e) {
    if (wait.isConnected) message(title, e.message, "error", titleIcon);
    return;
  }
  if (!wait.isConnected) return;   // closed (or replaced) while the certificate was read
  const dev = {...d, cert};
  if (cert.state === "trusted") message(title, t("The Shelly presents the trusted certificate again."), "success", titleIcon);
  else if (!cert.seen) message(title, t("The certificate of the Shelly could not be read ({error})", {error: "–"}), "error", titleIcon);
  else if (cert.state === "changed") changedDialog(dev);
  else trustDialog(dev);
}
/** Send the reviewed fingerprint; the server reads the certificate again and pins it only if
 *  it is still the same. The list follows (closeModal reloads the state). */
async function trust(d, acknowledged) {
  await api(`${devUrl(d)}/certificate/trust`, {confirm: true, sha256: hexOf(d.cert.seen.sha256), acknowledged});
  closeModal(); toast(t("{name}: certificate trusted", {name: d.name}));
}
/** "Trust this certificate?": device, issuer, validity and fingerprint; the tick is optional. */
function trustDialog(d) {
  const seen = d.cert.seen, [ack, ackLabel] = checkbox(t("I have compared the fingerprint with the Shelly (optional but recommended)"));
  confirmDialog({title: TRUST_TITLE(), icon: "lock", button: t("Trust certificate"), kind: "primary",
    content: [
      el("p", t("“{name}” ({model}) only accepts encrypted connections (HTTPS). Its certificate is not trusted yet, so the app cannot check or update it.",
        {name: d.name, model: d.model || d.type || "Shelly"})),
      section(t("Certificate"), valueList([[t("Device"), [d.name, d.ip].filter(Boolean).join(" · ")], [t("Issued by"), seen.issuer],
        [t("Valid"), validity(seen)], shaRow(seen.sha256)])),
      el("p", t("The app then accepts only this certificate for this device. Anyone able to answer in your network while you confirm could present a different one: compare the fingerprint in your browser (padlock, certificate details of the device page) if you want to be sure."), "hint"),
      ackLabel],
    action: () => trust(d, ack.checked)});
}
/** "Certificate changed": the trusted and the presented fingerprint, the red box; "Trust new
 *  certificate" only with the tick. */
function changedDialog(d) {
  const c = d.cert, [ack, ackLabel] = checkbox(t("I know why the certificate changed"));
  confirmDialog({title: CHANGED_TITLE(), icon: "alert", button: t("Trust new certificate"), cancel: t("Close"), ack,
    content: [
      messageBody(t("“{name}” presents a different certificate than the one you trusted. Nothing is checked, installed or backed up until you decide.",
        {name: d.name}), "error"),
      c.sha256 ? section(c.since ? t("Trusted since {date}", {date: c.since}) : t("Trusted"), valueList([shaRow(c.sha256)])) : null,
      section(t("Presented now"), valueList([[t("Valid"), validity(c.seen)], shaRow(c.seen.sha256)])),
      warnBox([t(
        "Expected after a factory reset or a certificate upload on the Shelly. If you did neither, someone may be tampering with your network: do not trust it.")],
      true),
      ackLabel].filter(Boolean),
    action: () => trust(d, ack.checked)});
}

// ---- Trust all
// Result per device: icon and tone (same look as the passwords of several devices)
const RESULT_ICONS = {ok: ["check", "msg-success"], error: ["close", "msg-error"], skipped: ["alert", "msg-warning"]};
/** "Trust n certificates?": every device whose certificate is not trusted yet and was read at
 *  its last attempt (state cert.seen; the server reads each one again and pins it only if it
 *  is the same). The tick is required. Devices without a certificate read yet are counted
 *  below the table; without any read one the first device's own dialog opens instead. */
function openBulkTrust(list) {
  const ready = list.filter(d => d.cert.seen), unread = list.length - ready.length, n = ready.length;
  if (!n) { openCertificate(list[0]); return; }   // nothing read yet: the device's own dialog reads it
  const title = tn(n, "Trust 1 certificate?", "Trust {n} certificates?");
  const [ack, ackLabel] = checkbox(tn(n, "I trust this certificate", "I trust these {n} certificates"));
  const row = d => box("tr", null, el("td", d.name), el("td", d.ip || "–", "num"), el("td", shortSha(d.cert.seen.sha256), "mono cert-short"));
  const table = box("table", "cert-table", box("thead", null, box("tr", null, el("th", t("Device")), el("th", "IP"), el("th", t("SHA-256 (start … end)")))),
    box("tbody", null, ...ready.map(row)));
  confirmDialog({title, icon: "lock", button: tn(n, "Trust certificate", "Trust all {n}"), kind: "primary", ack,
    content: [el("p", tn(n, "1 Shelly only accepts HTTPS and has no trusted certificate yet.",
      "{n} Shellys only accept HTTPS and have no trusted certificate yet.")),
      section(t("Devices"), table),
      el("p", t("Each device is pinned to the certificate it presents now. Open a device to see the full fingerprint."), "hint"),
      unread ? el("p", tn(unread, "1 more Shelly has no certificate read yet – check it again or open it on its own.",
        "{n} more Shellys have no certificate read yet – check them again or open them on their own."), "hint") : null,
      ackLabel].filter(Boolean),
    action: async () => {
      modal(title, [el("p", t("Working on {count} …", {count: tn(n, "1 device", "{n} devices")}), "hint")], [], "lock");
      const r = await api("api/devices/certificates/trust", {confirm: true, acknowledged: ack.checked,
        devices: ready.map(d => ({id: d.id, sha256: hexOf(d.cert.seen.sha256)}))});
      bulkResult(title, r.results);
    }});
}
/** Result of "Trust all" per device: green check, red X, yellow "!" (skipped, with the reason). */
function bulkResult(title, results) {
  if (!modalOpen()) return;
  const count = k => results.filter(r => r.result === k).length;
  const text = r => r.result === "ok" ? t("Certificate trusted") : r.result === "skipped" ? t("Skipped: {reason}", {reason: serverText(r.message)}) :
    serverText(r.message);
  modal(`${title} – ${t("result")}`, [
    el("p", t("{done} done · {failed} failed · {skipped} skipped", {done: count("ok"), failed: count("error"), skipped: count("skipped")}), "hint"),
    box("div", "bulk-res", ...results.map(r => box("div", "bulk-res-row " + RESULT_ICONS[r.result][1],
      box("span", "msg-icon sm", icon(RESULT_ICONS[r.result][0])), box("span", "bulk-dev", el("span", r.name, "name"), el("span", text(r), "sub")))))],
  [{text: t("Close"), kind: "primary"}], "lock");
}
