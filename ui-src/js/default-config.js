// Default configuration of a device: the "Default config" marker next to the status, its
// line in the device details, and the dialogs to set, replace and remove it (while the
// option "Manage default configurations" is on). Also the dialog "Set default config" of the
// tab "Backups & Config" (several devices): the tick list of the devices, its password,
// warning and required tick, then the progress and the result of that run. The password
// goes to the server only in the request of a dialog; no answer and no state carries it.
import {
  $, api, attachTip, box, checkLine, checkbox, closeModal, collator, confirmDialog, devUrl, el, field, fmt, fmtSize, formError, gateButton, input,
  loadLocal, message, messageBody, modal, modalOpen, saveLocal, section, t, tn, ui, valueList, warnBox,
} from "./core.js";
import {PASSWORD_MAX, featureStrip, newPasswordError} from "./device-settings.js";
import {follow} from "./backups.js";
import {serverText} from "./server-texts.js";

// ---------------------------------------------------------------- Marker and details
const TITLE = () => t("Default configuration");
/** The default configuration of a device as the state reports it ({} if none). */
const configOf = d => d.default_config || {};
/** True while the option is on and the device can keep one (and is listed in Home Assistant). */
export const manageable = d => !!(ui.state && ui.state.default_config_manage) && configOf(d).supported === true && !d.removed;
/** True while the option is on and this app keeps the password of a default configuration for a device that can no
 *  longer keep one (its firmware dropped it): its menu entry stays, greyed out with the reason. */
export const configLost = d => !!(ui.state && ui.state.default_config_manage) && configOf(d).supported === false && !!configOf(d).password_stored && !d.removed;
/** "Set on <time>" (or "Set" without a time) of a set default configuration, "Not set", or null while unknown. */
function setText(dc) {
  if (dc.exists === true) return dc.created ? t("Set on {time}", {time: fmt(dc.created)}) : t("Set");
  return dc.exists === false ? t("Not set") : null;
}
/** Value of the line "Default configuration" in the device details (null: not shown). */
export function defaultConfigLine(d) {
  const dc = configOf(d), text = setText(dc);
  return text && dc.error ? `${text} · ${t("The device reports: {error}", {error: dc.error})}` : text;
}
/** Tooltip of the marker: date and effect; while the dialog can be opened, how. */
function pillText(d) {
  const dc = configOf(d);
  return [dc.created ? t("Default configuration set on {time}.", {time: fmt(dc.created)}) : t("Default configuration set."),
    t("A factory reset restores that setup instead of emptying the device."),
    dc.error ? t("The device reports: {error}", {error: dc.error}) : null,
    manageable(d) ? t("Click to replace or remove it") : null].filter(Boolean).join("\n");
}
/** Yellow marker "Default config" next to the status while the device keeps a default
 *  configuration (like "Ignored"; shown regardless of the option). While the option is on it
 *  opens the dialog; why: the reason it is not possible now ("" while possible). */
export function defaultConfigPill(d, why) {
  if (configOf(d).exists !== true) return null;
  const label = t("Default config");
  if (!manageable(d)) { const p = el("span", label, "pill p-defcfg"); p.tabIndex = 0; attachTip(p, () => pillText(d), true); return p; }
  const p = el("button", label, "pill p-defcfg"); attachTip(p, () => pillText(d));
  p.onclick = () => openDefaultConfig(d, why);
  return p;
}

// ---------------------------------------------------------------- Dialog
// Random ID of this browser, sent with "Set as default" / "Replace": only the browser that
// started a setting opens its result by itself. Kept in localStorage (also across tabs and
// reloads, loadLocal/saveLocal); without it, in memory for this page.
const CLIENT = (() => {
  const kept = loadLocal("default-config-client");
  if (typeof kept === "string" && /^[0-9a-f]{32}$/.test(kept)) return kept;
  const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join("");
  saveLocal("default-config-client", id); return id;
})();
/** How a Shelly is reset to its true factory settings (each model has its own way; the time is an example). */
export const resetHow = () => t("How this reset works depends on the model – see its manual, for example holding the button for 30 seconds.");
// Password lost: what the Shelly itself offers
const LOST = () => t("Password lost: only a reset to the true factory settings on the device itself removes the default configuration.")
  + " " + resetHow();
const STORED = () => t("Stored in this app · used automatically");
/** Hint below a password field: whether this app keeps it, and the way back without it. */
function passwordHint(first) {
  const kept = !!(ui.state && ui.state.default_config_passwords_store);
  return el("p", [first, kept ? t("It is stored encrypted in this app (setting “Store passwords of default configurations”).")
    : t("This app does not store it; storing can be turned on in Settings (“Store passwords of default configurations”)."), LOST()].join(" "), "hint");
}
/** Status strip of the dialogs (opened only while the status is known): icon, name, "Set" (yellow) or "Not set". */
const strip = dc => featureStrip("fileCog", TITLE(), dc.exists ? "warn" : "off", dc.exists ? t("Set") : t("Not set"));
// Same rule as the device passwords (Gen2+): 1 to PASSWORD_MAX characters, checked again by the server
const passwordInput = () => input("password", {autocomplete: "new-password", maxLength: PASSWORD_MAX, spellcheck: false});
/** Row "Password: Stored in this app · used automatically" with the button that shows the
 *  password field instead (a stored password the device refuses can be overridden). */
function storedRow(typeInstead) {
  const b = el("button", t("Enter the password instead"), "small"); b.type = "button"; b.onclick = typeInstead;
  return [valueList([[t("Password"), STORED()]]), b];
}
/** Dialog "Default configuration" of a device: status, what it is, the device and its space,
 *  then "Set the current setup as default" (new password twice) or "Replace with the current
 *  setup" (its password, or the stored one), the yellow warning, the required tick and "Remove …"
 *  on the left while one is set. why: the reason it is not possible now (a message instead).
 *  A device that cannot keep one, or whose status is not known (not read yet: setting and
 *  replacing differ), gets only a message.
 *  typed: the password field is shown although one is stored. */
export function openDefaultConfig(d, why, typed = false) {
  if (why) { message(TITLE(), why, "warning", "fileCog"); return; }
  const dc = configOf(d), set = dc.exists === true, stored = set && !!dc.password_stored && !typed;
  if (dc.supported === false) { message(TITLE(), serverText("This Shelly cannot keep a default configuration"), "warning", "fileCog"); return; }
  if (!set && dc.exists !== false) {
    message(TITLE(), t("The status of the default configuration is not known yet – check first"), "info", "fileCog"); return;
  }
  const pw = passwordInput(), again = passwordInput(), {line, show} = formError();
  const password = stored ? [...storedRow(() => openDefaultConfig(d, null, true)), el("p", LOST(), "hint")]
    : set ? [field(t("Password of the default configuration"), pw), passwordHint(t("The password chosen when the default configuration was set."))]
      : [field(t("New password for the default configuration"), pw), field(t("Repeat the password"), again),
        passwordHint(t("Needed later to replace or remove the default configuration."))];
  const [ack, ackLabel] = checkbox(t("I understand that the device restarts now and that a factory reset no longer empties it"));
  const go = async () => {
    const wrong = !stored && newPasswordError(pw.value, set ? pw.value : again.value);
    if (wrong) { show(wrong); return; }
    try {
      await api(`${devUrl(d)}/default-config`, {confirm: true, acknowledged: true, client: CLIENT, ...(stored ? {} : {password: pw.value})});
    } catch (e) { show(e.message); return; }
    openProgress(d.name);
  };
  const buttons = [{text: t("Cancel"), cancel: true}, {text: set ? t("Replace") : t("Set as default"), kind: "primary", action: go}];
  if (set) buttons.unshift({text: t("Remove …"), action: () => openRemove(d, typed)});
  modal(TITLE(), [strip(dc),
    el("p", t("A default configuration is a copy of the complete setup, kept on the Shelly itself. A factory reset then restores that setup instead of emptying the device."), "hint"),
    section(t("Device"), valueList([[t("Device"), d.name], [TITLE(), setText(dc)],
      [t("Space on the device"), dc.max_size ? t("up to {size}", {size: fmtSize(dc.max_size)}) : null],
      [t("Reported by the device"), dc.error]])),
    section(set ? t("Replace with the current setup") : t("Set the current setup as default"),
      el("p", t("The device stores its whole setup as it is right now: settings, Wi-Fi with its password, scripts, schedules and actions. Single settings cannot be chosen."), "hint"),
      ...password),
    warnBox([t("The device restarts now; its outputs follow the power-on action."),
      t("After a factory reset the device comes back with this setup, including the Wi-Fi access data. Remove the default configuration before you pass the device on.")]),
    ackLabel, line], buttons, "fileCog");
  if (set) $("dlg-btns").firstChild.classList.add("dlg-left");
  gateButton(() => ack.checked && (stored || (pw.value.length > 0 && (set || again.value.length > 0))), ack, pw, again);
}
// Steps of setting a default configuration as the server reports them (default_config_job.step)
const STEPS = ["request", "restart"];
/** Progress and result of setting a default configuration of the device name: requested,
 *  restart (waiting for the device), confirmed by the device. Closing the result forgets it
 *  on the server; closing earlier leaves the job running (showDefaultConfigResult). */
function openProgress(name) {
  const list = el("ul", null, "prechk"), head = box("div", null, el("p", name, "hint"), list);
  head.setAttribute("role", "status");
  const close = async () => { await api("api/default-config/clear", {}).catch(() => {}); closeModal(); };
  modal(TITLE(), [head], [{text: t("Close"), cancel: true, action: close}], "fileCog");
  follow(head, s => {
    const job = s.default_config_job;
    if (!job) { closeModal(); return true; }
    const at = job.finished && job.ok ? STEPS.length : Math.max(0, STEPS.indexOf(job.step));
    const failed = job.finished && !job.ok;
    const state = i => i < at ? "ok" : i === at ? (failed ? "err" : "run") : "wait";
    list.replaceChildren(
      checkLine(state(0), t("Requested from the device"), at > 0 ? t("Password accepted, the setup fits") : null),
      checkLine(state(1), t("Restart"), at > 1 ? t("Back after {n} s", {n: job.back_s}) : at === 1 && !failed ? t("Waiting for the device …") : null),
      checkLine(at > 1 ? "ok" : "wait", t("Default configuration stored"),
        at > 1 && job.created ? t("Confirmed by the device: set on {time}", {time: fmt(job.created)}) : null));
    if (!job.finished) return false;
    modal(TITLE(), result(job, list), [{text: t("Close"), cancel: true, action: close}], "fileCog");
    return true;
  });
}
/** A finished setting whose result was not shown yet (its dialog was closed while it ran,
 *  or the page loaded anew): the result opens once no other dialog is open – only in the
 *  browser that started it (CLIENT); other browsers show nothing. */
export function showDefaultConfigResult(s) {
  const job = s.default_config_job;
  if (job && job.finished && job.client === CLIENT && !modalOpen()) openProgress(job.device);
}
/** Content of the finished dialog: success with the steps and where the password is; the
 *  device's numbers when the setup does not fit; else the error (failed from the restart on:
 *  the server checks the device again after a short wait). */
function result(job, list) {
  if (job.ok) {
    const done = job.replace ? t("{name}: default configuration replaced. A factory reset restores today's setup.", {name: job.device})
      : t("{name} now has a default configuration. A factory reset restores today's setup.", {name: job.device});
    return [messageBody(done, "success"), list,
      job.store_error ? warnBox([t("The password could not be stored in this app – keep it in a safe place."), serverText(job.store_error)]) :
        el("p", job.stored ? t("The password is stored encrypted in this app and used automatically.")
          : t("Keep the password in a safe place: this app does not store it."), "hint")];
  }
  if (job.too_big && job.too_big.needed && job.too_big.limit) {
    return [messageBody(t("Not enough space on the device: the setup needs {needed}, the default configuration may take up to {limit}.",
      {needed: fmtSize(job.too_big.needed), limit: fmtSize(job.too_big.limit)}), "error"),
    el("p", t("Nothing was changed and the device was not restarted. Scripts usually take the most space: remove what is not needed and try again."), "hint")];
  }
  const early = job.step !== "restart";
  return [messageBody(job.error ? serverText(job.error) : t("The default configuration was not set."), "error"), list,
    el("p", early ? t("Nothing was changed and the device was not restarted.")
      : t("The device is checked again in 10 seconds; its status then shows whether the default configuration was stored."), "hint")];
}
/** "Remove default configuration?": no restart; its password (or the stored one; typed: the
 *  field although one is stored) and the red "Remove". The device keeps running as it is; the
 *  next factory reset empties it again. */
function openRemove(d, typed = false) {
  const dc = configOf(d), stored = !!dc.password_stored && !typed, pw = passwordInput(), {line, show} = formError();
  const title = t("Remove default configuration?");
  confirmDialog({title, icon: "fileCog", button: t("Remove"), back: () => openDefaultConfig(d, null, typed),
    content: [strip(dc), el("p", t("{name} keeps running as it is, no restart. After the next factory reset the device is empty again.", {name: d.name})),
      ...(stored ? storedRow(() => openRemove(d, true)) : [field(t("Password of the default configuration"), pw)]), el("p", LOST(), "hint"), line],
    action: async () => {
      try {
        await api(`${devUrl(d)}/default-config/remove`, {confirm: true, ...(stored ? {} : {password: pw.value})});
      } catch (e) { show(e.message); return; }
      message(TITLE(), t("{name} no longer has a default configuration. After the next factory reset the device is empty again.", {name: d.name}),
        "success", "fileCog");
    }});
  if (!stored) gateButton(() => pw.value.length > 0, pw);
}

// ---------------------------------------------------------------- "Set default config": several devices
// Kind of a run that sets default configurations (backup_job.kind, type of api/backups/run)
export const RUN_KIND = "default_config";
// Title of the dialog of several devices, its progress and its result (also the button of the tab)
const RUN_TITLE = () => t("Set default config");
// What the dialog of several devices does (its intro)
const RUN_INTRO = () => t(
  "Each Shelly keeps a copy of its whole setup on itself; a factory reset then restores that setup instead of emptying the device. Nothing is stored in this app. Every device restarts once. Needs firmware 2.2.0 or later.",
);
/** True for a version from firmware 2.2.0 on, the first one with default configurations. */
const hasFirmware = version => { const [major, minor] = String(version || "").split(".").map(Number); return major > 2 || (major === 2 && minor >= 2); };
/** Why a device cannot get a default configuration in a run of "Set default config" now, or null
 *  when it can (the order of the server's checks): Gen 1, no such function (firmware too old, or
 *  not offered by the device: battery devices and models without it), status not read,
 *  work on the device, or one is set whose password this app does not keep. */
function runOff(d) {
  const dc = configOf(d);
  if (d.gen === 1) return t("not on Gen 1");
  if (dc.supported === false) return d.battery === true || hasFirmware(d.version) ? t("not supported by this device") : t("needs firmware 2.2.0 or later");
  if (dc.supported !== true || typeof dc.exists !== "boolean") return t("status unknown – check first");
  if (d.default_config_blocker) return t("busy or not reachable – try again later");
  if (dc.exists && !dc.password_stored) return t("set – its password is not stored in this app; replace it in the dialog of the device");
  return null;
}
/** Second line of a device in the tick list: its generation and, while known, whether it keeps a default configuration. */
function runSub(d) {
  const dc = configOf(d), gen = d.gen || "?";
  if (dc.supported !== true || typeof dc.exists !== "boolean") return `Gen ${gen}`;
  return dc.exists ? t("Gen {gen} · default configuration set", {gen}) : t("Gen {gen} · no default configuration", {gen});
}
/** Devices of the dialog "Set default config" (devs: the
 *  listed devices, sorted): a tick list like the device passwords – "All devices without a
 *  default configuration (n of total)", the devices that fit (without one: ticked, "→ set
 *  default configuration"; with one and its stored password: not ticked, "set on <time> –
 *  tick to replace it", ticked "→ replace with the current setup"), then "n not possible"
 *  collapsed with the reason per device. Below it (extra) the section "Password" (new
 *  password twice, only while a device without a default configuration is ticked), the
 *  yellow box, the required tick and the error line. Returns {list, extra, inputs (to watch
 *  for the action button), count() (ticked devices),
 *  ready() (tick given, passwords typed where needed), start() (checks the entries and
 *  starts the run; false: refused, the error stays in the dialog)}. */
function defaultConfigChoice(devs) {
  const fit = devs.filter(d => !runOff(d)), unfit = devs.filter(d => runOff(d));
  const fresh = fit.filter(d => configOf(d).exists === false);
  const rows = fit.map(d => {
    const set = configOf(d).exists === true, cb = input("checkbox", {checked: !set}), step = el("span");
    // Right of the name: what happens to a ticked device; an unticked one with a default configuration says how to replace it
    const sync = () => {
      step.className = cb.checked ? "bulk-step" : "sub";
      step.textContent = cb.checked ? (set ? t("→ replace with the current setup") : t("→ set default configuration"))
        : set ? t("set on {time} – tick to replace it", {time: configOf(d).created ? fmt(configOf(d).created) : "–"}) : "";
    };
    sync();
    const node = box("div", "bulk-row", box("label", "check", cb, box("span", "bulk-dev", el("span", d.name || "?", "name"),
      el("span", runSub(d), "sub"))), step);
    return {d, cb, set, sync, node};
  });
  const offRow = d => box("div", "bulk-row off", box("label", "check", input("checkbox", {disabled: true}),
    box("span", "bulk-dev", el("span", d.name || "?", "name"), el("span", runSub(d), "sub"))), el("span", runOff(d), "sub"));
  const freshRows = rows.filter(r => !r.set);
  const all = input("checkbox", {checked: freshRows.length > 0, disabled: !freshRows.length});
  all.onchange = () => { for (const r of freshRows) { r.cb.checked = all.checked; r.sync(); } };
  for (const r of rows) r.cb.addEventListener("change", () => { r.sync(); all.checked = freshRows.length > 0 && freshRows.every(x => x.cb.checked); });
  const rest = el("details", null, "bulk-off");
  rest.append(el("summary", tn(unfit.length, "1 not possible", "{n} not possible")), ...unfit.map(offRow));
  const list = box("div", "bulk-list", box("label", "check bulk-all", all, " " + t("All devices without a default configuration ({n} of {total})",
    {n: fresh.length, total: devs.length})), ...rows.map(r => r.node), unfit.length ? rest : null);
  if (!devs.length) list.replaceChildren(el("p", t("No devices yet – they are found by the check."), "hint"));
  const ticked = () => rows.filter(r => r.cb.checked);
  const typed = () => ticked().some(r => !r.set);
  // The password: once for every ticked device without a default configuration (twice to rule out a typing error)
  const pw = passwordInput(), again = passwordInput(), {line, show: showError} = formError();
  const kept = !!(ui.state && ui.state.default_config_passwords_store);
  const password = section(t("Password"), field(t("New password for the default configurations"), pw), field(t("Repeat the password"), again),
    el("p", [t("Every ticked device without a default configuration gets this password; it is needed later to replace or remove it."),
      kept ? t("It is stored encrypted in this app (setting “Store passwords of default configurations”). Devices that are replaced use their stored password.")
        : t("This app does not store it; storing can be turned on in Settings (“Store passwords of default configurations”)."), LOST()].join(" "), "hint"));
  const note = warnBox([t("The devices restart one after the other; their outputs follow the power-on action."),
    t(
      "After a factory reset a device comes back with this setup, including the Wi-Fi access data. Remove the default configuration before you pass a device on.",
    )]);
  const [ack, ackLabel] = checkbox(t("I understand that the devices restart now and that a factory reset no longer empties them"));
  const extra = [password, note, ackLabel, line];
  const syncPassword = () => { password.hidden = !typed(); };
  list.addEventListener("change", syncPassword); syncPassword();
  const start = async () => {
    const ids = ticked().map(r => r.d.id), needed = typed();
    const wrong = needed && newPasswordError(pw.value, again.value);
    if (wrong) { showError(wrong); return false; }
    try {
      await api("api/backups/run", {devices: ids, type: RUN_KIND, acknowledged: true, ...(needed ? {password: pw.value} : {})});
    } catch (e) { showError(e.message); return false; }
    return true;
  };
  return {list, extra, inputs: [list, pw, again, ack], count: () => ticked().length,
    ready: () => ack.checked && (!typed() || (pw.value.length > 0 && again.value.length > 0)), start};
}
/** Dialog "Set default config" of the tab "Backups & Config" (title icon file-cog): what a default
 *  configuration is, the tick list of defaultConfigChoice with its password, yellow box and required
 *  tick, Cancel and the blue "Set on n devices" (enabled once a device is ticked and the entries are
 *  complete); it starts the run and shows its progress (openDefaultRun). back: where the result returns to. */
export function openSetDefaultConfig(back) {
  const devs = ((ui.state && ui.state.devices) || []).filter(d => !d.removed).sort((a, b) => collator.compare(String(a.name), String(b.name)));
  const config = defaultConfigChoice(devs);
  modal(RUN_TITLE(), [
    el("p", RUN_INTRO(), "hint"), section(t("Devices"), config.list), ...config.extra],
  [{text: t("Cancel")}, {text: "", kind: "primary", action: async () => { if (await config.start()) openDefaultRun(back); }}], "fileCog");
  const go = gateButton(() => config.count() > 0 && config.ready(), ...config.inputs);
  const sync = () => { go.textContent = tn(config.count(), "Set on {n} device", "Set on {n} devices"); };
  config.list.addEventListener("change", sync); sync();
}
/** Text of a device whose default configuration was not set: the device's numbers when the
 *  setup does not fit, else the server's reason. */
function notSet(r) {
  const big = r.too_big && r.too_big.needed && r.too_big.limit
    ? `${t("Not enough space on the device: the setup needs {needed}, the default configuration may take up to {limit}.",
      {needed: fmtSize(r.too_big.needed), limit: fmtSize(r.too_big.limit)})} ${t("Nothing was changed and the device was not restarted.")}` : null;
  return t("Not set – {error}", {error: big || serverText(r.detail || "–")});
}
/** True for a device that got a default configuration in the run while its new password could not be stored (detail: the error). */
const notStored = r => (r.result === "set" || r.result === "replaced") && !!r.detail;
/** One device of the run as a line of the list: set, replaced (green; yellow with the error when its
 *  password could not be stored), skipped (yellow, its reason) or not set (red). */
function runLine(r) {
  if (notStored(r)) {
    return checkLine("warn", r.device, `${t("The password could not be stored in this app – keep it in a safe place.")} ${serverText(r.detail)}`);
  }
  if (r.result === "set") return checkLine("ok", r.device, t("Default configuration set · confirmed by the device"));
  if (r.result === "replaced") return checkLine("ok", r.device, t("Replaced with the current setup · confirmed by the device"));
  if (r.result === "skipped") return checkLine("warn", r.device, t("Skipped: {reason}", {reason: serverText(r.detail || "–")}));
  return checkLine("err", r.device, notSet(r));
}
/** Lines of the run in the chosen order: the devices done so far, then (while it runs) the
 *  device at work with its step (spinner); devices still waiting are not listed. */
function runLines(job) {
  const done = new Map((job.results || []).map(r => [r.id, r])), lines = [];
  for (const d of job.devices || []) {
    const r = done.get(d.id), step = job.steps && job.steps[d.id];
    if (r) { lines.push(runLine(r)); done.delete(d.id); }
    else if (step && !job.finished) {
      lines.push(checkLine("run", d.name, step === "restart" ? t("Restart – waiting for the device …") : t("Requested from the device")));
    }
  }
  return [...lines, ...[...done.values()].map(runLine)];
}
/** Devices of a finished run that now keep a default configuration, and how many of them were replaced. */
function runCounts(job) {
  const results = job.results || [];
  return {done: results.filter(r => r.result === "set" || r.result === "replaced").length, k: results.filter(r => r.result === "replaced").length};
}
/** "n of m devices now have a default configuration of today's setup (k replaced)." of a finished run (also the bar of the tab). */
export function runSummary(job) {
  const {done, k} = runCounts(job);
  return tn(job.total, "{done} of {n} device now has a default configuration of today's setup ({k} replaced).",
    "{done} of {n} devices now have a default configuration of today's setup ({k} replaced).", {done, k});
}
/** Running text of the run ("Setting default configurations … x of n devices"; also the bar of the tab). */
export const runProgress = job => t("Setting default configurations … {x} of {n} devices", {x: job.done, n: job.total});
/** Progress of a run of default configurations (dialog "Set default config"): bar with "x of n
 *  devices", the devices done so far and the one at work with its step; it can be closed, the
 *  run goes on. Then the result: the count, one line per device, where the new password is
 *  and what a factory reset now does. Closing the result forgets the run on the server; back:
 *  where the dialog returns to then. */
export function openDefaultRun(back) {
  const title = RUN_TITLE(), status = el("span"), bar = el("progress"), list = el("ul", null, "prechk");
  const head = box("div", "progress bk-progress", el("span", null, "spinner"), status, bar);
  head.setAttribute("role", "status");
  modal(title, [head, section(t("Result"), list),
    el("p", t("One device after the other; each restarts once. You can close this dialog, the work goes on."), "hint")],
  [{text: t("Close"), cancel: true}], "fileCog");
  follow(head, s => {
    const job = s.backup_job;
    if (!job || job.kind !== RUN_KIND) { closeModal(); return true; }
    const lines = runLines(job);
    if (!job.finished) {
      list.replaceChildren(...lines); list.parentNode.hidden = !lines.length;
      status.textContent = runProgress(job); bar.max = job.total; bar.value = job.done;
      return false;
    }
    const results = job.results || [], {done} = runCounts(job);
    // Where the new password is; none when it could not be stored for a device (its line says so)
    const typed = results.some(r => r.result === "set") && !results.some(notStored);
    const close = async () => { await api("api/backups/run/clear", {}).catch(() => {}); await back(); };
    modal(title, [messageBody(runSummary(job), done === job.total ? "success" : done ? "warning" : "error"),
      section(t("Result"), box("ul", "prechk", ...lines)),
      typed ? el("p", job.password_stored ? t("The new password is stored encrypted in this app and used automatically.")
        : t("Keep the password in a safe place: this app does not store it."), "hint") : null,
      done ? el("p", t("A factory reset restores today's setup on these devices. Remove the default configuration before you pass a device on."),
        "hint") : null]
      .filter(Boolean), [{text: t("Close"), kind: "primary", cancel: true, action: close}], "fileCog");
    return true;
  });
}
