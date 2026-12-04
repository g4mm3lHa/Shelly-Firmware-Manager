// Default configuration of a device: the "Default config" marker next to the status, its
// line in the device details, and the dialogs to set, replace and remove it (while the
// option "Manage default configurations" is on). The password goes to the server only in
// the request of a dialog; no answer and no state carries it.
import {
  $, api, attachTip, box, checkLine, checkbox, closeModal, confirmDialog, devUrl, el, field, fmt, fmtSize, formError, gateButton, input,
  loadLocal, message, messageBody, modal, modalOpen, saveLocal, section, t, ui, valueList, warnBox,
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
// Password lost: what the Shelly itself offers (the button held for 30 seconds)
const LOST = () => t("Password lost: only holding the button on the device itself for 30 seconds removes the default configuration – it returns the device to its true factory settings.");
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
 *  While the status is not known (not read yet) only a message: setting and replacing differ.
 *  typed: the password field is shown although one is stored. */
export function openDefaultConfig(d, why, typed = false) {
  if (why) { message(TITLE(), why, "warning", "fileCog"); return; }
  const dc = configOf(d), set = dc.exists === true, stored = set && !!dc.password_stored && !typed;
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
