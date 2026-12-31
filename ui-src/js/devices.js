// Devices tab: status and action icons, the device table / phone tiles and the row menu.
import {
  $, api, attachTip, box, card, cardHead, closeModal, collator, confirmDialog, devUrl, el, emptyCard, externalLink, filterControl, fmt, hideTip, icon,
  iconButton, input, isoDay, loadLocal, matches, modal, modelGen, openDetails, pad, reloadAfter, saveLocal, searchText, searchTool, section,
  selected, setTip, sortControl, t, tn, toast, toolButton, ui, valueList, webUrl,
} from "./core.js";
import {OFFER_SOURCES, cancelPlan, daysAgo, dbm, openDowngrade, openInstall, signalClass, signalLabel, signalTone} from "./install.js";
import {
  aopLabel, aopSummary, aopTone, editAccessPoint, editAop, editPassword, editSwitch, editValue, featureStrip,
  restartDevice,
} from "./device-settings.js";
import {load, render} from "./main.js";
import {openDeviceBackups, reasonLabel} from "./backups.js";
import {configLost, defaultConfigLine, defaultConfigPill, manageable, openDefaultConfig} from "./default-config.js";
import {afterUpdateNote, gettingStartedCard, openComparison, openReport, unreachableBlock} from "./diagnosis.js";
import {
  certLabel, certPill, certificateLine, certificateSection, httpsAction, httpsOff, httpsOffLine, needsReview, openHttps,
} from "./certificates.js";
import {SECURITY_ITEMS, anyArea, areaFilterNode, areaMatch, saveCsv, securityStrip, syncAreaFilter} from "./overview.js";

// ---------------------------------------------------------------- Devices
// Never checked (status of older versions "unregistered") and Gen1 devices skipped while
// Gen1 updates are disabled are both shown as "Not checked"
const STATUS_LABELS = {"up-to-date": t("Up-To-Date"), available: t("Available"), ready: t("Ready"), queued: t("Queued"),
  installing: t("Installing"), unconfirmed: t("Unconfirmed"), error: t("Error"), unregistered: t("Not checked"), skipped: t("Not checked"),
  updated: t("Updated"), asleep: t("Asleep"), scheduled: t("Scheduled"), downgrading: t("Downgrading")};
// Battery device (detected from the device while it was awake) that did not answer the last check
const asleep = d => d.status === "asleep";
// The server names per device what the list shows and what is possible now:
// status_shown ("scheduled" for an approved installation waiting for its time ("Install
// at"), "queued", "updated", "downgrading", else the status), has_update (an offered
// update, not a running downgrade), installed_recently (a confirmed installation kept in the
// recently updated card, an unconfirmed one in the updates card, until the next full check or a
// check of the device), retry (a failed installation, or a stored version offered while the Shelly
// update server could not be asked, keeps its file: "Install" offers it again) and the
// blocker codes install_blocker, edit_blocker, menu_blocker, downgrade_blocker,
// plan_blocker and probe_blocker (null: possible; see blockerText).
const justUpdated = d => d.status_shown === "updated";
// A running downgrade is no offered update: the device stays in its section, the row
// shows "installed → target" with the tag "Downgrade"
const downgrading = d => d.status_shown === "downgrading";
/** Shown status for labels and pill colours: a downgrade runs like an installation. */
const shownStatus = d => downgrading(d) ? "installing" : d.status_shown;
/** True while the provided update of the device can be installed now (Install, selection). */
export const installable = d => !!d && !d.install_blocker;
// Texts of the blocker codes of the server (the reason of a greyed-out control, also of Check now, Run now,
// Back up now and Try again)
const BLOCKER_TEXTS = {installing: () => t("Installation is running"), checking: () => t("Device is being checked"),
  reloading: () => t("Device info is being reloaded"), restoring: () => t("A backup is being restored"),
  restarting: () => t("The Shelly is restarting"), setting: () => t("Settings are being changed"),
  not_checked: () => t("Device has not been checked successfully yet"),
  scanning: () => t("Check in progress"), schedule_running: s => t("Schedule “{name}” is running", {name: s.schedule_running}),
  download_base: s => (s.download_base && s.download_base.message) || t("Download base URL is not set"), ignored: () => t("Device is ignored"),
  gen1_disabled: () => t("Gen1 updates are disabled in the settings"), not_provided: () => t("Not provided for this device anymore"),
  planned: (s, d) => t("Install at {time}", {time: d.planned ? d.planned.at_text : "–"}),
  removed: () => t("“Install at” is not possible: the device was removed from Home Assistant"),
  store_fallback: () => t("A stored version is offered without the answer of the Shelly update server – check the device again first"),
  first_start: () => t("Not before the first-start question is answered (import a firmware store or backups, or skip it)"),
  store_import: () => t("Import in progress"), backup_running: () => t("A backup run is in progress"),
  certificate: (s, d) => httpsOff(d) ? t("HTTPS is switched off on the Shelly – decide on its own in the device's status")
    : t("The certificate of the Shelly needs your review"),
  other_shelly: () => t("Another Shelly answers at this address")};
/** Text of a blocker code of the server ("" for none). */
export function blockerText(code, d, s = ui.state || {}) {
  if (!code) return "";
  return BLOCKER_TEXTS[code] ? BLOCKER_TEXTS[code](s, d || {}) : code;
}
// Settings can be read and changed (also restart and password) while edit_blocker names
// nothing: the device was reached, its last check found no other Shelly at its address and
// no installation, check, reload, restore or restart runs on it; a greyed-out control names
// the reason in its tooltip
const editable = d => !d.edit_blocker;
/** Tooltip line of a greyed-out settings control: the reason; "" while editable. */
const blockedLine = d => d.edit_blocker ? "\n" + t("Not available – {reason}", {reason: blockerText(d.edit_blocker, d)}) : "";
/** Why "Install" is not possible for a device right now (tooltip of the disabled button); "" while possible. */
export const installBlocker = d => d ? blockerText(d.install_blocker, d) : t("Device is not known anymore");

// ---- Sections and filters
// Sections of the device list in their order; the server names the section of every
// device (field "section"), the read-only card "Other Shellys" follows them. "Recently
// Updated": devices with a confirmed installation (also a beta version) until their next
// check decides; no selection (nothing to install)
const SECTIONS = [["updates", t("Updates Available")], ["updated", t("Recently Updated")], ["beta", t("Beta Updates")], ["attention", t("Attention")],
  ["not_checked", t("Not Checked")], ["up_to_date", t("Up-To-Date")], ["asleep", t("Asleep")], ["ignored", t("Ignored")], ["removed", t("Removed")]];
/** Section of a device as the server names it (a device in the updates or recently updated card stays there while it is checked). */
const sectionOf = d => SECTIONS.some(([key]) => key === d.section) ? d.section : "not_checked";
// Filter entries (popover of the toolbar) in the order of the sections; "Unprotected":
// devices without password protection set on the device (filter only, the user acts per
// device in the filtered list; an unknown state does not count); "Other Shellys": only
// the read-only card of the Shellys of other integrations
const inSection = key => d => sectionOf(d) === key;
// Option "Offer updates only after (days)": a new version younger than that is held back,
// the device stays up to date with the marker hold {version, built, until} (ISO dates)
const held = d => !!(d.hold && d.hold.version);
const holdTip = d => t("{version} was built on {built} ({age}). New versions are offered after {days} days (Settings → Checks): from {until}.",
  {version: d.hold.version, built: d.hold.built, age: daysAgo(d.hold.built), days: ui.state.offer_after_days, until: d.hold.until});
/** Test of a counter of the strip "Security". */
const securityTest = key => SECURITY_ITEMS.find(item => item[0] === key)[4];
const FILTERS = [
  ["all", t("All"), () => true],
  ["updates", t("Updates"), inSection("updates")],
  ["updated", t("Recently updated"), inSection("updated"), t("Devices with a confirmed installation, until their next check")],
  ["beta", t("Beta updates"), inSection("beta"), t("Devices with a beta version on offer (Settings → “Offer beta firmware”)")],
  ["planned", t("Scheduled"), d => !!d.planned, t("Devices with an approved installation waiting for its time")],
  ["attention", t("Attention"), inSection("attention"), t("Devices with an error, an unconfirmed installation, a certificate to review or no usable address")],
  ["not_checked", t("Not checked"), inSection("not_checked"), t("Devices never checked, and Gen1 devices while Gen1 updates are disabled")],
  ["up_to_date", t("Up-To-Date"), inSection("up_to_date")],
  // Same tests as the strip "Security" (a device with an unknown state counts in "Unknown" only)
  ["unprotected", t("Unprotected"), securityTest("unprotected")],
  ["cloud", t("Cloud on"), securityTest("cloud"), t("Devices with the Shelly cloud switched on")],
  // Access point and websocket debug log on, unknown state: also set by the strip "Security"
  ...SECURITY_ITEMS.slice(2).map(([key, label, , , fn, tip]) => [key, label, fn, tip]),
  ["hold", t("On hold"), held, t("Devices with a new version that is not offered yet (Settings → Checks → “Offer updates only after”)")],
  ["asleep", t("Asleep"), inSection("asleep"), t("Battery devices that did not answer the last check")],
  ["ignored", t("Ignored"), inSection("ignored")],
  ["removed", t("Removed"), inSection("removed"), t("Devices removed from Home Assistant / the Shelly integration")],
  ["others", t("Other Shellys"), () => false, t("Shellys of other integrations (Bluetooth, Zigbee, MQTT, Matter) – display only")],
];
const filterFn = key => (FILTERS.find(f => f[0] === key) || FILTERS[0])[2];
const devFilter = filterControl(FILTERS.map(([key, label, , tip]) => [key, label, tip ? () => tip : null]),
  key => { ui.devFilter = key; render(true); });
$("dev-filter").replaceWith(devFilter.node);
devFilter.node.after(areaFilterNode);   // area filter tool, shown while a device has an area

// Running check of a device (server-side state, in memory only)
const ACTIVITY_LABELS = {waiting: t("Waiting"), checking: t("Checking …"), downloading: t("Downloading …"), reloading: t("Reloading …"),
  server: t("Shelly server …"), restarting: t("Restarting …")};
// Waiting for the Shelly update server: blue at first, yellow after SERVER_SLOW_MS (the
// server answers slowly or not at all). The time counts from the first state that showed
// the wait; the colour changes by a CSS animation at that moment, also between refreshes.
const SERVER_SLOW_MS = 5000;
const serverSince = new Map();   // device ID -> time the page first saw the wait
// Running installation (install_step of the server): the pill names the step – blue with a
// spinner, yellow while the step takes longer than usual ("late"); the tooltip and the
// device details explain it (step n of N, how long, when the app gives up, Wi-Fi signal).
// Two-step update (second_pass): the Shelly installs the update a second time by itself –
// the pill says "Installing again …" without a percentage (the progress of the first pass
// is over) and the details add a line on the two-step update.
const STEP_LABELS = {backup: t("Backup …"), restart: t("Restarting …"), precheck: t("Waiting for device …"),
  reboot: t("Restarting …"), verify: t("Verifying …")};
const STEP_TEXTS = {backup: () => t("backing up the settings"), restart: () => t("restarting the Shelly before the installation"),
  precheck: () => t("checking the Shelly before the update command"),
  install: d => d.install_step.second_pass ? t("the Shelly installs the update a second time (two-step update)") : t("the Shelly downloads and writes the firmware"),
  reboot: () => t("the Shelly restarts with the new firmware"),
  verify: d => t("waiting for the Shelly to report {version}", {version: installTarget(d) || "–"})};
// Target of the running installation: a downgrade names it, an update installs the offer
const installTarget = d => d.target || d.offer_version;
/** Pill text of the running step; downloading: "Installing n %" (a downgrade "Downgrading n %");
 *  the second pass of a two-step update: "Installing again …". */
function stepLabel(d) {
  const s = d.install_step;
  if (s.step !== "install") return STEP_LABELS[s.step] || s.step;
  if (s.second_pass) return t("Installing again …");
  return (downgrading(d) ? t("Downgrading") : t("Installing")) + (typeof d.ota_progress === "number" ? ` ${d.ota_progress} %` : "");
}
/** Running seconds of the step: the server's value plus the time since the state arrived
 *  (an unchanged state is not sent again while only the seconds grow). */
const stepSeconds = s => s.seconds + Math.max(0, Math.floor((Date.now() - ui.stateAt) / 1000));
/** Lines of the tooltip and the device details for the running step. */
function stepLines(d) {
  const s = d.install_step, vars = {seconds: stepSeconds(s), usual: s.usual};
  const lines = [t("Step {n} of {of}: {what}", {n: s.n, of: s.of, what: (STEP_TEXTS[s.step] || (() => s.step))(d)})];
  if (!s.late) lines.push(t("Running for {seconds} s (usually under {usual} s)", vars));
  else if (s.step === "install") lines.push(t("No progress for {seconds} s – longer than expected (usually under {usual} s)", vars));
  else if (["precheck", "verify"].includes(s.step)) lines.push(t("No answer for {seconds} s – longer than expected (usually under {usual} s)", vars));
  else lines.push(t("Takes {seconds} s – longer than expected (usually under {usual} s)", vars));
  if (s.late && s.attempt > 1 && s.give_up) lines.push(t("Attempt {n} of {max} · the app gives up after {limit} s", {n: s.attempt, max: s.attempts, limit: s.give_up}));
  else if (s.late && s.give_up) lines.push(t("The app gives up after {limit} s", {limit: s.give_up}));
  if (s.second_pass) lines.push(t("Two-step update: the Shelly restarted on {version} and installs the update again. Do not switch it off.", {version: d.version || "–"}));
  if (typeof s.rssi === "number") lines.push(t("Wi-Fi signal at the start: {signal}", {signal: signalLabel(s.rssi)}));
  lines.push(t("Installed: {version}", {version: d.version || "–"}), t("Target: {version}", {version: installTarget(d) || "–"}));
  return lines;
}
/** Pill of the running step (the status cell and the device details). */
function stepPill(d, tag) {
  const p = el(tag, null, "pill p-step" + (d.install_step.late ? " p-late" : ""));
  p.append(el("span", null, "spinner"), stepLabel(d));
  return p;
}
// The last successful check differs from the last attempt only after a failed attempt
const lastSuccess = d => d.last_success && d.last_success !== d.last_check ? fmt(d.last_success) : null;

// Tooltip of the "Asleep" pill: the wake-up hint and the last successful contact only
const ASLEEP_HINT = t("Battery device asleep – wake it up (e.g. press its button) and check it again.");
/** Text of the status tooltip (details, versions, last attempt and last success). */
function statusText(d) {
  if (asleep(d)) return `${ASLEEP_HINT}\n` + t("Last contact: {time}", {time: fmt(d.last_success)});
  if (d.install_step) return stepLines(d).join("\n");
  return [d.message, t("Installed: {version}", {version: d.version || "–"}), d.offer_version ? t("Available: {version}", {version: d.offer_version}) : null,
    d.planned ? t("Install at {time}", {time: d.planned.at_text}) : null,
    t("Last check: {time}", {time: fmt(d.last_check)}), lastSuccess(d) && t("Last successful check: {time}", {time: lastSuccess(d)})].filter(Boolean).join("\n");
}
/** Section "Backups" of the device details: the newest backup, how many are stored
 *  ("n of N", the kept ones do not count) and the button to the device's backups. */
function backupsSection(d) {
  const b = d.backups, show = el("button", t("Show backups"), "small"); show.onclick = () => openDeviceBackups(d.id);
  return section(t("Backups"), valueList([[t("Last backup"), b ? `${fmt(b.last)} · ${reasonLabel(b.reason)}` : t("never")],
    [t("Stored"), b ? t("{n} of {keep}", {n: b.count - b.kept, keep: ui.state.backup_keep}) + (b.kept ? " " + t("+ {n} kept", {n: b.kept}) : "") : null]]),
  box("div", "bk-more", show));
}
// ---- Device health
// Section "Device health" of the device details: values read now from the device (POST
// api/devices/<id>/health, not stored, not logged), one tile per reported value in the order
// Wi-Fi signal, uptime, temperature, battery; read when the dialog opens and on "Read again" only
/** Running time as "12 days 4 h", "3 h 12 min" or "4 min". */
function uptimeText(sec) {
  const days = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60);
  if (days) return tn(days, "1 day {h} h", "{n} days {h} h", {h});
  return h ? t("{h} h {m} min", {h, m}) : t("{m} min", {m});
}
/** Value of a tile: in the warning or error colour with a triangle before it when alarm is set. */
function healthValue(text, alarm) {
  const strong = el("strong", null, alarm ? "health-alarm" : "");
  if (alarm) strong.append(icon("warn"));
  strong.append(el("span", text));
  return strong;
}
/** One tile: icon circle, label, value and sub-line; tone "ok", "warn", "err" or "" (neutral). */
const healthTile = (iconName, label, value, sub, tone = "", alarm = false) => box("div", "health-tile" + (tone ? " h-" + tone : ""),
  box("span", "health-ic", icon(iconName)), box("div", "health-txt", el("span", label, "health-label"), healthValue(value, alarm),
    sub ? el("span", sub, "health-sub") : null));
/** Tiles of the reported values (missing ones are left out); readAt: time of the read in ms. */
function healthTiles(v, readAt) {
  const tiles = [];
  if (typeof v.rssi === "number") {
    tiles.push(healthTile("wifi", t("Wi-Fi signal"), dbm(v.rssi), signalClass(v.rssi), signalTone(v.rssi), signalTone(v.rssi) === "warn"));
  }
  if (typeof v.uptime === "number") {
    tiles.push(healthTile("clock", t("Uptime"), uptimeText(v.uptime), t("since {time}", {time: fmt(readAt / 1000 - v.uptime)})));
  }
  if (typeof v.temperature === "number") {
    tiles.push(healthTile("thermometer", t("Temperature"), `${v.temperature.toFixed(1)} °C`, null, v.overtemp ? "err" : "", !!v.overtemp));
  }
  if (typeof v.battery === "number") tiles.push(healthTile("battery", t("Battery"), `${v.battery} %`, null));
  return box("div", "health-tiles", ...tiles);
}
/** Note line of the section; warn: yellow with a triangle before it. */
function healthNote(text, warn = false) {
  const line = box("p", "hint health-note" + (warn ? " warnc" : ""));
  if (warn) line.append(icon("warn"));
  line.append(el("span", text));
  return line;
}
/** Section "Device health" of the device details. No request for a battery device asleep
 *  (a note instead) or while edit_blocker names a reason ("Not available – reason": an
 *  installation, check, reload, restore or restart runs, or the device cannot be read; also
 *  for a device not reachable at its last check, found by a check while the dialog is open);
 *  a failed read shows "Not readable – reason". "Read again" uses the current state of the device. */
function healthSection(d) {
  const read = el("span", "", "health-read"), again = iconButton("refresh", t("Read again"), null, "health-again");
  const body = box("div", "health-body"), head = box("div", "health-head", el("h3", t("Device health")), read, again);
  const load = () => {
    const dev = ui.state.devices.find(x => x.id === d.id) || d;
    read.textContent = "";
    if (asleep(dev)) return body.replaceChildren(healthNote(t("The device is asleep. Its values can be read only while it is awake.")));
    // Not reachable since the dialog opened (a check meanwhile): no request, the server would refuse it
    const reason = dev.edit_blocker ? blockerText(dev.edit_blocker, dev)
      : dev.unreachable ? t("The device was not reachable at the last check – check it first") : "";
    if (reason) return body.replaceChildren(healthNote(t("Not available – {reason}", {reason})));
    again.disabled = true;
    body.replaceChildren(box("p", "hint health-note health-wait", el("span", null, "spinner"), el("span", t("Reading …"))));
    // POST with the CSRF token: reading contacts the Shelly
    api(`${devUrl(dev)}/health`, {}).then(r => {
      const at = new Date();
      read.textContent = t("Read {time}", {time: `${pad(at.getHours())}:${pad(at.getMinutes())}:${pad(at.getSeconds())}`});
      body.replaceChildren(healthTiles(r.health || {}, at.getTime()));
    }, e => body.replaceChildren(healthNote(t("Not readable – {reason}", {reason: e.message}), true)))
      .finally(() => { again.disabled = false; });
  };
  again.onclick = load;
  load();
  return box("section", "dsec health", head, body);
}
/** "Device details" popup: message left, status right on one line (a device that did not
 *  answer: "Not reachable", the causes and "Try again" below), then the sections Device health
 *  (not for a device not reachable at the last check), Firmware,
 *  Device (model, generation, firmware ID, NTP), HTTPS certificate, History and Backups; "Details for a bug
 *  ticket" bottom left. */
function showStatus(d) {
  const key = shownStatus(d), bad = ["error", "unconfirmed"].includes(d.status), unreachable = !!d.unreachable && !asleep(d);
  // A running installation: its step and the lines of the pill's tooltip (phones have no tooltip)
  // A certificate to review: the pill of the status cell (opens its dialog)
  const head = d.install_step ? box("div", "dstatus", el("p", stepLines(d).join("\n"), "dmsg lines"), stepPill(d, "span")) :
    box("div", "dstatus", el("p", unreachable ? t("Not reachable") : d.message || "", "dmsg" + (bad ? " bad" : "")),
      needsReview(d) ? certPill(d) : el("span", STATUS_LABELS[key] || d.status, "pill p-" + (key || "").replace(/[^a-z]/g, "")));
  const provided = d.has_update || d.retry;
  modal(d.name, [head, unreachable ? unreachableBlock(d) : healthSection(d),
    section(t("Firmware"), valueList([[t("Installed"), d.version],
      [t("Available"), held(d) ? t("{version} · on hold until {until}", {version: d.hold.version, until: d.hold.until}) :
        d.offer_version && d.beta ? t("{version} (beta)", {version: d.offer_version}) : d.offer_version],
      [t("Scheduled"), d.planned ? t("Install at {time} · approved {on} by {user}", {time: d.planned.at_text, on: d.planned.on_text, user: d.planned.by}) : null],
      [t("Build date"), held(d) ? d.hold.built : d.offer_version ? d.offer_date : null],
      [t("Previous version"), d.way_back ? (d.way_back.stored ? t("{version} is stored", {version: d.way_back.version}) : t("{version} is not stored", {version: d.way_back.version})) : null],
      [t("Source"), provided ? OFFER_SOURCES[d.offer_source] : null]])),
    section(t("Device"), valueList([[t("Model"), modelGen(d)], [t("Firmware ID"), d.type], ["NTP", d.ntp],
      [t("Default configuration"), defaultConfigLine(d)]])),
    certificateSection(d),
    section(t("History"), valueList([[t("Last check"), fmt(d.last_check)], [t("Last success"), fmt(d.last_success)],
      [t("Last update"), fmt(d.last_update)]])),
    backupsSection(d)].filter(Boolean),
    // Ready (and installable): red button right of Close opens the existing install dialog
    [{text: t("Details for a bug ticket"), action: () => openReport(d)}, {text: t("Close")},
      ...(installable(d) ? [{text: t("Install update"), kind: "danger", action: () => openInstall([d])}] : [])]);
  $("dlg-btns").firstChild.classList.add("dlg-left");
}
const AOP_NOTE = t("Power-on action: not available – this device has no switchable output.");
/** Popup of a greyed-out action icon: status strip with the reason as pill, explanation below. */
function notePopup(iconName, label, pill, text, tone = "off") {
  modal(label, [featureStrip(iconName, label, tone, pill), el("p", text, "hint")]);
}
const AOP_UNKNOWN = t("Power-on action: unknown – the outputs of this device have not been read yet.");
/** Power-on action (AOP) in the action column: flash icon with state – green
 *  if every output restores its last state or follows its input, yellow if an output
 *  has another value, "?"
 *  if the settings could not be read or the device was never read (outputs unknown);
 *  opens the same dialog as the row menu. Mobile (labeled): the current value is shown
 *  on the button next to the icon. Devices without switchable outputs get a disabled
 *  icon with an explanation. */
function aopButton(d, labeled) {
  const outputs = d.outputs || [];
  if (d.outputs == null) {   // never read: unknown like the other icons, not "not available"
    const b = el("button", null, "act s-unknown"); b.append(icon("aop"));
    if (labeled) b.append(el("span", t("Power-on action")));
    b.setAttribute("aria-label", AOP_UNKNOWN); attachTip(b, () => AOP_UNKNOWN);
    b.setAttribute("aria-disabled", "true"); b.onclick = () => notePopup("aop", t("Power-on action"), t("Unknown"), AOP_UNKNOWN);
    return b;
  }
  const state = !outputs.length ? "restart" : d.settings_error ? "s-unknown" : aopTone(outputs) === "good" ? "c-good" : "c-warn";
  const b = el("button", null, `act ${state}`);
  b.append(icon("aop"));
  if (!outputs.length) {
    if (labeled) b.append(el("span", t("Power-on action")));
    b.setAttribute("aria-label", AOP_NOTE); attachTip(b, () => AOP_NOTE);
    b.setAttribute("aria-disabled", "true"); b.onclick = () => notePopup("aop", t("Power-on action"), t("Not available"), AOP_NOTE);
    return b;
  }
  if (labeled) b.append(el("span", t("Power-on: {summary}", {summary: aopSummary(outputs)})));
  const text = t("Power-on action – {detail}", {detail: d.settings_error ? t("unknown – {error}", {error: d.settings_error.message}) :
    outputs.map(o => `${o.name || o.key}: ${aopLabel(o.aop)}`).join(", ")}) + readLine(d) + blockedLine(d);
  b.setAttribute("aria-label", `${text} (${d.name})`); attachTip(b, () => text);
  b.disabled = !editable(d); b.onclick = () => editAop(d);
  return b;
}

// Action column: one icon per feature. Values from the server: true/false,
// "unsupported" (device/firmware lacks it) or null/missing (not known yet or
// the last read failed) – unknown is shown distinctly ("?"), never as "off".
// Bluetooth may also be "auto": firmware 2.0+ has no switch, the Shelly turns it on by
// itself. "auto" has no colour of its own: the icon shows "on" while Home Assistant runs its
// Bluetooth proxy script on the Shelly or the Shelly reported Bluetooth in use at the last
// read (ble_active), else "off"; the tooltip names the automatic and the popup only explains it.
const UNSUPPORTED = "unsupported", AUTO = "auto";
const BLE_AUTO_NOTE = t("Firmware 2.0 and later has no Bluetooth switch: the Shelly turns Bluetooth on by itself when it is needed (Shelly BLU devices, BTHome, scripts) and for a few minutes after a restart for setup in the Shelly app.");
const BLE_PROXY_NOTE = t("Home Assistant uses this Shelly as a Bluetooth proxy (its script “aioshelly_ble_integration” is running).");
const GEN1_AP_NOTE = t("Not available on Gen1: enabling the access point turns off the Wi-Fi client mode, the device would leave your network.");
const GEN1_DEBUG_NOTE = t("Gen1 devices have no websocket debug log.");
const ACTION_ITEMS = [
  {key: "eco", icon: "eco", label: t("Eco mode"), on: t("on"), off: t("off"), edit: d => editSwitch(d, "eco")},
  {key: "auth_enabled", icon: "lock", label: t("Password protection"), on: t("protected"), off: t("not protected"), edit: d => editPassword(d)},
  {key: "ap", icon: "ap", label: t("Access point"), on: t("on"), off: t("off"), alert: true, edit: d => editAccessPoint(d)},
  {key: "ble", icon: "ble", label: t("Bluetooth"), on: t("on"), off: t("off"), edit: d => editSwitch(d, "ble")},
  // Shelly cloud: yellow while on (the device is reachable from outside the network)
  {key: "cloud", icon: "cloud", label: t("Cloud"), on: t("on"), off: t("off"), warn: true, edit: d => editSwitch(d, "cloud")},
  {key: "actions", icon: "actions", label: t("Actions"), on: t("at least one active"), off: t("none active"), alert: true, link: true},
  {key: "schedules", icon: "schedules", label: t("Device schedules"), on: t("at least one active"), off: t("none active"), alert: true, link: true},
  // Debug output costs resources and may expose details: yellow while on
  {key: "debug_ws", icon: "bug", label: t("Websocket debug log"), on: t("on"), off: t("off"), warn: true, edit: d => editSwitch(d, "debug_ws")},
];
/** Second tooltip line of an action icon: when the settings were read from the device (a
 *  sleeping battery device shows its last known value); "" before the first read. */
const readLine = d => !d.settings_at ? "" : "\n" + (asleep(d) ? t("Last known value · read: {time}", {time: fmt(d.settings_at)}) :
  t("Read: {time}", {time: fmt(d.settings_at)}));
/** Bluetooth switched by the Shelly itself (AUTO) is in use: Home Assistant's proxy script runs or
 *  the Shelly reported Bluetooth activity at the last read. */
const bleInUse = d => d.ble_proxy === true || d.ble_active === true;
/** State of one feature: "on" | "off" | "unknown" | "unsupported" | "auto" (Bluetooth only). */
function featureState(d, key) {
  const v = d[key];
  if (v === UNSUPPORTED || (key === "debug_ws" && d.gen === 1)) return "unsupported";
  if (key === "ble" && v === AUTO && !d.settings_error) return "auto";
  if (typeof v !== "boolean" || (d.settings_error && key !== "auth_enabled")) return "unknown";
  return v ? "on" : "off";
}
/** One action icon (button or link) with accessible name and tooltip;
 *  labeled = mobile, the text is shown next to the icon. */
function actionButton(d, item, labeled) {
  const state = featureState(d, item.key), gen1Ap = item.key === "ap" && d.gen === 1;
  const autoText = bleInUse(d) ? t("on (automatic)") : t("off (automatic)");
  let text = `${item.label}: ${state === "on" ? item.on : state === "off" ? item.off
    : state === "unsupported" ? t("not supported by this device") : state === "auto" ? autoText : t("unknown")}`;
  if (state === "unknown" && d.settings_error) text += ` – ${d.settings_error.message}`;
  if (gen1Ap) text += ` – ${GEN1_AP_NOTE}`;
  if (item.key === "debug_ws" && d.gen === 1) text += ` – ${GEN1_DEBUG_NOTE}`;
  // Protected without a password stored in this app = warning (the app cannot
  // read or update the device); green only if protection is on and the password is stored
  const unstored = item.key === "auth_enabled" && state === "on" && !d.password_set;
  if (unstored) text += " – " + t("password not stored in this app");
  if (item.key === "cloud" && state === "on") text += " – " + (d.cloud_connected ? t("connected to the Shelly cloud") : t("not connected at the moment"));
  if (item.key === "ble" && (state === "on" || state === "auto") && d.ble_proxy) text += " – " + t("used by Home Assistant as Bluetooth proxy");
  if (state !== "unsupported") text += readLine(d);
  if (!item.link && state !== "unsupported" && state !== "auto" && !gen1Ap) text += blockedLine(d);
  const url = item.link ? webUrl(d) : null;
  const node = item.link && url && state !== "unsupported" ? el("a") : el("button");
  const shown = state === "auto" ? (bleInUse(d) ? "on" : "off") : state;
  node.className = `act s-${shown}${item.alert ? " alert" : ""}${unstored || (item.warn && state === "on") ? " c-warn" : ""}`;
  node.setAttribute("aria-label", text); attachTip(node, () => text);
  node.append(icon(item.icon)); if (labeled) node.append(el("span", item.label));
  if (node.tagName === "A") {   // opens the device web UI (root, no route probing)
    node.href = url; node.target = "_blank"; node.rel = "noopener noreferrer";
  } else if (state === "auto") {   // Bluetooth of firmware 2.0+: explanation only, no switch
    node.onclick = () => notePopup(item.icon, item.label, t("Automatic"), BLE_AUTO_NOTE + (d.ble_proxy ? " " + BLE_PROXY_NOTE : ""), "auto");
  } else if (state === "unsupported" || gen1Ap || (item.link && !url)) {
    // aria-disabled keeps hover/focus/tap for the explanation
    node.setAttribute("aria-disabled", "true");
    const pill = state === "unsupported" ? t("Not supported") : t("Not available");
    node.onclick = () => notePopup(item.icon, item.label, pill, text);
  } else {
    node.disabled = !editable(d); node.onclick = () => item.edit(d);
  }
  return node;
}
/** Restart icon: dark, no state colour; greyed out while the device cannot be changed. */
function restartButton(d, labeled) {
  const r = el("button", null, "act restart"); r.append(icon("restart")); if (labeled) r.append(el("span", t("Restart")));
  r.setAttribute("aria-label", t("Restart {name}", {name: d.name})); attachTip(r, () => t("Restart") + blockedLine(d));
  r.disabled = !editable(d); r.onclick = () => restartDevice(d);
  return r;
}
/** Icon of a row menu entry in the action column (see MENU_ACTIONS): dark without state
 *  colour, yellow while its state is set; same availability as the entry in the row menu.
 *  An entry the row menu leaves out for this device is shown greyed out (the icons keep
 *  their places in the rows). labeled = mobile details: its name next to the icon. */
function menuIcon(d, item, c, labeled) {
  const e = item.entry(d, c), label = e ? e.label : item.label;
  const text = !e ? t("{label}: not available for this device", {label}) : e.enabled ? label : `${label}\n${e.why || e.note || ""}`.trim();
  const node = e && e.href ? el("a") : el("button");
  node.className = `act ${e && e.set ? "c-warn" : "c-plain"}`; node.append(icon((e && e.icon) || item.icon));
  if (labeled) node.append(el("span", label));
  node.setAttribute("aria-label", `${text} (${d.name})`); attachTip(node, () => text, !e);
  if (!e) node.setAttribute("aria-disabled", "true");   // keeps hover/focus/tap for the explanation
  else if (e.href) { node.href = e.href; node.target = "_blank"; node.rel = "noopener noreferrer"; }
  else {
    node.disabled = !e.enabled; node.onclick = e.run;
    if (node.disabled) node.dataset.tip = text;   // the reason on a tap: a disabled button gets no click (core.js)
  }
  return node;
}
/** Icon strip of the action column: the icons chosen in "Action icons" in their order
 *  (shownActions). labeled = mobile details: the same icons in the same order as labeled
 *  buttons (row menu entries with their name too). */
function actionStrip(d, labeled) {
  const c = menuContext(d);
  return box("div", labeled ? "act-strip labeled" : "act-strip",
    ...shownActions().map(a => a.entry ? menuIcon(d, a, c, labeled) : a.node(d, labeled)));
}
/** Why the default configuration of a device cannot be changed now ("" while possible). */
const defaultBlocked = d => configLost(d) ? t("Not available – {reason}", {reason: t("not supported by this device")})
  : d.default_config_blocker ? t("Not available – {reason}", {reason: blockerText(d.default_config_blocker, d)}) : "";
/** Ignored devices: additional yellow marker next to the status, no function. */
const ignoredPill = d => d.ignored ? el("span", t("Ignored"), "pill p-ignored") : null;
// Tooltip of the "Removed" marker: still reachable at the last address or not (unknown
// until the device was tried there); the reachable one names what the server refuses for a
// removed device (backup, ignore, Install at)
const REMOVED_TIPS = {
  true: t("Removed from Home Assistant / the Shelly integration, but still reachable at its last address.") + " " +
    t("It is not backed up any more, cannot be ignored and “Install at” is not possible. “Check now” only tests whether it still answers."),
  false: t("Removed from Home Assistant / the Shelly integration and no longer reachable. “Check now” only tests whether it answers again."),
  null: t("Removed from Home Assistant / the Shelly integration. “Check now” only tests whether it still answers.")};
/** Removed devices: yellow marker next to the status (like "Ignored"), tooltip also on touch. */
function removedPill(d) {
  if (!d.removed) return null;
  const p = el("span", t("Removed"), "pill p-removed"); p.tabIndex = 0;
  attachTip(p, () => REMOVED_TIPS[d.removed_reachable === true ? "true" : d.removed_reachable === false ? "false" : "null"], true);
  return p;
}
// Battery marker: where the battery device was recognised
const BATTERY_SOURCES = {device: t("Detected from the device"), home_assistant: t("Detected from Home Assistant")};
// Device without usable address in the device registry: message in the IP column, the
// reason below the Shelly name (wide screens), the server's text as tooltip
const NO_ADDRESS = t("No usable address");
const ADDRESS_REASONS = {missing: t("No address in Home Assistant"), unresolved: t("Host name does not resolve"),
  not_private: t("Address not allowed (public IP)"), home_assistant: t("Address not allowed (Home Assistant itself)")};
const addressReason = d => ADDRESS_REASONS[d.address_issue.reason] || d.address_issue.message || NO_ADDRESS;
/** Status as text (sorting, CSV): the label of the pill; a certificate to review names it. */
function statusLabel(d) {
  if (needsReview(d)) return certLabel(d);
  return STATUS_LABELS[shownStatus(d)] || d.status;
}
/** Status cell: while a check runs the activity replaces the (then outdated) status. */
function statusCell(d) {
  if (d.activity !== "server") serverSince.delete(d.id);
  if (d.activity) {
    const chip = el("span", null, "pill p-activity"); chip.setAttribute("role", "status");
    if (d.activity !== "waiting") chip.append(el("span", null, "spinner"));
    chip.append(ACTIVITY_LABELS[d.activity] || d.activity);
    if (d.activity === "server") {
      if (!serverSince.has(d.id)) serverSince.set(d.id, Date.now());
      chip.classList.add("p-server");
      chip.style.animationDelay = `${Math.max(0, SERVER_SLOW_MS - (Date.now() - serverSince.get(d.id)))}ms`;
    }
    return chip;
  }
  if (d.install_step) {
    const p = stepPill(d, "button");
    p.onclick = () => showStatus(d); attachTip(p, () => statusText(d));
    return p;
  }
  // HTTPS device whose certificate needs a review: the pill opens the dialog (no Install)
  if (needsReview(d)) {
    const p = certPill(d); attachTip(p, () => statusText(d) + "\n" + t("Click to review"));
    return p;
  }
  const key = shownStatus(d);
  // Gen2+ installations report the device's own download progress, then its restart
  const restarting = key === "installing" && d.ota_phase === "restarting";
  const name = STATUS_LABELS[d.status_shown] || key || "–";
  const label = restarting ? t("Restarting") : name + (key === "installing" && typeof d.ota_progress === "number" ? ` ${d.ota_progress} %` : "");
  const p = el("button", label, "pill p-" + (key || "").replace(/[^a-z]/g, ""));
  p.onclick = () => showStatus(d); attachTip(p, () => statusText(d));
  return p;
}
/** "Install" next to the status of a device with a provided update ("Ready").
 *  Opens the usual installation dialog; disabled with the reason while it is not
 *  possible (same conditions as "Install update"). Not shown while a check runs for
 *  the device or its installation is queued. */
function installButton(d) {
  if (!(d.status === "ready" || d.retry) || d.activity || d.installing || d.planned || needsReview(d)) return null;
  const blocker = installBlocker(d), go = el("button", t("Install"), "danger small install");
  go.disabled = !!blocker;
  setTip(go, blocker || (d.store_fallback ? t("Install the stored version (not verified by the Shelly update server)") : t("Install the provided update")));
  go.setAttribute("aria-label", t("Install update on {name}", {name: d.name}));
  go.onclick = () => { if (installable(d)) openInstall([d]); };
  return go;
}
/** Mobile only: expandable details with the controls hidden from the compact card.
 *  The content is built only while open (keeps the DOM small on wide screens and
 *  for closed cards); the open state survives re-rendering. */
function detailsCell(d) {
  const key = "dev:" + d.id, det = el("details");
  const fill = () => {
    const controls = box("div", "detail-actions", actionStrip(d, true));
    const list = valueList([...(anyArea(ui.state.devices) ? [[t("Area"), d.area || "–"]] : []), [t("Model"), modelGen(d)], [t("Firmware ID"), d.type],
      ...(ui.state.host_names ? [[t("Host name"), d.host_name]] : []), ["NTP", d.ntp],
      [t("Last check"), fmt(d.last_check)], [t("Last success"), fmt(d.last_success)],
      [t("Last update"), fmt(d.last_update)]], "tile-kv");
    det.replaceChildren(det.firstChild, box("div", "detail-body", controls, list));
  };
  det.append(el("summary", t("Details")));
  det.open = openDetails.has(key);
  if (det.open) fill();
  det.ontoggle = () => {
    if (det.open) { openDetails.add(key); if (det.childNodes.length < 2) fill(); } else openDetails.delete(key);
  };
  return det;
}

// Gen1 version strings ("20230913-112003/v1.14.0-gcb84623") are shortened to the
// version number ("1.14.0") in the Firmware column only. Gen2+ loses a build suffix
// that starts with a letter ("1.8.99-rgbcctbulbg3prod4" → "1.8.99"); a pre-release
// marker stays ("1.5.0-beta2", "1.5.0-rc1-x" → "1.5.0-rc1"); any other text stays unchanged.
const GEN1_VERSION_RE = /\/v?(\d+\.\d+\.\d+)/;
const GEN2_VERSION_RE = /^(\d+\.\d+\.\d+(?:-(?:alpha|beta|rc)\d+)?)-(?!alpha|beta|rc)[a-z]/i;
const shortVersion = (d, v) => {
  const m = d.gen === 1 ? GEN1_VERSION_RE.exec(v || "") : d.gen >= 2 && GEN2_VERSION_RE.exec(v || "");
  return m ? m[1] : v;
};

// Each column: label, cell renderer (returns nodes), sort value, fixed = always shown
const COLUMNS = {
  select: {label: "", fixed: true, cell: d => {
    if (sectionOf(d) === "updated") return [];   // card without selection, like the other cards without "Review & install"
    if (d.installed_recently) {   // no selection, but the row keeps the indentation of a checkbox
      const gap = input("checkbox", {disabled: true, className: "ghost", tabIndex: -1}); gap.setAttribute("aria-hidden", "true");
      return [gap];
    }
    if (!installable(d)) return [];
    const cb = input("checkbox", {checked: selected.has(d.id)}); cb.setAttribute("aria-label", t("Select {name}", {name: d.name}));
    cb.onchange = () => { cb.checked ? selected.add(d.id) : selected.delete(d.id); render(true); };
    return [cb];
  }},
  device: {label: t("Device"), sort: d => d.name, cell: d => {
    // Shelly name + pencil: opens the existing Shelly-name dialog (no HA rename)
    const penLabel = t("Edit Shelly name of {name}", {name: d.name}), pen = iconButton("pencil", penLabel, () => editValue(d, "name"), "pen");
    pen.disabled = !editable(d); setTip(pen, penLabel + blockedLine(d));
    // Tooltips name both names (mouse hover, touch tap)
    const ha = el("div", d.name, "name"), shellyName = el("span", d.shelly_name || "–");
    attachTip(ha, () => t("Home Assistant device name: {name}", {name: d.name}), true);
    attachTip(shellyName, () => t("Shelly device name: {name}", {name: d.shelly_name || "–"}), true);
    // Battery icon right after the name (table and phone tiles)
    let battery = null;
    if (d.battery === true) {
      battery = box("span", "battery", icon("battery")); battery.setAttribute("role", "img");
      battery.setAttribute("aria-label", t("Battery device"));
      attachTip(battery, () => t("Battery device: reachable only while it is awake") + "\n" + (BATTERY_SOURCES[d.battery_source] || BATTERY_SOURCES.device), true);
    }
    // "Gen n" label beside the name: phone tiles only (the table has its own Gen column)
    const head = box("div", "name-line", ha, battery, d.gen ? el("span", `Gen ${d.gen}`, "tag") : null);
    // No usable address: the reason below the Shelly name (wide screens only)
    const reason = d.address_issue ? box("div", "sub addr-reason", icon("warn"), el("span", addressReason(d))) : null;
    return [head, box("div", "sub shelly-name", shellyName, pen), reason].filter(Boolean);
  }},
  // Area of Home Assistant: offered while a device has one (phones: first row of the details)
  area: {label: t("Area"), sort: d => d.area, cell: d => [el("span", d.area || "–", d.area ? "" : "sub")]},
  ip: {label: "IP", sort: d => (d.ip || "").split(".").map(n => n.padStart(3, "0")).join("."), cell: d => {
    if (d.address_issue) {   // instead of the (outdated) IP: the message, details as tooltip
      const issue = box("span", "addr-issue", icon("warn"), el("span", NO_ADDRESS)); issue.tabIndex = 0;
      attachTip(issue, () => `${NO_ADDRESS}: ${d.address_issue.message || addressReason(d)}`, true);
      return [issue];
    }
    if (!d.ip) return ["–"];
    // Dimmed while the battery device sleeps (its web UI does not answer then)
    const cls = "num" + (asleep(d) ? " dim" : "");
    const url = webUrl(d); if (!url) return [el("span", d.ip, cls)];
    const a = externalLink(d.ip, url, cls); setTip(a, t("Open the Shelly web UI"));
    return [a];
  }},
  gen: {label: "Gen", sort: d => d.gen, cell: d => [d.gen ?? "–"]},
  firmware: {label: t("Firmware"), sort: d => d.type, cell: d => {
    const offer = d.offer_version && d.has_update, down = downgrading(d) && d.target;
    const line = box("div", "nowrap", el("span", shortVersion(d, d.version) || "–"));
    if (offer) line.append(el("span", "→", "arrow"), el("span", shortVersion(d, d.offer_version), "newver"));
    else if (down) line.append(el("span", "→", "arrow"), el("span", d.target, "newver"));
    // Gen1 and shortened Gen2+ versions: the full version strings stay available as tooltip (and in the status details)
    const cut = d.version !== shortVersion(d, d.version) || (offer && d.offer_version !== shortVersion(d, d.offer_version));
    if (d.gen === 1 ? d.version || offer : cut) {
      const full = [t("Installed: {version}", {version: d.version || "–"}), offer ? t("Available: {version}", {version: d.offer_version}) : null].filter(Boolean).join(" · ");
      line.tabIndex = 0; attachTip(line, () => full, true);
    }
    // Held back (offer delay): clock with the held version and the date it is offered from
    if (held(d)) {
      const note = box("div", "hold-note", icon("clock"), el("span", t("{version} from {date}", {version: shortVersion(d, d.hold.version), date: d.hold.until}))); note.tabIndex = 0;
      attachTip(note, () => holdTip(d), true);
      return [line, el("div", d.type || "–", "sub"), note];
    }
    // Beta version on offer: violet "Beta" tag beside the firmware ID; running downgrade: tag "Downgrade"
    const sub = box("div", "sub fw-id", el("span", d.type || "–"), d.beta && offer ? el("span", t("Beta"), "tag beta") : null,
      down ? el("span", t("Downgrade"), "tag") : null);
    // Scheduled installation: clock line with its time under the version
    if (d.planned) return [line, sub, box("div", "hold-note plan-note", icon("clock"), el("span", t("Install at {time}", {time: d.planned.at_text})))];
    // Updated: what the comparison with the backup before the update found
    return [line, sub, justUpdated(d) ? afterUpdateNote(d) : null].filter(Boolean);
  }},
    status: {label: t("Status"), sort: statusLabel, cell: d => [box("div", "status-cell", statusCell(d), installButton(d), ignoredPill(d), removedPill(d),
      defaultConfigPill(d, defaultBlocked(d)))]},
    // The icons are chosen in the Settings tab (card "Display", "Action icons")
    action: {label: t("Action"), cell: d => [actionStrip(d)]},
  last_update: {label: t("Last update"), optional: true, sort: d => d.last_update, cell: d => [el("span", fmt(d.last_update), "nowrap")]},
  host_name: {label: t("Host name"), optional: true, sort: d => d.host_name, cell: d => [el("span", d.host_name || "–", "num")]},
  // NTP server: a click opens the NTP dialog of the device (like "NTP server" of the row menu)
  ntp: {label: "NTP", optional: true, sort: d => d.ntp, cell: d => {
    const b = el("button", d.ntp || "–", "cell-link"), label = t("Edit NTP server of {name}", {name: d.name});
    setTip(b, label + blockedLine(d)); b.setAttribute("aria-label", label); b.disabled = !editable(d); b.onclick = () => editValue(d, "ntp");
    return [b];
  }},
  menu: {label: "", fixed: true, cell: d => {
    const b = iconButton("dots", t("Actions for {name}", {name: d.name}), e => openRowMenu(d, e.currentTarget));
    b.dataset.device = d.id; return [b];   // an open row menu finds its button again after a new drawing
  }},
  // Mobile card only (hidden on wide screens by CSS, not offered in the column chooser)
  details: {label: "", fixed: true, cell: d => [detailsCell(d)]},
};
// Data columns can be reordered; selection (left) and menu/details (right) stay at the edges
const DATA_COLUMNS = Object.keys(COLUMNS).filter(k => !COLUMNS[k].fixed);
const defaultPrefs = () => ({sort: ["device", "asc"], hidden: DATA_COLUMNS.filter(k => COLUMNS[k].optional), order: [...DATA_COLUMNS]});
/** Hidden columns of "Reset columns": the optional ones; Host name is shown while the option
 *  "Resolve host names" is on (as when the option is switched on). */
const defaultHidden = () => defaultPrefs().hidden.filter(k => k !== "host_name" || !(ui.state && ui.state.host_names));
// Sort order, hidden columns and column order – kept per end device (browser storage);
// a new device starts with the defaults (device name ascending)
const prefs = {devices: defaultPrefs()};
const savePrefs = () => saveLocal("devices", prefs.devices);
/** Adopt the stored prefs of this end device; unknown column IDs are discarded. */
export function loadPrefs() {
  const raw = loadLocal("devices"), stored = raw && typeof raw === "object" ? raw : {};
  const known = k => DATA_COLUMNS.includes(k), base = defaultPrefs();
  const order = [...new Set((Array.isArray(stored.order) ? stored.order : []).filter(known))];
  const sort = Array.isArray(stored.sort) && COLUMNS[stored.sort[0]] && COLUMNS[stored.sort[0]].sort ? stored.sort : base.sort;
  // Optional columns added since the prefs were stored start hidden like on a new device
  const added = order.length ? DATA_COLUMNS.filter(k => !order.includes(k) && COLUMNS[k].optional) : [];
  // Columns added since then take their default place: after the column they follow by default
  for (const [i, k] of DATA_COLUMNS.entries()) if (!order.includes(k)) order.splice(i ? order.indexOf(DATA_COLUMNS[i - 1]) + 1 : 0, 0, k);
  prefs.devices = {sort: sort[1] === "desc" ? sort : [sort[0], "asc"],
    hidden: Array.isArray(stored.hidden) ? [...stored.hidden.filter(known), ...added] : base.hidden, order};
  loadActionPrefs();
}
/** Change the sort order (toolbar control and column heads share it). */
function setSort(value) { prefs.devices.sort = value; savePrefs(); render(true); }
// Toolbar control: all sortable columns, also those hidden in the table
const devSort = sortControl(DATA_COLUMNS.filter(k => COLUMNS[k].sort).map(k => [k, COLUMNS[k].label]), setSort);
$("dev-sort").replaceWith(devSort.node);
/** All column keys in display order; without the option "Resolve host names" there is no
 *  Host name column, without a device in an area of Home Assistant no Area column. */
const columnKeys = () => ["select", ...prefs.devices.order.filter(offered),
  ...Object.keys(COLUMNS).filter(k => COLUMNS[k].fixed && k !== "select")];
/** False for a column the app does not offer right now (Host name while the option is off,
 *  Area while no device has an area). */
const offered = key => key === "host_name" ? !!(ui.state && ui.state.host_names) : key === "area" ? !!(ui.state && anyArea(ui.state.devices)) : true;
// The option "Resolve host names" as last seen by this end device: switching it on shows
// the Host name column once (the user may hide it again)
function followHostNames() {
  const on = !!ui.state.host_names;
  if (on && loadLocal("hostNamesSeen") !== true && prefs.devices.hidden.includes("host_name")) {
    prefs.devices.hidden = prefs.devices.hidden.filter(k => k !== "host_name"); savePrefs(); syncChooser();
  }
  if (loadLocal("hostNamesSeen") !== on) saveLocal("hostNamesSeen", on);
  for (const n of document.querySelectorAll('#cols-devices .sort-item[data-col="host_name"], .sort-menu .sort-item[data-value="host_name"]')) n.hidden = !on;
  if (!on && prefs.devices.sort[0] === "host_name") prefs.devices.sort = ["device", prefs.devices.sort[1]];
  // The same for the Area column while no device has an area
  const areas = offered("area");
  for (const n of document.querySelectorAll('#cols-devices .sort-item[data-col="area"], .sort-menu .sort-item[data-value="area"]')) n.hidden = !areas;
  if (!areas && prefs.devices.sort[0] === "area") prefs.devices.sort = ["device", prefs.devices.sort[1]];
}
/** Move a data column before another one (drag & drop) or by one step (keyboard). */
function moveColumn(key, target) {
  const order = prefs.devices.order.filter(k => k !== key);
  order.splice(target == null ? order.length : Math.max(0, Math.min(order.length, target)), 0, key);
  prefs.devices.order = order; savePrefs(); render(true);
}
// All columns are rendered; columns hidden by the user only get a CSS class, so the
// mobile card (which ignores the column choice) always shows its fixed content.
const colClass = key => (prefs.devices.hidden.includes(key) ? " col-hidden" : "");

/** Sort rows by the chosen column; empty values last, ties by name. */
function sortRows(rows) {
  const [key, dir] = prefs.devices.sort, col = COLUMNS[key] && COLUMNS[key].sort ? COLUMNS[key] : COLUMNS.device;
  const sign = dir === "desc" ? -1 : 1;
  return [...rows].sort((a, b) => {
    const x = col.sort(a), y = col.sort(b);
    if (x == null || x === "") return y == null || y === "" ? 0 : 1;
    if (y == null || y === "") return -1;
    const c = typeof x === "number" && typeof y === "number" ? x - y : collator.compare(String(x), String(y));
    return sign * c || collator.compare(a.name || "", b.name || "");
  });
}
/** Table header: a click, Enter or the space bar on a sortable column sorts, a second
 *  time reverses (aria-sort names the order). Data columns are draggable (mouse) and
 *  movable with Alt+ArrowLeft/Right (keyboard). */
function tableHead() {
  const tr = el("tr");
  for (const key of columnKeys()) {
    const col = COLUMNS[key], th = el("th", col.label, `c-${key}${colClass(key)}`);
    const [sKey, dir] = prefs.devices.sort;
    if (col.sort) {
      th.classList.add("sortable");
      if (sKey === key) { th.dataset.dir = dir; th.setAttribute("aria-sort", dir === "desc" ? "descending" : "ascending"); }
    }
    if (!col.fixed) {
      th.tabIndex = 0; th.draggable = true; setTip(th, col.sort ? t("Click to sort · drag or Alt+Arrow to move") : t("Drag or Alt+Arrow to move"));
      th.ondragstart = e => { e.dataTransfer.setData("text/plain", key); e.dataTransfer.effectAllowed = "move"; };
      th.ondragover = e => { e.preventDefault(); th.classList.add("drop"); };
      th.ondragleave = () => th.classList.remove("drop");
      th.ondrop = e => {
        e.preventDefault(); th.classList.remove("drop");
        const from = e.dataTransfer.getData("text/plain");
        if (DATA_COLUMNS.includes(from) && from !== key) moveColumn(from, prefs.devices.order.filter(k => k !== from).indexOf(key));
      };
      th.onkeydown = e => {
        if (e.altKey && (e.key === "ArrowLeft" || e.key === "ArrowRight")) {
          e.preventDefault();
          moveColumn(key, prefs.devices.order.indexOf(key) + (e.key === "ArrowLeft" ? -1 : 1));
          const moved = document.querySelector(`#dev-cards th.c-${key}`); if (moved) moved.focus();
        } else if ((e.key === "Enter" || e.key === " ") && col.sort) { e.preventDefault(); th.onclick(); }
      };
    }
    if (col.sort) th.onclick = () => setSort([key, sKey === key && dir === "asc" ? "desc" : "asc"]);
    if (col.head) th.append(col.head());
    tr.append(th);
  }
  return box("thead", null, tr);
}
/** One device card (table with header) – or nothing if it has no rows. */
function deviceCard(title, rows, head, headExtra, section) {
  const h = box("div", "card-head", ...(head || []), el("h2", `${title} · ${rows.length}`), el("span", null, "spacer"), ...(headExtra || []));
  const tbody = el("tbody");
  for (const d of sortRows(rows)) {
    const tr = el("tr"); tr.dataset.key = d.id;
    if (d.ignored) tr.className = "ignored";
    for (const key of columnKeys()) {
      const c = el("td", null, `c-${key}${colClass(key)}`);
      c.append(...COLUMNS[key].cell(d)); tr.append(c);
    }
    tbody.append(tr);
  }
  const scroll = box("div", "dev-scroll", box("table", "dev-table", tableHead(), tbody));
  scroll.addEventListener("scroll", () => syncFades([scroll]), {passive: true});
  const node = card(null, null, h, scroll);
  node.dataset.section = section;
  return node;
}
// Wide screens: the table keeps the CSS widths of its shown columns plus room for
// the device name and scrolls sideways inside its card instead of cutting off the right columns
const WIDE = matchMedia("(min-width:701px)"), DEVICE_MIN = 220;
/** Minimum width of every device table from its laid-out columns (fixed widths + name). */
function fitTables() {
  if (!WIDE.matches) return;
  for (const table of document.querySelectorAll("#dev-cards .dev-table")) {
    const name = table.querySelector("thead th.c-device");
    if (name) table.style.setProperty("--dev-min", `${table.offsetWidth - name.offsetWidth + DEVICE_MIN}px`);
  }
}
WIDE.addEventListener("change", () => { fitTables(); syncFades(); });
// Soft edges of a sideways scrolling table (style.css, touch screens only): the frame .dev-scroll
// gets "fade-start" while more of the table lies left of the visible part and "fade-end" while
// more lies right of it; neither while the table fits. EDGE_SLACK: 1 px tolerance for rounded widths.
const EDGE_SLACK = 1;
/** Set the fade classes of the given frames (default: all device tables) – all read first, then all written. */
function syncFades(frames = document.querySelectorAll("#dev-cards .dev-scroll")) {
  const edges = [...frames].map(s => {
    const rest = s.scrollWidth - s.clientWidth;
    return [s, rest > EDGE_SLACK && s.scrollLeft > EDGE_SLACK, rest > EDGE_SLACK && s.scrollLeft < rest - EDGE_SLACK];
  });
  for (const [s, start, end] of edges) { s.classList.toggle("fade-start", start); s.classList.toggle("fade-end", end); }
}
addEventListener("resize", () => syncFades(), {passive: true});
// Kinds of the Shellys of other integrations and where they are updated
const OTHER_KINDS = {blu_gateway: "BLU TRV", bluetooth: "BLU (Bluetooth)", zha: "Zigbee (ZHA)", zigbee2mqtt: "Zigbee2MQTT",
  mqtt: "MQTT", matter: "Matter"};
/** "Where to update" of a Shelly of another integration. */
function whereToUpdate(o) {
  switch (o.kind) {
    case "blu_gateway": return o.gateway ? t("Update in the Shelly app, or later via its gateway “{gateway}”", {gateway: o.gateway}) : t("Update in the Shelly app");
    case "bluetooth": return t("Update in the Shelly app (Bluetooth)");
    case "zha": return t("Update with ZHA (Zigbee OTA)");
    case "zigbee2mqtt": return t("Update with Zigbee2MQTT");
    case "matter": return t("Update with the Home Assistant Matter server");
    default: return t("Update in the device's web interface or the Shelly app");
  }
}
/** Read-only card "Other Shellys": name, kind, model, firmware and where to update. */
function othersCard(list) {
  const head = cardHead(`${t("Other Shellys")} · ${list.length}`, el("span", t("Display only – no update function here"), "sub"));
  const cols = box("div", "oth-row oth-head", ...[t("Name"), t("Kind"), t("Model"), t("Firmware"), t("Where to update")].map(x => el("span", x)));
  const rows = list.map(o => box("div", "oth-row", el("span", o.name, "name oth-name"), el("span", OTHER_KINDS[o.kind] || o.kind, "oth-kind"),
    el("span", o.model || "–", "oth-model"), el("span", o.firmware || "–", "oth-fw"), el("span", whereToUpdate(o), "oth-where")));
  return card("others", null, head, cols, ...rows);
}
/** Device tab: one card per section in the order of SECTIONS (only sections with
 *  devices), then the read-only "Other Shellys"; the filter of the toolbar limits the
 *  rows ("Other Shellys": only that card, "All": every card). */
export function renderDevices() {
  const s = ui.state, q = searchText($("dev-search"));
  const ok = new Set(s.devices.filter(installable).map(d => d.id));
  for (const id of [...selected]) if (!ok.has(id)) selected.delete(id);
  followHostNames(); syncChooser();
  const searched = s.devices.filter(d => matches(q, [d.name, d.shelly_name, d.ip, d.host_name, d.model, d.type, d.area]));
  syncAreaFilter(searched);
  const found = searched.filter(areaMatch);
  const others = (s.others || []).filter(o => matches(q, [o.name, o.model, o.firmware, OTHER_KINDS[o.kind]]));
  if (!FILTERS.some(f => f[0] === ui.devFilter)) ui.devFilter = "all";
  // Counts of the filter entries respect the search
  // "On hold" only while the option "Offer updates only after (days)" is above 0
  const filterItem = devFilter.node.querySelector('.filter-item[data-value="hold"]');
  if (filterItem) filterItem.hidden = !(s.offer_after_days > 0);
  if (ui.devFilter === "hold" && !(s.offer_after_days > 0)) ui.devFilter = "all";
  devFilter.set(ui.devFilter, Object.fromEntries(FILTERS.map(([key, , fn]) => [key, key === "others" ? others.length : found.filter(fn).length])));
  devSort.set(prefs.devices.sort);
  // Width of the action column: icons per row (at most 5, fewer make the column narrower)
  $("dev-cards").style.setProperty("--act-n", String(Math.min(ACT_PER_ROW, shownActions().length)));
  syncActionChooser();
  const rows = found.filter(filterFn(ui.devFilter)), bySection = new Map(SECTIONS.map(([key]) => [key, []]));
  shownRows = rows;
  for (const d of rows) bySection.get(sectionOf(d)).push(d);
  const cards = [];
  for (const [key, title] of SECTIONS) {
    const list = bySection.get(key);
    if (!list.length) continue;
    if (key !== "updates" && key !== "beta") { cards.push(deviceCard(title, list, null, null, key)); continue; }
    // "Updates Available" and "Beta Updates" each have their own selection and button:
    // one dialog never mixes stable and beta versions
    const sel = list.filter(d => ok.has(d.id)), mine = sel.filter(d => selected.has(d.id));
    const all = input("checkbox");
    all.setAttribute("aria-label", key === "beta" ? t("Select all installable beta updates") : t("Select all installable updates"));
    // Without an installable device the box is hidden (its place is kept, like a row without checkbox)
    all.disabled = !sel.length; all.checked = sel.length > 0 && sel.every(d => selected.has(d.id));
    if (!sel.length) all.classList.add("ghost");
    all.onchange = () => { for (const d of sel) all.checked ? selected.add(d.id) : selected.delete(d.id); render(true); };
    const go = el("button", t("Review & install ({n})", {n: mine.length}), "primary"); go.disabled = !mine.length;
    go.onclick = () => openInstall(mine);
    cards.push(deviceCard(title, list, [all], [go], key));
  }
  if (others.length && ["all", "others"].includes(ui.devFilter)) cards.push(othersCard(others));
  if (!cards.length) cards.push(emptyCard(s.devices.length || (s.others || []).length ? t("No devices match.") :
    s.first_start_open ? t("No devices yet – they are found by the first check.") : t("No devices yet – run “Check now”.")));
  // Above the cards: the line of the certificates to trust and the line of the Shellys that
  // switched HTTPS off (all devices, not only the shown ones), above them the strip "Security"
  // (while devices are known), above it the card "Getting started" of a fresh installation,
  // on phones the line of the missing Shellys first
  const certs = certificateLine(s.devices), off = httpsOffLine(s.devices);
  if (certs) cards.unshift(certs);
  if (off) cards.unshift(off);
  if (s.devices.length) cards.unshift(securityStrip(found));
  const start = gettingStartedCard(); if (start) cards.unshift(start);
  listingLine(s, cards);
  // A new rendering keeps where each card was scrolled sideways
  const scrolled = new Map([...document.querySelectorAll("#dev-cards .card[data-section]")]
    .map(c => [c.dataset.section, c.querySelector(".dev-scroll")?.scrollLeft || 0]));
  $("dev-cards").replaceChildren(...cards);
  fitTables();
  for (const c of cards) {
    const left = scrolled.get(c.dataset?.section), scroll = c.querySelector?.(".dev-scroll");
    if (!left || !scroll) continue;
    scroll.scrollLeft = left;
    if (scroll.scrollLeft) scroll.dataset.restored = "1";   // its scroll event leaves an open row menu open
  }
  syncFades();
  refreshRowMenu();
}
// ---- CSV export
// Toolbar icon (wide screens, before "Columns"): saves the list as shown – search, filter
// and area filter applied, in the chosen sort order – at once, without a dialog.
let shownRows = [];
/** Save the shown devices as CSV file. */
function exportCsv() {
  const heads = [t("Name"), t("Shelly name"), t("Area"), t("Model"), t("Generation"), "IP", t("Firmware"), t("Available"), t("Status"), t("Last check")];
  const lines = sortRows(shownRows).map(d => [d.name, d.shelly_name, d.area, d.model, d.gen, d.ip, d.version, d.has_update ? d.offer_version : "",
    statusLabel(d), d.last_check ? fmt(d.last_check) : ""]);
  saveCsv([heads, ...lines], `shelly-devices-${isoDay(new Date())}.csv`);
}
$("cols").before(iconButton("download", t("Save the list as CSV file"), exportCsv, "tool-btn csv-btn"));
// ---- Shellys not listed
// Shellys of the Shelly integration that Home Assistant knows but the app does not list
// (state field listing {listed, missing: [{name, model, reason}]}, updated by full checks)
const MISSING_REASONS = {
  disabled: [t("Disabled in Home Assistant"), t("Enable the device (or its entry) in Settings → Devices & services → Shelly.")],
  discovered: [t("Found, but not set up"), t("Home Assistant discovered it in the network – add it in Settings → Devices & services.")],
  ignored: [t("Ignored in Home Assistant"), t("The discovery was ignored – stop ignoring it in Settings → Devices & services → Shelly, then add it.")],
};
/** Dialog "Shellys not listed": one entry per missing Shelly with its reason and what to do. */
function openMissing() {
  const l = ui.state.listing, total = l.listed + l.missing.length;
  const rows = l.missing.map(m => {
    const [reason, fix] = MISSING_REASONS[m.reason] || [m.reason, ""];
    return box("div", "miss-row", box("div", "miss-head", el("span", m.name, "name"), el("span", reason, "tag warn")),
      m.model ? el("div", m.model, "sub") : null, fix ? el("div", fix, "miss-fix") : null);
  });
  modal(t("Shellys not listed"), [
    el("p", t("Home Assistant knows {total} Shellys of the Shelly integration; {listed} of them are listed here.", {total, listed: l.listed})),
    section(`${t("Not listed")} · ${l.missing.length}`, box("div", "miss-list", ...rows)),
    section(t("Still missing?"), el("p", t("A Shelly that Home Assistant does not know cannot be listed – add it to the Shelly integration first. ") +
      t("Shellys of other integrations (Bluetooth, Zigbee, Matter) are shown under “Other Shellys”."), "hint"))]);
}
/** Line "N of M Shellys listed · Why are K missing?" (only while at least one is missing):
 *  right in the toolbar on wide screens, above the first card on phones. */
function listingLine(s, cards) {
  for (const n of document.querySelectorAll("#view-devices .listing")) n.remove();
  const l = s.listing;
  if (!l || !l.missing || !l.missing.length) return;
  const make = () => {
    const b = el("button", null, "listing"); b.type = "button";
    b.append(el("span", t("{listed} of {total} Shellys listed", {listed: l.listed, total: l.listed + l.missing.length})),
      el("span", t("Why are {n} missing?", {n: l.missing.length}), "listing-link"));
    b.onclick = openMissing; return b;
  };
  document.querySelector("#view-devices .tb-extra").prepend(make());
  const phone = make(); phone.classList.add("listing-phone"); cards.unshift(phone);
}

// ---- Column chooser
// "Columns": round icon at the right end of the toolbar (wide screens only; the phone tiles
// have a fixed layout). Its popover looks like the sort and filter tools: title, one entry
// per data column with a check mark while shown (a click keeps the popover open), "Reset
// columns" last. A dot on the icon while the columns differ from the default.
let columnsTool = null;
/** Build the column chooser once; its entries follow prefs (syncChooser). */
export function buildChooser() {
  const items = DATA_COLUMNS.map(key => {
    const b = el("button", COLUMNS[key].label, "sort-item"); b.type = "button"; b.role = "menuitemcheckbox"; b.dataset.col = key;
    b.onclick = () => {
      const hidden = new Set(prefs.devices.hidden); hidden.has(key) ? hidden.delete(key) : hidden.add(key);
      prefs.devices.hidden = [...hidden]; savePrefs(); syncChooser(); render(true);
    };
    return b;
  });
  const reset = el("button", t("Reset columns"), "sort-item reset-cols"); reset.type = "button"; reset.role = "menuitem";
  reset.onclick = () => { prefs.devices = {...defaultPrefs(), hidden: defaultHidden()}; savePrefs(); syncChooser(); render(true); };
  const menu = box("div", "sort-menu", el("div", t("Columns"), "pop-title"), ...items, el("hr"), reset);
  menu.role = "menu"; menu.id = "cols-devices";
  columnsTool = toolButton("columns", t("Columns"), menu); columnsTool.node.id = "cols";
  $("cols").replaceWith(columnsTool.node);
}
/** Check marks of the chooser from prefs; the dot while hidden columns or their order differ
 *  from the default (columns the app does not offer right now do not count). */
export function syncChooser() {
  for (const b of $("cols-devices").querySelectorAll("[data-col]")) b.setAttribute("aria-checked", String(!prefs.devices.hidden.includes(b.dataset.col)));
  const shown = keys => DATA_COLUMNS.filter(k => offered(k) && !keys.includes(k)).join();
  const changed = shown(prefs.devices.hidden) !== shown(defaultHidden()) ||
    prefs.devices.order.filter(offered).join() !== DATA_COLUMNS.filter(offered).join();
  columnsTool.button.classList.toggle("has-value", changed);
}
$("dev-search").oninput = () => render(true);
searchTool($("dev-search"));

// ---------------------------------------------------------------- Row menu ⋮
const rowmenu = $("rowmenu");
let menuOwner = null;   // label of the ⋮ button the open menu belongs to
let menuDevice = null;   // ID of the device the open menu belongs to
/** What the row menu entries of a device depend on: the state, whether its settings can be
 *  changed (edit_blocker) and the reason of menu_blocker (the full check or work on this
 *  device itself; "" while nothing blocks). */
function menuContext(d) {
  const s = ui.state || {}, blocked = blockerText(d.menu_blocker, d, s);
  return {s, can: editable(d), blocked, why: blocked ? t("Not available – {reason}", {reason: blocked}) : ""};
}
// Permanent entries of the row menu – also selectable as action icons (default off, after the
// eleven feature icons; one rule for both places). key: stored in the browser, never rename;
// label / icon: in the chooser "Action icons"; offered(s): app-wide condition (option) – while
// false the entry is neither in the row menu nor in the chooser nor in the action column;
// entry(d, c) (c of menuContext): the entry for this device or null where the row menu leaves
// it out: {label, run | href, enabled, note (hint below it in the row menu, also the
// tooltip of the greyed-out icon), why (only the tooltip of the greyed-out icon), set (yellow
// icon: a state of the device is set), icon (other icon for this state)}.
const MENU_ACTIONS = [
  {key: "check", icon: "update", label: t("Check for updates"),
    entry: (d, c) => ({label: t("Check for updates"), run: () => checkDevice(d), enabled: !c.blocked, why: c.why})},
  // Downgrade to a stored older version – Gen2+ only, also up to date / ignored devices,
  // and only while the option "Allow downgrades" is on (else the entry is not shown).
  // Disabled (no dialog) while no older version is stored or something blocks it; a
  // scheduled installation blocks it like "Install", a stored version offered without the
  // update server's answer until the next check: disabled with the hint below it
  {key: "downgrade", icon: "history", label: t("Downgrade"), offered: s => !!s.allow_downgrade, entry: d => {
    if (!(d.gen >= 2)) return null;
    if (d.planned) return {label: t("Downgrade"), run: () => {}, enabled: false, note: t("Cancel the scheduled installation first")};
    const reason = d.downgrade_blocker ? blockerText(d.downgrade_blocker, d) : "";
    return {label: t("Downgrade"), run: () => openDowngrade(d), enabled: !d.downgrade_blocker && d.downgrades > 0,
      note: d.downgrade_blocker === "store_fallback" ? reason : "",
      why: reason ? t("Not available – {reason}", {reason}) : t("No older version is stored")};
  }},
  {key: "details", icon: "info", label: t("Device details"), entry: d => ({label: t("Device details"), run: () => showStatus(d), enabled: true})},
  {key: "reload", icon: "sync", label: t("Reload device info"),
    entry: (d, c) => ({label: t("Reload device info"), run: () => reloadDevice(d), enabled: !c.blocked && !!d.ip, why: c.why || NO_ADDRESS})},
  {key: "web", icon: "openNew", label: t("Open web UI"), entry: d => webUrl(d) ? {label: t("Open web UI"), href: webUrl(d), enabled: true} : null},
  {key: "ntp", icon: "clock", label: t("NTP server"),
    entry: (d, c) => ({label: t("NTP server"), run: () => editValue(d, "ntp"), enabled: c.can, why: blockedLine(d).trim()})},
  {key: "backups", icon: "backup", label: t("Backups"), entry: d => ({label: t("Backups"), run: () => openDeviceBackups(d.id), enabled: true})},
  // Default configuration – only while "Manage default configurations" is on and only for a
  // device that can keep one, or no longer can while its password is stored (configLost);
  // yellow while one is set. Greyed out with its reason below it
  // unless the common hint of the menu (menu_blocker) already names one
  {key: "default_config", icon: "fileCog", label: t("Default configuration"), offered: s => !!s.default_config_manage,
    entry: (d, c) => manageable(d) || configLost(d) ? {label: t("Default configuration"), run: () => openDefaultConfig(d), enabled: !defaultBlocked(d),
      note: c.blocked ? "" : defaultBlocked(d), why: defaultBlocked(d), set: !!(d.default_config && d.default_config.exists)} : null},
  // Ignore – a device removed from Home Assistant cannot be ignored, it can be removed from
  // the list instead; an ignored device shows the icon yellow ("Resume device")
  {key: "ignore", icon: "eyeOff", label: t("Ignore device"), entry: (d, c) => d.removed ?
    {label: t("Remove from list"), icon: "delete", run: () => forgetDevice(d), enabled: !c.blocked, why: c.why} :
    {label: d.ignored ? t("Resume device") : t("Ignore device"), run: () => setIgnored(d, !d.ignored), enabled: !d.installing, set: !!d.ignored,
      why: t("Not available – {reason}", {reason: blockerText("installing", d)})}},
];
const menuAction = key => MENU_ACTIONS.find(a => a.key === key);
/** Open the action menu of a device next to its ⋮ button. Choosing an entry and the
 *  Escape key return the keyboard focus to that button. The permanent entries come from
 *  MENU_ACTIONS (same availability as their action icons). refresh: the open menu is
 *  drawn again with the current state of the device (see refreshRowMenu); the keyboard
 *  focus stays on the entry it was on. */
function openRowMenu(d, anchor, refresh = false) {
  const c = menuContext(d), can = c.can, items = [];
  menuOwner = anchor.getAttribute("aria-label"); menuDevice = d.id;
  const add = (text, fn, enabled = can, cls = "") => {
    const b = el("button", text, cls); b.role = "menuitem"; b.disabled = !enabled;
    b.onclick = () => { closeRowMenu(true); fn(); }; items.push(b);
  };
  // One permanent entry (left out while its option is off or the device has none) with its hint
  const put = key => {
    const item = menuAction(key), e = (!item.offered || item.offered(c.s)) && item.entry(d, c);
    if (!e) return;
    if (e.href) { const a = externalLink(e.label, e.href); a.role = "menuitem"; items.push(a); }
    else add(e.label, e.run, e.enabled);
    if (e.note) items.push(el("div", e.note, "menu-hint"));
  };
  // The full check blocks everything; otherwise only work on this device itself (menu_blocker)
  const s = c.s, blocked = c.blocked;
  // Group 1: updates
  put("check");
  if (installable(d)) add(t("Install update"), () => openInstall([d]), true);   // only for Ready
  if (held(d)) add(t("Offer update now"), () => offerNow(d), !blocked);
  // Scheduled installation: install it now (the usual dialog; possible while only the plan
  // blocks the installation, else with the reason below it) or cancel it
  if (d.planned) {
    const later = d.install_blocker !== "planned" ? blockerText(d.install_blocker, d, s) : "";
    add(t("Install now"), () => openInstall([d]), !later);
    if (later && later !== blocked) items.push(el("div", t("Not available – {reason}", {reason: later}), "menu-hint"));
    add(t("Cancel scheduled installation"), () => cancelPlan(d), true);
  }
  // "Install at" of the installation dialog is not offered for this device: the reason below "Install update" (plan_blocker)
  if (d.plan_blocker && installable(d)) items.push(el("div", blockerText(d.plan_blocker, d, s), "menu-hint"));
  put("downgrade");
  // Group 2: the device itself
  items.push(el("hr"));
  put("details");
  // Until the next check of the device (the check after an intermediate version keeps it)
  if (d.after_update) add(t("Comparison after update"), () => openComparison(d), true);
  put("reload");
  if (blocked) items.push(el("div", c.why, "menu-hint"));   // reason, also for touch
  put("web");
  // Group 3: device settings
  items.push(el("hr"));
  put("ntp");
  add(t("Power-on action"), () => editAop(d), can && !!(d.outputs && d.outputs.length));
  add(t("Eco mode"), () => editSwitch(d, "eco"), can && typeof d.eco === "boolean");
  add(d.password_set ? t("Device password (stored)") : t("Device password"), () => editPassword(d));
  add(t("HTTPS"), () => openHttps(d), true);   // the popup shows the state also where HTTPS is not available
  put("backups");
  put("default_config");
  // Group 4: ignore (or remove from the list)
  items.push(el("hr"));
  put("ignore");
  // Group 5: restart
  items.push(el("hr"));
  add(t("Restart"), () => restartDevice(d), can, "red");
  const r = anchor.getBoundingClientRect();
  if (refresh) {
    // Drawn again only when an entry changed (a click in progress is not lost), placed again at its
    // ⋮ button in any case (a new sort order may move the row); the keyboard
    // focus stays on the entry with the same text, else on the first available one
    const look = nodes => nodes.map(n => `${n.tagName}|${n.textContent}|${n.disabled ? 1 : 0}`).join("\n");
    if (r.bottom < 0 || r.top > innerHeight) { closeRowMenu(); return; }   // its row left the window
    if (look(items) !== look([...rowmenu.children])) {
      const focused = rowmenu.contains(document.activeElement) ? document.activeElement.textContent : null;
      rowmenu.replaceChildren(...items);
      if (focused !== null) {
        const live = [...rowmenu.querySelectorAll("a,button:not(:disabled)")];
        (live.find(n => n.textContent === focused) || live[0])?.focus({preventScroll: true});
      }
    }
  } else {
    rowmenu.replaceChildren(...items);
  }
  rowmenu.hidden = false;
  rowmenu.style.top = Math.min(r.bottom + 4, innerHeight - rowmenu.offsetHeight - 8) + "px";
  rowmenu.style.left = Math.max(8, r.right - rowmenu.offsetWidth) + "px";
  if (!refresh) rowmenu.querySelector("a,button:not(:disabled)")?.focus();
}
/** An open row menu follows the state after each new drawing of the list: its entries are
 *  enabled or greyed out as the device allows now (e.g. once a running action has ended).
 *  It closes when its device or its ⋮ button is no longer in the list. */
function refreshRowMenu() {
  if (rowmenu.hidden) return;
  const d = (ui.state?.devices || []).find(x => x.id === menuDevice);
  const anchor = d && [...document.querySelectorAll("#dev-cards td.c-menu button")].find(b => b.dataset.device === d.id);
  if (anchor) openRowMenu(d, anchor, true); else closeRowMenu();
}
/** Check only this device (no installation); the server refuses a second check (409). */
function checkDevice(d) {
  reloadAfter(api(`${devUrl(d)}/check`, {}), t("Check"));
}
/** "Offer update now": lift the offer delay of the held version for this device; the
 *  server then checks the device, which provides the update (installed after approval). */
function offerNow(d) {
  reloadAfter(api(`${devUrl(d)}/offer-now`, {}), t("Offer update now"));
}
// Marks of a running Reload Device Info until the state of the server names them itself
const RELOAD_MARKS = {activity: "reloading", install_blocker: "reloading", edit_blocker: "reloading", menu_blocker: "reloading"};
/** Reload Device Info: device-only read (no firmware lookup), row shows the
 *  loading state (controls greyed out), then a short success or warning – no popup. */
async function reloadDevice(d) {
  const row = ui.state.devices.find(x => x.id === d.id), before = row && {...row};
  if (row) { Object.assign(row, RELOAD_MARKS); render(true); }
  try {
    const r = await api(`${devUrl(d)}/reload`, {});
    r.warning ? toast(`${d.name}: ${r.warning}`, true) : toast(t("{name}: device info reloaded", {name: d.name}));
  } catch (e) { toast(`${d.name}: ${e.message}`, true); }
  // The state object may be reused for an unchanged (304) answer: undo the local marks
  if (row && row.activity === "reloading") for (const key of Object.keys(RELOAD_MARKS)) row[key] = before[key];
  load(true);
}
/** Ignore or resume a device (local only; resuming sends nothing to the device). */
function setIgnored(d, ignored) {
  reloadAfter(api(`${devUrl(d)}/ignore`, {ignored}).then(() => selected.delete(d.id)), t("Ignore"));
}
/** Remove a device that was removed from Home Assistant from the list, after a
 *  confirmation (its stored data and stored password are forgotten). */
function forgetDevice(d) {
  confirmDialog({title: t("Remove from list?"), icon: "delete", button: t("Remove"),
    content: [el("p", t("{name} was removed from Home Assistant / the Shelly integration. Its stored data and a password stored in this app are deleted.", {name: d.name})),
      el("p", t("If the device is added to Home Assistant again, the next full check lists it anew."), "hint")],
    action: async () => {
      await api(`${devUrl(d)}/forget`, {confirm: true}); selected.delete(d.id); closeModal(); toast(t("{name}: removed from the list", {name: d.name}));
    }});
}
/** Close the row menu. refocus: the keyboard focus returns to the ⋮ button it was
 *  opened from (the list may have been redrawn since: found by its label). */
export function closeRowMenu(refocus) {
  if (rowmenu.hidden) return;
  rowmenu.hidden = true;
  const button = refocus && [...document.querySelectorAll("#dev-cards td.c-menu button")].find(b => b.getAttribute("aria-label") === menuOwner);
  if (button) button.focus({preventScroll: true});
}
document.addEventListener("click", e => { if (!rowmenu.hidden && !rowmenu.contains(e.target) && !e.target.closest("td.c-menu")) closeRowMenu(); });
document.addEventListener("keydown", e => { if (e.key === "Escape") { closeRowMenu(true); hideTip(); } });
// Scrolling closes the menu and the list "Action icons" – not the restored sideways position of a new rendering (see renderDevices)
addEventListener("scroll", e => {
  if (e.target instanceof HTMLElement && e.target.dataset.restored) { delete e.target.dataset.restored; return; }
  closeRowMenu(e);
  if (!actPop.hidden && !actPop.contains(e.target)) closeActionChooser();   // the list "Action icons" scrolls inside itself
}, true);

// ---- Action icons
// Choice of the icons in the action column (wide screens) and of the labeled buttons in the
// details of the phone tiles, same icons in the same order: the button "Choose icons" of the
// Settings tab (card "Display") opens the list "Action icons" – per icon a tick (shown) and
// arrows (order), "Reset action icons" last; at least one icon stays shown. Kept per browser
// like the columns. At most ACT_PER_ROW icons per row, any number of rows.
const ACT_PER_ROW = 5;
// HTTPS of the Shelly (certificates.js): after the password protection
const HTTPS_ICON = {key: "https", icon: "certificate", label: t("HTTPS"), node: (d, labeled) => httpsAction(d, labeled)};
// The eleven feature icons (default: shown, in this order); node(d, labeled) builds the icon
const FEATURE_ICONS = [
  {key: "aop", icon: "aop", label: t("Power-on action"), node: (d, labeled) => aopButton(d, labeled)},
  ...ACTION_ITEMS.flatMap(item => [{key: item.key, icon: item.icon, label: item.label, node: (d, labeled) => actionButton(d, item, labeled)},
    ...(item.key === "auth_enabled" ? [HTTPS_ICON] : [])]),
  {key: "restart", icon: "restart", label: t("Restart"), node: (d, labeled) => restartButton(d, labeled)},
];
// Every selectable icon in its default order: the feature icons, then the permanent row menu
// entries (default: hidden). A new row menu entry in MENU_ACTIONS is selectable at once.
const ACTION_ICONS = [...FEATURE_ICONS, ...MENU_ACTIONS];
const actionIcon = key => ACTION_ICONS.find(a => a.key === key);
const defaultActions = () => ({order: ACTION_ICONS.map(a => a.key), hidden: MENU_ACTIONS.map(a => a.key)});
let actPrefs = defaultActions();
const saveActionPrefs = () => saveLocal("actionIcons", actPrefs);
/** False for an icon whose option is off right now (e.g. Downgrade without "Allow downgrades"). */
const offeredAction = a => !a.offered || a.offered(ui.state || {});
/** Adopt the stored choice of this browser: unknown keys are dropped; an icon added since
 *  then takes its default place and its default (feature icons shown, menu entries hidden). */
function loadActionPrefs() {
  const raw = loadLocal("actionIcons"), stored = raw && typeof raw === "object" ? raw : {}, keys = ACTION_ICONS.map(a => a.key);
  const order = [...new Set((Array.isArray(stored.order) ? stored.order : []).filter(k => keys.includes(k)))];
  const added = keys.filter(k => !order.includes(k) && menuAction(k));
  for (const [i, k] of keys.entries()) if (!order.includes(k)) order.splice(i ? order.indexOf(keys[i - 1]) + 1 : 0, 0, k);
  const hidden = Array.isArray(stored.hidden) ? [...new Set([...stored.hidden.filter(k => keys.includes(k)), ...added])] : defaultActions().hidden;
  actPrefs = {order, hidden};
}
/** Offered icons in the chosen order; shown: only those with a tick. */
const offeredActions = (p = actPrefs) => p.order.map(actionIcon).filter(offeredAction);
/** Icons of the action column; the default ones while none of the chosen is offered right now. */
function shownActions() {
  const shown = offeredActions().filter(a => !actPrefs.hidden.includes(a.key));
  return shown.length ? shown : offeredActions(defaultActions()).filter(a => !defaultActions().hidden.includes(a.key));
}
/** Show or hide one icon; the last shown icon stays. */
function toggleAction(key) {
  const shown = offeredActions().filter(a => !actPrefs.hidden.includes(a.key));
  if (!actPrefs.hidden.includes(key) && shown.length === 1 && shown[0].key === key) return;
  actPrefs.hidden = actPrefs.hidden.includes(key) ? actPrefs.hidden.filter(k => k !== key) : [...actPrefs.hidden, key];
  actionsSaved();
}
/** Move an icon one place up (-1) or down (1) among the offered icons. */
function moveAction(key, step) {
  const list = offeredActions().map(a => a.key), other = list[list.indexOf(key) + step];
  if (!other) return;
  const order = [...actPrefs.order], i = order.indexOf(key), j = order.indexOf(other);
  [order[i], order[j]] = [order[j], order[i]];
  actPrefs.order = order; actionsSaved();
}
/** Store a new choice: the open list follows at once (also in the Settings tab), the
 *  Devices tab is drawn again (it draws itself when it is not shown now). */
function actionsSaved() { saveActionPrefs(); syncActionChooser(); render(true); }
// The list is one popover, fixed below the button that opened it, open across renderings; a
// click outside, Escape or scrolling the page closes it
const actPop = box("div", "act-pop sort-menu"); actPop.id = "act-icons"; actPop.role = "menu"; actPop.hidden = true;
const actRows = new Map(ACTION_ICONS.map(a => {
  const pick = el("button", null, "sort-item act-pick"); pick.type = "button"; pick.role = "menuitemcheckbox";
  pick.append(box("span", "act-tick", icon("check")), icon(a.icon), el("span", a.label)); pick.onclick = () => toggleAction(a.key);
  const up = iconButton("chevronUp", t("Move {name} up", {name: a.label}), () => moveAction(a.key, -1), "act-move");
  const down = iconButton("chevronDown", t("Move {name} down", {name: a.label}), () => moveAction(a.key, 1), "act-move");
  return [a.key, {row: box("div", "act-row", pick, up, down), pick, up, down}];
}));
const actReset = el("button", t("Reset action icons"), "sort-item"); actReset.type = "button"; actReset.role = "menuitem";
actReset.onclick = () => { actPrefs = defaultActions(); actionsSaved(); };
const actList = box("div", "act-rows");
actPop.append(el("div", t("Action icons"), "pop-title"), actList, el("hr"), actReset);
document.body.append(actPop);
let actAnchor = null;   // the button the open list belongs to (keyboard focus returns there)
/** Ticks, arrows and order of the list from the choice; keeps the keyboard focus inside it. */
function syncActionChooser() {
  const list = offeredActions(), shown = list.filter(a => !actPrefs.hidden.includes(a.key));
  const focused = actPop.contains(document.activeElement) ? document.activeElement : null;
  for (const [key, r] of actRows) r.row.hidden = !list.some(a => a.key === key);
  const rows = actPrefs.order.map(k => actRows.get(k).row);
  if (rows.some((row, i) => actList.children[i] !== row)) actList.replaceChildren(...rows);
  list.forEach((a, i) => {
    const r = actRows.get(a.key), on = shown.includes(a), last = on && shown.length === 1;
    r.pick.setAttribute("aria-checked", String(on));
    if (last) r.pick.setAttribute("aria-disabled", "true"); else r.pick.removeAttribute("aria-disabled");
    setTip(r.pick, last ? t("At least one action icon stays shown.") : "");
    r.up.disabled = i === 0; r.down.disabled = i === list.length - 1;
  });
  // Moving a row loses the focus, an arrow at the end of the list is disabled: back to the clicked control or its tick
  if (focused && (focused.disabled || document.activeElement !== focused)) {
    (focused.disabled ? focused.closest(".act-row").querySelector(".act-pick") : focused).focus({preventScroll: true});
  }
}
/** Open the list "Action icons" below anchor (right edges aligned, inside the window); a
 *  second click on anchor closes it. Used by the button "Choose icons" of the Settings tab. */
export function openActionChooser(anchor) {
  if (!actPop.hidden && actAnchor === anchor) { closeActionChooser(true); return; }
  closeRowMenu(); hideTip(); syncActionChooser(); actPop.hidden = false;
  if (actAnchor) actAnchor.setAttribute("aria-expanded", "false");
  actAnchor = anchor; anchor.setAttribute("aria-expanded", "true");
  const r = anchor.getBoundingClientRect();
  actPop.style.top = Math.max(8, Math.min(r.bottom + 6, innerHeight - actPop.offsetHeight - 8)) + "px";
  actPop.style.left = Math.max(8, r.right - actPop.offsetWidth) + "px";
  const first = actPop.querySelector(".act-pick"); if (first) first.focus();
}
/** Close the list; refocus: the keyboard focus returns to the button that opened it. */
function closeActionChooser(refocus) {
  if (actPop.hidden) return;
  actPop.hidden = true;
  const button = actAnchor; actAnchor = null;
  if (!button) return;
  button.setAttribute("aria-expanded", "false");
  if (refocus && button.isConnected) button.focus({preventScroll: true});
}
document.addEventListener("click", e => {
  if (!actPop.hidden && !actPop.contains(e.target) && !(actAnchor && actAnchor.contains(e.target))) closeActionChooser();
});
document.addEventListener("keydown", e => { if (e.key === "Escape" && !actPop.hidden) closeActionChooser(true); });
