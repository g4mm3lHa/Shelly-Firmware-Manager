// Certificates of Shellys reached over HTTPS: the status pill that asks for a review, the
// dialogs "Trust this certificate?", "Certificate changed", "Back to HTTP?" and "Trust n
// certificates?", the hint lines above the device list and the text of the row "Certificate"
// of the device details. The server names the state of every device in the field cert (null
// for HTTP): {state: trusted|untrusted|changed|https_off, sha256 (pinned, "AB:CD:…"), since,
// seen {sha256, issuer, not_before, not_after} (the certificate presented at the last failed
// attempt)}; https_off: the Shelly (pinned or not) refuses HTTPS while the same device answers over HTTP.
import {
  api, box, bulkResults, checkbox, closeModal, confirmDialog, devUrl, el, icon, message, messageBody, modal, modalOpen, readFirst, section, shaRow, t,
  table, tn, toast, ui, valueList, warnBox,
} from "./core.js";
import {render} from "./main.js";
import {serverText} from "./server-texts.js";

// ---- State
// States of a certificate that need the user's review
const REVIEW_STATES = ["untrusted", "changed", "https_off"];
/** True while the certificate of the device needs the user's review (not trusted yet, changed, or HTTPS switched off). */
export const needsReview = d => !!d && !!d.cert && REVIEW_STATES.includes(d.cert.state);
/** True while HTTPS is switched off on the device (nothing is sent to it until "Back to HTTP"). */
export const httpsOff = d => !!d && !!d.cert && d.cert.state === "https_off";
/** Devices whose certificate is not trusted yet and that are neither ignored nor removed
 *  (the hint line and "Trust all"; a changed certificate is always reviewed on its own). */
const waiting = devices => (devices || []).filter(d => d.cert && d.cert.state === "untrusted" && !d.ignored && !d.removed);
// Devices that switched HTTPS off and are neither ignored nor removed (their own hint line)
const switchedOff = devices => (devices || []).filter(d => httpsOff(d) && !d.ignored && !d.removed);
/** Text of the row "Certificate" of the device details (null for a device reached over HTTP). */
export function certificateState(d) {
  if (!d.cert) return null;
  if (d.cert.state === "changed") return t("Changed");
  if (d.cert.state === "https_off") return t("HTTPS switched off");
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
// Pill per state of a certificate to review: class, icon and label
const PILLS = {untrusted: ["p-cert-untrusted", "lock", () => t("Trust certificate")], changed: ["p-cert-changed", "lock", () => t("Certificate changed")],
  https_off: ["p-cert-off", "alert", () => t("HTTPS switched off")]};
/** Label of the pill of a device whose certificate needs a review (status as text: sorting, CSV). */
export const certLabel = d => PILLS[d.cert.state][2]();
/** Status pill of a device whose certificate needs a review: lock icon, yellow "Trust
 *  certificate" (not trusted yet) or red "Certificate changed"; red with an exclamation mark
 *  "HTTPS switched off"; a click opens the matching dialog. The ring pulses (CSS); the negative
 *  delay keeps its phase across re-renderings. */
export function certPill(d) {
  const [cls, name] = PILLS[d.cert.state];
  const p = el("button", null, "pill p-cert " + cls);
  p.type = "button";
  p.append(icon(name), el("span", certLabel(d)));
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
/** Red line above the device list while at least one Shelly switched HTTPS off ("n Shellys no
 *  longer answer over HTTPS"): one device opens "Back to HTTP?", several the filter "Attention"
 *  (each one is decided on its own). Null without one. */
export function httpsOffLine(devices) {
  const list = switchedOff(devices);
  if (!list.length) return null;
  const b = el("button", null, "cert-hint cert-hint-off"); b.type = "button";
  b.append(icon("alert"), el("span", tn(list.length, "1 Shelly no longer answers over HTTPS", "{n} Shellys no longer answer over HTTPS")),
    el("span", t("Review"), "cert-hint-link"));
  b.onclick = () => { if (list.length === 1) openCertificate(list[0]); else { ui.devFilter = "attention"; render(true); } };
  return b;
}

// ---- Dialogs of one device
const TRUST_TITLE = () => t("Trust this certificate?");
const CHANGED_TITLE = () => t("Certificate changed");
const HTTP_TITLE = () => t("Back to HTTP?");
/** Review the certificate of a device: reads it from the Shelly first (the probe route), then
 *  "Trust this certificate?" or "Certificate changed" with the certificate just read; a device
 *  that switched HTTPS off opens "Back to HTTP?" at once (nothing to read over HTTPS). */
async function openCertificate(d) {
  if (httpsOff(d)) { httpDialog(d); return; }
  const changed = d.cert && d.cert.state === "changed", title = changed ? CHANGED_TITLE() : TRUST_TITLE(), titleIcon = changed ? "alert" : "lock";
  const cert = await readFirst(title, t("Reading the certificate from the Shelly …"), () => api(`${devUrl(d)}/certificate/probe`, {}),
    titleIcon);
  if (!cert) return;   // failed, or closed (or replaced) while the certificate was read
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
/** "Back to HTTP?": the Shelly refuses HTTPS, the same device answers over plain HTTP. Red box
 *  with the reason, the trusted fingerprint and the hint that it is dropped (pinned devices only),
 *  the red box when it is expected; "Back to HTTP" only with the tick (the server takes the
 *  evidence again before it switches). */
function httpDialog(d) {
  const c = d.cert, [ack, ackLabel] = checkbox(t("I understand that the password of this Shelly is then sent unencrypted in my network"));
  confirmDialog({title: HTTP_TITLE(), icon: "alert", button: t("Back to HTTP"), cancel: t("Close"), ack,
    content: [
      messageBody(t(
        "“{name}” refuses HTTPS, but the same Shelly answers over plain HTTP at {ip}. Nothing is checked, installed or backed up until you decide.",
        {name: d.name, ip: d.ip || "–"}), "error"),
      c.sha256 ? section(c.since ? t("Trusted since {date}", {date: c.since}) : t("Trusted"), valueList([shaRow(c.sha256)])) : null,
      warnBox([t(
        "Expected after a factory reset or when HTTPS was switched off on the Shelly. If you did neither, someone may be tampering with your network.")],
      true),
      c.sha256 ? el("p", t("Back to HTTP drops the trusted certificate; the app then reaches the Shelly over HTTP and checks it."), "hint") : null,
      ackLabel].filter(Boolean),
    action: async () => {
      await api(`${devUrl(d)}/certificate/http`, {confirm: true, acknowledged: ack.checked});
      closeModal(); toast(t("{name}: back to HTTP", {name: d.name}));
    }});
}

// ---- Trust all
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
  confirmDialog({title, icon: "lock", button: tn(n, "Trust certificate", "Trust all {n}"), kind: "primary", ack,
    content: [el("p", tn(n, "1 Shelly only accepts HTTPS and has no trusted certificate yet.",
      "{n} Shellys only accept HTTPS and have no trusted certificate yet.")),
      section(t("Devices"), table("cert-table", [t("Device"), "IP", t("SHA-256 (start … end)")], ready.map(row))),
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
/** Result of "Trust all" per device (same look as the passwords of several devices): green check, red X, yellow "!"
 *  (skipped, with the reason). */
function bulkResult(title, results) {
  if (!modalOpen()) return;
  const text = r => r.result === "ok" ? t("Certificate trusted") : r.result === "skipped" ? t("Skipped: {reason}", {reason: serverText(r.message)}) :
    serverText(r.message);
  modal(`${title} – ${t("result")}`, bulkResults(results, text), [{text: t("Close"), kind: "primary"}], "lock");
}
