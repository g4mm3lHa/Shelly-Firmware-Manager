// Certificates of Shellys reached over HTTPS: the status pill that asks for a review, the
// dialogs "Trust this certificate?", "Certificate changed", "Back to HTTP?" and "Trust n
// certificates?", the hint lines above the device list, the section "HTTPS certificate" of the
// device details and the dialogs that set up, replace or remove a certificate created by this
// app, one device after the other on multiple devices (a run). The server names the state of every device in the field cert (null
// for HTTP): {state: trusted|untrusted|changed|https_off, sha256 (pinned, "AB:CD:…"), since,
// seen {sha256, issuer, not_before, not_after} (the certificate presented at the last failed
// attempt), origin (app|factory|other|null: who made the pinned certificate), issuer (of the pin)};
// https_off: the Shelly (pinned or not) refuses HTTPS while the same device answers over HTTP.
// https_unused (bool): HTTPS is on on the Shelly, but the app reaches it over HTTP (cert stays null).
// cert_offer (setup|manage|null) names what the app can do with the device's certificate,
// cert_blocker why it cannot start now; the app-wide cert_job follows the one running action: its
// fields describe the device it works on, its run ({total, index, pending, results}) the devices of
// a run (null for one device).
import {
  api, attachTip, box, bulkResults, checkLine, checkbox, closeModal, confirmDialog, devUrl, el, icon, message, messageBody, modal, modalOpen, readFirst,
  section, setTip, shaRow, t, table, tn, toast, ui, valueList, warnBox,
} from "./core.js";
import {render} from "./main.js";
import {follow} from "./backups.js";
import {blockerText} from "./devices.js";
import {featureStrip} from "./device-settings.js";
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
/** Text of the row "Status" of the section "HTTPS certificate" (null for a device reached over HTTP). */
function certificateState(d) {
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


// ---- Section "HTTPS certificate" of the device details
// Text of the row "Origin" per origin of the pinned certificate ("other": the issuer itself)
const ORIGINS = {app: () => t("Created by this app"), factory: () => t("Factory certificate (Shelly)")};
/** Text of the row "Origin": who made the pinned certificate (null: not known, row hidden). */
const originText = c => c && c.origin ? (ORIGINS[c.origin] ? ORIGINS[c.origin]() : c.issuer || null) : null;
/** Button of the section; while cert_blocker names a reason it is greyed out with the reason as tooltip. */
function offerButton(d, label, open) {
  const b = el("button", label, "small"); b.type = "button";
  if (d.cert_blocker) { b.disabled = true; setTip(b, t("Not available – {reason}", {reason: serverText(blockerText(d.cert_blocker, d))})); }
  b.onclick = () => { if (!b.disabled) open(d); };
  return b;
}
/** Section "HTTPS certificate" of the device details: status (HTTP: none), origin and the
 *  pinned fingerprint; below them "Set up HTTPS certificate" (cert_offer setup) or "Replace
 *  certificate" and "Remove certificate" (cert_offer manage) like the button of "Backups". */
export function certificateSection(d) {
  const c = d.cert, offer = d.cert_offer;
  const buttons = offer === "setup" ? [offerButton(d, t("Set up HTTPS certificate"), openSetup)]
    : offer === "manage" ? [offerButton(d, t("Replace certificate"), openReplace), offerButton(d, t("Remove certificate"), openRemove)] : [];
  return section(t("HTTPS certificate"), valueList([[t("Status"), c ? certificateState(d) : t("None – the Shelly is reached over HTTP")],
    [t("Origin"), originText(c)], c && c.sha256 ? shaRow(c.sha256) : [null, null]]),
  buttons.length ? box("div", "bk-more cert-btns", ...buttons) : null);
}

// ---- Action icon "HTTPS" and its popup
// What HTTPS means for the device, derived from cert, https_unused and cert_offer: on = reached over HTTPS with a
// trusted certificate (the app uses it); review = reached over HTTPS, but the certificate is not
// trusted yet, changed or HTTPS is switched off (the app sends nothing until it is decided);
// unused = reached over HTTP although HTTPS is on on the Shelly (https_unused) and the app can set up a
// certificate; setup = reached over HTTP and the app can set up a certificate (the rule of the button
// "Set up HTTPS certificate"); none = not available, also with https_unused (Gen1, firmware below 2.0,
// battery device, removed, ignored, …).
const HTTPS_LOOKS = {on: ["c-good", "good"], review: ["c-warn", "warn"], unused: ["c-warn", "warn"], setup: ["c-plain", "neutral"],
  none: ["c-plain", "off"]};
/** HTTPS state of a device for its action icon and popup: on | review | unused | setup | none. */
function httpsState(d) {
  if (d.cert) return d.cert.state === "trusted" ? "on" : "review";
  if (d.cert_offer !== "setup") return "none";
  return d.https_unused ? "unused" : "setup";
}
/** Why a device reached over HTTP cannot get a certificate from the app (cert_offer null). */
function unavailableReason(d) {
  if (d.gen === 1) return t("Gen1 Shellys have no HTTPS");
  if (d.battery === true) return t("not for battery devices");
  if (d.removed) return t("the device was removed from Home Assistant");
  if (d.ignored) return t("the device is ignored");
  if (d.address_issue || !d.ip) return t("no usable address");
  if (d.install_blocker === "other_shelly") return blockerText("other_shelly", d);
  if (!d.version) return t("the firmware version is not known yet – check the Shelly first");
  return t("needs a Shelly of Gen2 or later with firmware 2.0 or later");
}
// Tooltip and accessible name of the action icon of a certificate to review, per cert.state
const REVIEW_TEXTS = {untrusted: () => t("HTTPS: on – the certificate is not trusted yet, the app sends nothing until you trust it"),
  changed: () => t("HTTPS: on – the certificate changed, the app sends nothing until you trust it again"),
  https_off: () => t("HTTPS: switched off on the Shelly – the app does not use it")};
/** Tooltip and accessible name of the action icon "HTTPS" of a device. */
function httpsText(d) {
  const state = httpsState(d);
  if (state === "on") return t("HTTPS: on – used by the app, certificate trusted");
  if (state === "review") return REVIEW_TEXTS[d.cert.state]();
  if (state === "unused") return t("HTTPS: on on the Shelly – not used by the app, it is reached over HTTP");
  if (state === "setup") return t("HTTPS: not set up – the Shelly is reached over HTTP");
  return t("HTTPS: not available – {reason}", {reason: unavailableReason(d)});
}
// Pill of the status strip of the popup per state (a certificate to review shows its status pill instead)
const HTTPS_PILLS = {on: () => t("Trusted"), unused: () => t("Not used"), setup: () => t("Not set up"), none: () => t("Not available")};
/** Popup "HTTPS – <name>" of the action icon and the row menu entry: status strip (a certificate to
 *  review: its pill, which opens the review dialog), for an unavailable device the reason, then the
 *  section "HTTPS certificate" of the device details with its buttons (set up, replace, remove). */
export function openHttps(d) {
  const state = httpsState(d), strip = featureStrip("certificate", t("HTTPS"), HTTPS_LOOKS[state][1], state === "review" ? null : HTTPS_PILLS[state]());
  if (state === "review") { const p = certPill(d); p.classList.add("fs-pill"); strip.append(p); }
  modal(`${t("HTTPS")} – ${d.name}`, [strip, state === "none" ? el("p", httpsText(d), "hint") : null, certificateSection(d)].filter(Boolean));
}
/** Action icon "HTTPS" (certificate): green while the app uses HTTPS with a trusted certificate,
 *  yellow while a certificate waits for a review or HTTPS is on on the Shelly but not used, neutral while HTTPS is not set up, greyed out
 *  (aria-disabled, the popup explains why) while not available. labeled = phone tile button. */
export function httpsAction(d, labeled) {
  const state = httpsState(d), text = httpsText(d);
  const b = el("button", null, `act https ${HTTPS_LOOKS[state][0]}`); b.type = "button";
  b.append(icon("certificate")); if (labeled) b.append(el("span", t("HTTPS")));
  b.setAttribute("aria-label", text); attachTip(b, () => text);
  if (state === "none") b.setAttribute("aria-disabled", "true");   // keeps hover/focus/tap for the explanation
  b.onclick = () => openHttps(d);
  return b;
}

// ---- Set up, replace, remove
const SETUP_TITLE = () => t("Set up HTTPS certificate?");
const REPLACE_TITLE = () => t("Replace HTTPS certificate?");
const REMOVE_TITLE = () => t("Remove HTTPS certificate?");
// Server texts of a failed job that get a hint below the error (the English originals)
const CERT_MISMATCH = "The Shelly presents a different certificate than the one just created – nothing was pinned";
const CERT_TIMEOUT = "The Shelly did not answer over HTTPS after its restart – nothing was pinned; check it again later";
const CERT_REMOVE_TIMEOUT = "The Shelly did not answer after its restart – check it again later";
/** "<name> · <IP>" of a device. */
const nameIp = d => [d.name, d.ip].filter(Boolean).join(" · ");
/** Model of a device for the explanations ("Shelly" while unknown). */
const modelOf = d => d.model || d.type || "Shelly";
/** Section "New certificate": what the app creates (self-signed EC P-256 for the IP address, 10 years). */
const newSection = d => section(t("New certificate"), valueList([[t("Device"), nameIp(d)], [t("Type"), t("Self-signed, EC P-256")],
  [t("Issued for"), t("IP address {ip}", {ip: d.ip || "–"})], [t("Valid"), t("10 years")]]));
/** Section "Current certificate": origin, issuer (factory certificate), since when it is trusted and its fingerprint. */
const currentSection = d => section(t("Current certificate"), valueList([[t("Origin"), originText(d.cert)],
  [t("Issued by"), d.cert.origin === "factory" ? d.cert.issuer : null], [t("Trusted since"), d.cert.since], shaRow(d.cert.sha256)]));
/** Step 2 of the three dialogs of device d: the yellow question, the hint, the required tick and the red
 *  button; "Back" returns to step 1. send() starts the job (an error keeps the title). */
function confirmStep(d, {kind, title, titleIcon, question, hint, tick, button, back, send}) {
  const [ack, ackLabel] = checkbox(tick);
  confirmDialog({title, icon: titleIcon, button, cancel: t("Back"), back, ack,
    content: [messageBody(question, "warning"), el("p", hint, "hint"), ackLabel],
    action: async () => { await send(); keepJob({id: d.id, toast: false}); openProgress(kind, d, d.id); }});
}
/** "Set up HTTPS certificate?" of a device reached over HTTP: step 1 explains what happens,
 *  – yellow, only while HTTPS is already on on the Shelly (https_unused) – that its present
 *  certificate gets replaced, the new certificate and – yellow – that the key travels once
 *  without encryption; blue "Continue" leads to the confirmation with its required tick. */
function openSetup(d) {
  modal(SETUP_TITLE(), [
    el("p", [t("The app creates a certificate for “{name}” ({model}), stores it on the Shelly and restarts it.", {name: d.name, model: modelOf(d)}),
      t("From then on the app reaches this Shelly over HTTPS only and accepts exactly this certificate.")].join(" ")),
    d.https_unused ? warnBox([t("HTTPS is already on on this Shelly. Setting up replaces its present certificate with one created by the app.")]) : null,
    newSection(d),
    warnBox([[t("The private key is sent to the Shelly once without encryption, because the Shelly only speaks HTTP until then."),
      t("Anyone able to read along in your network at that moment can copy the key.")].join(" "),
    t("The key is made for this Shelly only. The app never stores or logs it.")]),
    el("p", t("Browsers show a warning for a self-signed certificate. If something goes wrong, nothing is trusted and the Shelly stays on HTTP."), "hint")]
    .filter(Boolean),
  [{text: t("Cancel"), cancel: true}, {text: t("Continue"), kind: "primary", action: async () => {
    confirmStep(d, {kind: "setup", title: SETUP_TITLE(), titleIcon: "lock",
      question: t("Set up the certificate on “{name}” now? The Shelly restarts and is not reachable for about a minute.", {name: d.name}),
      hint: t("The private key travels through your network once without encryption."), tick: t("I understand that the key is sent unencrypted once"),
      button: t("Set up certificate"), back: () => openSetup(d),
      send: () => api(`${devUrl(d)}/certificate/create`, {confirm: true, acknowledged: true, replace: false})});
  }}], "lock");
}
/** "Replace HTTPS certificate?" of a trusted device: the current and the new certificate; a
 *  factory certificate gets the yellow warning that others stop trusting the device. Sent over
 *  the pinned connection, so no hint about an unencrypted key. */
function openReplace(d) {
  modal(REPLACE_TITLE(), [
    el("p", [t("The app creates a new certificate for “{name}” ({model}), replaces the one on the Shelly and restarts it.", {name: d.name, model: modelOf(d)}),
      t("The app then accepts only the new certificate.")].join(" ")),
    currentSection(d), newSection(d),
    d.cert.origin === "factory" ? warnBox([[t("This is the factory certificate of the Shelly."),
      t("Browsers, apps and other Shellys that trust Shelly's certificates do not trust the new self-signed one.")].join(" "),
    t("The factory certificate is not lost: “Remove certificate” brings it back.")]) : null,
    el("p", t("The new key is sent over the trusted HTTPS connection. If something goes wrong, the app keeps the certificate it trusts now."), "hint")]
    .filter(Boolean),
  [{text: t("Cancel"), cancel: true}, {text: t("Continue"), kind: "primary", action: async () => {
    confirmStep(d, {kind: "replace", title: REPLACE_TITLE(), titleIcon: "lock",
      question: t("Replace the certificate of “{name}” now? The Shelly restarts and is not reachable for about a minute.", {name: d.name}),
      hint: d.cert.since ? t("The certificate trusted since {date} is no longer accepted afterwards.", {date: d.cert.since})
        : t("The certificate trusted now is no longer accepted afterwards."),
      tick: t("Replace the existing certificate"), button: t("Replace certificate"), back: () => openReplace(d),
      send: () => api(`${devUrl(d)}/certificate/create`, {confirm: true, acknowledged: true, replace: true})});
  }}], "lock");
}
/** True while the device has a password: stored in the app or protection on at the last read. */
const hasPassword = d => !!(d.password_set || d.auth_enabled);
/** "Remove HTTPS certificate?" of a trusted device (red trash icon): what is removed, the
 *  current certificate and both ways it can end (factory certificate back, or HTTPS off: the
 *  app goes straight back to HTTP, the password line only for a device with a password); a
 *  device that presents its factory certificate gets the yellow warning that it likely changes nothing. */
function openRemove(d) {
  modal(REMOVE_TITLE(), [
    el("p", [
      t("The app removes the certificate from “{name}” ({model}), together with its key and the CA bundle for client certificates, and restarts the Shelly.",
        {name: d.name, model: modelOf(d)}), t("The app no longer trusts the removed certificate.")].join(" ")),
    currentSection(d),
    section(t("Afterwards"), box("ul", "prechk cert-after",
      checkLine("warn", t("Shelly with a factory certificate"), [
        t("It always falls back to its factory certificate. HTTPS stays on; you confirm the factory certificate in “Trust this certificate?”."),
        t("Until you trust it, nothing is checked, installed or backed up.")].join(" ")),
      checkLine("warn", t("Shelly without a factory certificate"), [t("HTTPS is off; the app reaches the Shelly over HTTP again."),
        hasPassword(d) ? t("The password of the Shelly then travels unencrypted in your network.") : null].filter(Boolean).join(" ")))),
    d.cert.origin === "factory" ? warnBox([[t("The Shelly presents its factory certificate now."),
      t("Removing it changes nothing in the end: the Shelly restores it at the restart, and you have to trust it again.")].join(" ")]) : null].filter(Boolean),
  [{text: t("Cancel"), cancel: true}, {text: t("Continue"), kind: "primary", action: async () => {
    confirmStep(d, {kind: "remove", title: REMOVE_TITLE(), titleIcon: "delete",
      question: t("Remove the certificate from “{name}” now? The Shelly restarts and is not reachable for about a minute.", {name: d.name}),
      hint: t("This cannot be undone. A Shelly with a factory certificate falls back to it; any other Shelly switches HTTPS off."),
      tick: t("Remove the certificate and no longer trust it"), button: t("Remove certificate"), back: () => openRemove(d),
      send: () => api(`${devUrl(d)}/certificate/remove`, {confirm: true, acknowledged: true})});
  }}], "delete");
}

// ---- Progress and result
// Steps of a certificate job as the server reports them (cert_job.step); a removal has no "create",
// and its restart line includes reading what the Shelly presents afterwards
const JOB_STEPS = {setup: ["create", "send", "restart", "verify"], replace: ["create", "send", "restart", "verify"], remove: ["send", "restart"]};
// Title and title icon per kind of job
const JOB_TITLES = {setup: [SETUP_TITLE, "lock"], replace: [REPLACE_TITLE, "lock"], remove: [REMOVE_TITLE, "delete"]};
// States read without a job before the progress dialog closes (the job was closed elsewhere)
const MISSING_POLLS = 3;
// Key of the job this browser tab started (sessionStorage: kept across a reload of the page)
const JOB_KEY = "shelly-firmware-manager:cert-job";
/** The job this tab started: {id (the device ID = the job's id) or run: true (a run over several
 *  devices; the job's id then changes with the device it works on), toast (true: its dialog was
 *  closed while it ran, its end shows a toast)}; null: none. certJobDone follows it. */
let mine = (() => {
  try {
    const v = JSON.parse(window.sessionStorage.getItem(JOB_KEY) || "null");
    return v && (typeof v.id === "string" || v.run === true) ? v : null;
  }
  catch (e) { return null; }   // storage blocked or damaged: nothing to follow
})();
// States read in a row without the job of this tab (certJobDone forgets it after MISSING_POLLS)
let mineMissing = 0;
/** Remember the job of this tab (null forgets it); without browser storage for this page only. */
function keepJob(value) {
  mine = value; mineMissing = 0;
  try { if (value) window.sessionStorage.setItem(JOB_KEY, JSON.stringify(value)); else window.sessionStorage.removeItem(JOB_KEY); }
  catch (e) { /* page only */ }
}
/** The device of a job in the state (the job's id is the device ID; else by the name it names). */
const jobDevice = (s, job) => (s.devices || []).find(x => x.id === job.id) || (s.devices || []).find(x => x.name === job.device) || {name: job.device};
/** Forget a finished job here and on the server (the close route has no effect while it runs). */
const closeJob = () => { keepJob(null); return api("api/devices/certificate/close", {}).catch(() => {}); };
/** The job of one device with the given id in the state (null: none, or a run is going on). */
const singleJob = (s, id) => s.cert_job && s.cert_job.id === id && !s.cert_job.run ? s.cert_job : null;
/** The run over several devices in the state (null: none). */
const runJob = s => s.cert_job && s.cert_job.run ? s.cert_job : null;
/** Lines of the check list per step of the job (title, text below it). */
function stepLines(job, d) {
  const over = job.kind === "setup" ? t("Over HTTP to {ip}", {ip: d.ip || "–"}) : t("Over HTTPS to {ip}", {ip: d.ip || "–"});
  if (job.kind === "remove") {
    return [[t("Remove the certificate from the Shelly"), over],
      [t("Restart the Shelly"), t("Then read what it presents: its factory certificate or plain HTTP")]];
  }
  return [[t("Create key and certificate"), t("In this app, in memory only")], [t("Send both to the Shelly"), over], [t("Restart the Shelly"), null],
    [t("Read the certificate over HTTPS and compare it"), t("Trusted only if it is the one just created")]];
}
/** Check list of the steps of a job (current: kind, step, finished, ok) for device dev: done steps green, the
 *  running one with a spinner (red once the job failed there), the others waiting. */
function jobLines(current, dev) {
  const steps = JOB_STEPS[current.kind] || JOB_STEPS.setup, failed = current.finished && !current.ok;
  const pos = steps.indexOf(current.step), at = current.finished && current.ok ? steps.length : pos < 0 ? steps.length - 1 : pos;
  const state = i => i < at ? "ok" : i === at ? (failed ? "err" : "run") : "wait";
  return stepLines(current, dev).map(([name, text], i) => checkLine(state(i), name, text));
}
/** Progress of the certificate job of kind with the given id (the device ID; cert_job of the
 *  state): one line per step, the running one with a spinner. The dialog may be closed
 *  meanwhile – also before the state named the job – the job goes on and its end shows a toast;
 *  once finished the result replaces it. */
function openProgress(kind, d, id) {
  const list = el("ul", null, "prechk"), head = box("div", null, list), note = el("p", null, "hint");
  head.setAttribute("role", "status");
  let job = null, missing = 0;
  const [title, titleIcon] = JOB_TITLES[kind] || JOB_TITLES.setup;
  const draw = (current, dev) => list.replaceChildren(...jobLines(current, dev));
  draw({kind, step: (JOB_STEPS[kind] || JOB_STEPS.setup)[0]}, d);
  note.textContent = t("The Shelly restarts once. This takes about a minute; you can close this dialog, the work goes on.");
  const close = async () => {
    if (job && job.finished) await closeJob(); else keepJob({id, toast: true});
    closeModal();
  };
  modal(title(), [head, note], [{text: t("Close"), cancel: true, action: close}], titleIcon);
  follow(head, s => {
    job = singleJob(s, id);
    if (!job && ++missing < MISSING_POLLS) return false;   // the state may not name the job just started yet
    if (!job) { keepJob(null); closeModal(); return true; }   // closed elsewhere
    const dev = jobDevice(s, job);
    draw(job, dev);
    if (!job.finished) return false;
    showResult(job, dev);
    return true;
  });
}
// Hint below the error of a failed job per kind and server text. A failed replacement leaves the
// Shelly presenting another certificate than the pinned one: its status shows "Certificate changed"
const ERROR_HINTS = {
  setup: {[CERT_MISMATCH]: () => t("Remove the certificate in the web UI of the Shelly (Settings → TLS configuration) or try again."),
    [CERT_TIMEOUT]: () => t("Check the Shelly, then use “Check for updates”: if it answers over HTTPS, the app asks you to trust its certificate.")},
  replace: {[CERT_MISMATCH]: () => t("The Shelly now presents another certificate; review it in its status (“Certificate changed”)."),
    [CERT_TIMEOUT]: () => t(
      "Check the Shelly, then use “Check for updates”: if it presents the new certificate, review it in its status (“Certificate changed”).")},
  remove: {[CERT_REMOVE_TIMEOUT]: () => [t("The removed certificate is no longer trusted."),
    t("Once the Shelly answers, its status asks you to trust its certificate or to go back to HTTP.")].join(" ")},
};
/** Section "Certificate sent to the Shelly" of a failed set-up or replacement whose certificate had already been
 *  sent (sha256 set, not verified): device, validity and fingerprint with the hint how to recognise it later;
 *  [] when nothing was sent. */
function sentSection(job, d) {
  if (!job.sha256 || job.ok || job.kind === "remove") return [];
  return [section(t("Certificate sent to the Shelly"), valueList([[t("Device"), t("{name} · {ip}", {name: d.name || job.device || "–", ip: d.ip || "–"})],
    [t("Valid"), validity(job)], shaRow(job.sha256)])),
  el("p", t(
    "This is the certificate the app created and sent; it is not trusted yet. If the Shelly presents a certificate with this fingerprint later (“Trust this certificate?” or the certificate details in your browser), it is this one."), "hint")];
}
/** Result of a finished job: the new certificate (setup, replace) with the hint on Home Assistant,
 *  the way on after a removal (blue button to "Review certificate"; back on HTTP: Close only;
 *  "Back to HTTP" while the device still shows HTTPS switched off), or the error with a hint. Every
 *  way of closing forgets the job on the server. */
function showResult(job, d) {
  const [title, titleIcon] = JOB_TITLES[job.kind] || JOB_TITLES.setup;
  const close = async () => { await closeJob(); closeModal(); };
  const closeButton = {text: t("Close"), cancel: true, action: close};
  if (!job.ok) {
    const hint = (ERROR_HINTS[job.kind] || ERROR_HINTS.setup)[job.error];
    const error = job.error ? serverText(job.error) : t("The certificate was not changed.");
    const text = t("“{name}”: {error}", {name: d.name || job.device || "–", error});
    modal(title(), [messageBody(text, "error"), hint ? el("p", hint(), "hint") : null, ...sentSection(job, d)].filter(Boolean), [closeButton], titleIcon);
    return;
  }
  if (job.kind === "remove") {
    const off = job.after === "http";
    // HTTPS off and the same device over HTTP: the server went straight back to HTTP (the tick of the removal
    // confirmed it). Only a device that still shows "HTTPS switched off" (it moved meanwhile) needs "Back to HTTP?".
    if (off && !httpsOff(d)) {
      modal(title(), [messageBody(t("Certificate removed. HTTPS is now off on “{name}”; the app reaches the Shelly over plain HTTP at {ip} again.",
        {name: d.name, ip: d.ip || "–"}), "success")], [closeButton], titleIcon);
      return;
    }
    const text = off ? t("Certificate removed. HTTPS is now off on “{name}”; the Shelly answers over plain HTTP at {ip}.", {name: d.name, ip: d.ip || "–"})
      : t("Certificate removed. “{name}” fell back to its factory certificate and still answers over HTTPS only.", {name: d.name});
    const next = async () => { await closeJob(); if (d.id && d.cert) openCertificate(d); else closeModal(); };
    modal(title(), [messageBody(text, "success"), el("p", off ? t("Nothing is checked, installed or backed up until you confirm the way back to HTTP.")
      : t("Nothing is checked, installed or backed up until you trust the factory certificate."), "hint")],
    [closeButton, {text: off ? t("Back to HTTP") : t("Review certificate"), kind: "primary", action: next}], titleIcon);
    return;
  }
  const text = job.kind === "replace" ? t("“{name}” now presents its new certificate. The app trusts only the new one.", {name: d.name})
    : t("“{name}” now answers over HTTPS. The app trusts its new certificate.", {name: d.name});
  modal(title(), [messageBody(text, "success"),
    section(t("Certificate"), valueList([[t("Device"), nameIp(d)],
      [t("Valid"), job.not_before && job.not_after ? t("{from} to {to}", {from: job.not_before, to: job.not_after}) : null],
      job.sha256 ? shaRow(job.sha256) : [null, null]])),
    el("p", t("Your browser shows this fingerprint in the certificate details of the device page."), "hint"),
    el("p", t("The Shelly keeps HTTP on: Home Assistant keeps using HTTP, only this app uses HTTPS with the trusted certificate."), "hint"),
    el("p", t("Tip: “Reconfigure” the Shelly integration with port 443 and “Verify SSL certificate” off – encrypted, no certificate check."),
      "hint")],
  [closeButton], titleIcon);
}
/** Called with every new state, for the job this tab started (also before a reload): while its
 *  dialog is closed it opens again with the progress or the result (the page was loaded anew)
 *  once no other dialog is open; a job whose dialog was closed while it ran shows a toast once
 *  it has finished (success or its error), then it is forgotten on the server. A job missing
 *  from MISSING_POLLS states in a row (closed elsewhere) is forgotten. */
export function certJobDone(s) {
  if (!mine) return;
  const run = mine.run === true, job = run ? runJob(s) : singleJob(s, mine.id);
  if (!job) { if (++mineMissing >= MISSING_POLLS) keepJob(null); return; }
  mineMissing = 0;
  if (!mine.toast) {
    if (!modalOpen()) { if (run) openRunProgress(); else openProgress(job.kind, jobDevice(s, job), job.id); }
    return;
  }
  if (!job.finished) return;
  keepJob(null);
  if (run) {   // the counts of the run, yellow when a device failed
    const results = job.run.results || [], count = k => results.filter(r => r.result === k).length;
    toast(`${RUN_RESULT_TITLE()}: ${t("{done} done · {failed} failed · {skipped} skipped",
      {done: count("ok"), failed: count("error"), skipped: count("skipped")})}`, count("error") > 0);
    closeJob();
    return;
  }
  const vars = {name: job.device};
  if (job.ok) {
    toast(job.kind === "remove" ? t("{name}: certificate removed", vars) : job.kind === "replace" ? t("{name}: certificate replaced", vars)
      : t("{name}: HTTPS certificate set up", vars));
  }
  else toast(t("{name}: certificate action failed – {error}", {name: job.device, error: serverText(job.error) || "–"}), true);
  closeJob();
}

// ---- Set up certificates on multiple devices (a run)
// Started from the dialog "Device settings" (choice "HTTPS certificate"): every chosen device gets
// a certificate and a key of its own, one device after the other, exactly as the set-up of one
// device; a device that fails or cannot be set up does not stop the run. The progress shows the
// devices done, the running one with its four steps and the next ones; the result the full
// fingerprint of every device (also of a certificate that was sent but could not be verified).
const RUN_TITLE = () => t("Set up HTTPS certificates?");
const RUN_RESULT_TITLE = () => t("Set up HTTPS certificates – result");
// Line of a finished device of the run in the progress, by its result
const RUN_STATES = {ok: "ok", error: "err", skipped: "warn"};
/** Confirmation of a run over the devices with the given IDs (step 2 of "Device settings"): question, names, hint and
 *  the required tick; red "Set up on n devices" starts it, "Back" runs back() (step 1 with the same choice). */
export function openCertificateRun(ids, back) {
  const devices = ids.map(id => ((ui.state && ui.state.devices) || []).find(d => d.id === id)).filter(Boolean), n = devices.length;
  const [ack, ackLabel] = checkbox(t("I understand that each key is sent unencrypted once"));
  confirmDialog({title: RUN_TITLE(), icon: "lock", button: tn(n, "Set up on {n} device", "Set up on {n} devices"), cancel: t("Back"), back, ack,
    content: [messageBody(tn(n, "Set up a certificate on {n} device now? The Shelly restarts; it is not reachable for about a minute.",
      "Set up a certificate on {n} devices now? The Shellys restart one after the other; each is not reachable for about a minute."), "warning"),
    el("p", devices.map(d => d.name || "?").join(", "), "hint"),
    el("p", t("Each private key travels through your network once without encryption. Every Shelly gets its own key and certificate."), "hint"),
    ackLabel],
    action: async () => {
      const r = await api("api/devices/certificates/create", {devices: devices.map(d => d.id), confirm: true, acknowledged: ack.checked});
      keepJob({run: true, toast: false}); openRunProgress(r.total || n);
    }});
}
/** Line of a finished device in the progress: trusted with the short fingerprint, the error or why it was skipped. */
function runLine(r) {
  const text = r.result === "ok" ? (r.sha256 ? t("Answers over HTTPS · certificate trusted · {sha}", {sha: shortSha(r.sha256)})
    : t("Answers over HTTPS · certificate trusted"))
    : r.result === "skipped" ? t("Skipped: {reason}", {reason: serverText(r.message)}) : serverText(r.message);
  return checkLine(RUN_STATES[r.result] || "wait", r.name || "?", text);
}
/** Progress of the run of this tab: "device x of n" with a bar, then "Done", the running device with its steps and
 *  "Next". The dialog may be closed – the run goes on and its end shows a toast; once finished the result replaces it.
 *  total: the number of devices while the state does not name the run yet. */
function openRunProgress(total) {
  const status = el("span"), bar = el("progress"), body = el("div");
  const head = box("div", "progress bk-progress", el("span", null, "spinner"), status, bar);
  head.setAttribute("role", "status");
  if (total) { status.textContent = t("Setting up certificates … device {x} of {n}", {x: 1, n: total}); bar.max = total; bar.value = 0; }
  let job = null, missing = 0;
  const draw = (current, s) => {
    const run = current.run, results = run.results || [], done = new Set(results.map(r => r.id));
    status.textContent = t("Setting up certificates … device {x} of {n}", {x: run.index || Math.min(results.length + 1, run.total), n: run.total});
    bar.max = run.total || 1; bar.value = results.length;
    const dev = jobDevice(s, current), running = current.id && !done.has(current.id);
    const next = (run.pending || []).filter(p => p.id !== current.id);
    body.replaceChildren(...[
      results.length ? section(t("Done"), box("ul", "prechk", ...results.map(runLine))) : null,
      running ? section(dev.name || current.device || "–", box("ul", "prechk", ...jobLines({...current, finished: false}, dev))) : null,
      next.length ? section(t("Next"), box("ul", "prechk", ...next.map(p => checkLine("wait", p.name || "?", t("Waiting"))))) : null].filter(Boolean));
  };
  const close = async () => {
    if (job && job.finished) await closeJob(); else keepJob({run: true, toast: true});
    closeModal();
  };
  modal(RUN_TITLE(), [head, body, el("p", t("The Shellys restart one after the other, about a minute per device. You can close this dialog, the work goes on."),
    "hint")], [{text: t("Close"), cancel: true, action: close}], "lock");
  follow(head, s => {
    job = runJob(s);
    if (!job && ++missing < MISSING_POLLS) return false;   // the state may not name the run just started yet
    if (!job) { keepJob(null); closeModal(); return true; }   // closed elsewhere
    if (job.finished) { showRunResult(job); return true; }
    draw(job, s);
    return false;
  });
}
/** Result of a finished run per device (as the passwords of several devices): trusted with the full fingerprint, the
 *  error (with the fingerprint of a certificate that was sent), or why it was skipped; then the hints. Every way of
 *  closing forgets the run on the server. */
function showRunResult(job) {
  const results = job.run.results || [];
  const fingerprint = (label, sha) => box("span", "cert-fp", el("span", label), el("span", sha, "mono sha"));
  const text = r => r.result === "ok" ? [t("Answers over HTTPS · certificate trusted"), r.sha256 ? fingerprint("SHA-256", r.sha256) : null]
    : r.result === "skipped" ? t("Skipped: {reason}", {reason: serverText(r.message)})
    : [serverText(r.message), r.sent && r.sha256 ? fingerprint(t("Certificate sent: SHA-256"), r.sha256) : null];
  const sentFailed = results.some(r => r.result === "error" && r.sent), trusted = results.some(r => r.result === "ok");
  const close = async () => { await closeJob(); closeModal(); };
  modal(RUN_RESULT_TITLE(), [...bulkResults(results, text),
    sentFailed ? el("p", t(
      "Check the failed Shelly, then use “Check for updates”: if it answers over HTTPS, the app asks you to trust its certificate – it is the one created here if the fingerprint matches."), "hint") : null,
    ...(trusted ? [
      el("p", t(
        "The fingerprints stay in the device details (“HTTPS certificate”). Your browser shows them in the certificate details of each device page."), "hint"),
      el("p", t("The Shellys keep HTTP on: Home Assistant keeps using HTTP, only this app uses HTTPS with the trusted certificates."), "hint"),
      el("p", t("Tip: “Reconfigure” the Shelly integration with port 443 and “Verify SSL certificate” off – encrypted, no certificate check."),
        "hint")]
      : [])].filter(Boolean),
  [{text: t("Close"), kind: "primary", cancel: true, action: close}], "lock");
}
