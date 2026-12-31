// Dialogs for the settings of a single Shelly: name, NTP, power-on action, eco mode, switches,
// websocket debug log, password, restart; passwords of several devices in one step; one setting
// (or HTTPS certificates) on multiple devices in one step.
import {
  api, box, bulkResults, checkbox, closeModal, collator, confirmDialog, devUrl, el, externalLink, field, formError, gateButton, guarded, icon, input,
  message, messageBody, modal, radio, readFirst, reading, section, selectList, t, table, tn, toast, ui, valueList, warnBox, webUrl,
} from "./core.js";
import {load} from "./main.js";
import {blockerText} from "./devices.js";
import {openCertificateRun} from "./certificates.js";
import {serverText} from "./server-texts.js";

// ---------------------------------------------------------------- Device settings
// Flow: read live values from the Shelly -> input -> (Shelly name: confirmation
// old -> new) -> send. NTP and AOP are saved directly; the dialog only stays open
// for errors, "nothing changed" or a restart notice.
const FIELDS = {name: {label: t("Shelly name"), prop: "shelly_name"}, ntp: {label: t("NTP server"), prop: "ntp"}};
// Values the Shelly reports, in English in every language as on the device itself (not
// translated); Gen1 values (last, switch) carry the names of the Gen1 web interface
const AOP_LABELS = {off: "Off", on: "On", restore_last: "Restore last state", last: "Restore last mode",
  match_input: "Match input", switch: "Switch", toggle: "Toggle"};
export const aopLabel = v => AOP_LABELS[v] || v || "–";
// Green values: the output restores its last state or follows its input (Gen1 "switch")
const AOP_GOOD = ["restore_last", "last", "match_input", "switch"];
/** Colour of the power-on action: green if every output has a green value, else yellow. */
export const aopTone = outputs => outputs.every(o => AOP_GOOD.includes(o.aop)) ? "good" : "warn";
/** Current power-on action of all outputs as one short text ("Mixed" if they differ). */
export function aopSummary(outputs) {
  const values = [...new Set(outputs.map(o => aopLabel(o.aop)))];
  return values.length === 1 ? values[0] : t("Mixed");
}

/** Status strip under the title of the popups opened by an action icon: the icon in a
 *  tinted circle (colour of the action column), the feature name and the state pill.
 *  tone: good | alert | warn | off | unknown | neutral; pill: state text or null. */
export function featureStrip(iconName, label, tone, pill) {
  const circle = box("span", "fs-icon", icon(iconName));
  return box("div", `fstrip t-${tone}`, circle, el("span", label, "fs-name"), pill ? el("span", pill, "pill fs-pill") : null);
}
/** Strip of an on/off switch; onTone = colour while it is on (action column colours). */
const switchStrip = (iconName, label, on, onTone) => featureStrip(iconName, label, on ? onTone : "off", on ? t("On") : t("Off"));
/** Small button in the content of a single-device popup that opens "Device settings" for multiple devices
 *  (open: with the setting and the target value preset); the button row of the popup stays as it is. */
function multiEntry(text, open) {
  const b = el("button", text, "small ds-multi"); b.type = "button"; b.onclick = open;
  return box("div", "ds-multi-row", b);
}

const READING = t("Reading current values from the Shelly …");
/** Read the live values of a setting (name, ntp, aop, eco, ble, cloud, debug_ws, ap), then continue
 *  with next(live); errors are shown. live may lack values that belong to another setting only. */
async function withLive(d, title, setting, next) {
  const live = await readFirst(title, READING, () => api(`${devUrl(d)}/settings/refresh`, {setting}));
  if (live) next(live);
}
/** Send changes (the name with confirm: true, see editValue); quiet = close the dialog on success unless a restart is required.
 *  error: the formError of the form the changes come from (the error stays there). */
async function saveSettings(d, title, changes, quiet, error) {
  try {
    const r = await api(`${devUrl(d)}/settings`, changes);
    if (r.verified === false) {   // written, but the read-back failed: state unknown
      message(title, t("Sent to the Shelly, but the new value could not be read back – please check the device."), "warning"); return;
    }
    if (r.not_applied?.length) {  // accepted, but the read-back shows another value
      message(title, t("The Shelly accepted the request but did not apply: {settings}. The value read back is shown.", {settings: r.not_applied.join(", ")}), "warning"); return;
    }
    if (r.restart_required) { restartOffer(d, title); return; }
    if (quiet) { closeModal(); return; }
    message(title, t("Saved and read back from the Shelly."), "success");
  } catch (e) { if (error) error.show(e.message); else message(title, e.message, "error"); }
}
/** Success message of a change the Shelly applies only after a restart, with the button
 *  "Restart now" (red as every restart; not logged): it closes and the row shows the restart. */
function restartOffer(d, title) {
  modal(title, [messageBody(t("Saved. The Shelly reports that a restart is required to apply the change."), "success"),
    el("p", t("The device will be unavailable for a few seconds."), "hint")],
  [{text: t("Close")}, {text: t("Restart now"), kind: "danger", action: () => guarded(title, undefined, async () => {
    await api(`${devUrl(d)}/restart`, {confirm: true}); closeModal(); load(true);
  })}]);
}
/** Edit the Shelly name (with old -> new confirmation) or the NTP server. */
export function editValue(d, key) {
  const {label, prop} = FIELDS[key], title = `${label} – ${d.name}`;
  withLive(d, title, key, live => {
    const value = input("text", {value: live[prop] || "", maxLength: key === "name" ? 64 : 260});
    const old = live[prop] || "", error = formError();
    // NTP: the same server on multiple devices (the typed value is preset there)
    const multi = key === "ntp" ? multiEntry(t("Set on multiple devices"), () => bulkSettings("ntp", value.value.trim())) : null;
    modal(title, [field(label, value), multi, error.line].filter(Boolean),
      [{text: t("Cancel")}, {text: key === "name" ? t("Continue") : t("Save"), kind: "primary", action: () => {
      const typed = value.value.trim();
      if (typed === old) { message(title, t("Nothing changed.")); return; }
      if (key !== "name") { saveSettings(d, title, {[key]: typed}, true, error); return; }
      modal(title, [el("p", t("Write this change to {name}?", {name: d.name})), valueList([[t("Current"), old || "–"], [t("New"), typed || "–"]])],
        [{text: t("Cancel")}, {text: t("Apply"), kind: "danger", action: () => saveSettings(d, title, {name: typed, confirm: true}, false)}]);
    }}]);
    value.focus();
  });
}
/** Power-on action of all outputs. */
export function editAop(d) {
  const title = `${t("Power-on action")} – ${d.name}`;
  withLive(d, title, "aop", live => {
    if (!live.outputs.length) { message(title, t("This device has no outputs with a power-on action.")); return; }
    const selects = live.outputs.map(o => {
      const sel = selectList(o.options.map(v => [v, aopLabel(v)]), o.aop); sel.setAttribute("aria-label", o.name);
      return [o, sel];
    });
    const rows = selects.map(([o, sel]) => box("tr", null, el("td", o.name === o.key ? o.key : `${o.name} (${o.key})`), box("td", null, sel)));
    const strip = featureStrip("aop", t("Power-on action"), aopTone(live.outputs), aopSummary(live.outputs)), error = formError();
    modal(title, [strip, table("aop-table", [t("Output"), t("Action on power on")], rows), error.line],
      [{text: t("Cancel")}, {text: t("Save"), kind: "primary", action: () => {
      const changed = selects.filter(([o, sel]) => sel.value !== o.aop);
      if (!changed.length) { message(title, t("Nothing changed.")); return; }
      saveSettings(d, title, {aop: Object.fromEntries(changed.map(([o, sel]) => [o.key, sel.value]))}, true, error);
    }}]);
  });
}
// Bluetooth while Home Assistant runs its proxy script on the Shelly: Home Assistant turns
// Bluetooth on again unless its scanner mode is disabled in the Shelly integration
const BLE_PROXY = t("Home Assistant uses this Shelly as a Bluetooth proxy (its script “aioshelly_ble_integration” is running).") + " " +
  t("If you turn Bluetooth off here, Home Assistant turns it on again. To switch it off for good, first set “Bluetooth scanner mode” to “Disabled” in the options of this device in the Shelly integration.");
const CLOUD_TEXT = t("Only the cloud switch is changed. With the cloud off, the Shelly app and other Shelly cloud services no longer reach this device from outside your network. Home Assistant and this app keep working locally.");
// Websocket debug log (Gen2+): the device streams its debug log over a websocket,
// shown live on the Diagnostics page of its web UI. Below firmware 1.0.0 the stream
// is not protected by the device password (Shelly API documentation).
const DEBUG_TEXT = t("The Shelly streams its debug log over a websocket; the Diagnostics page of the Shelly web UI shows it live. Turn it off afterwards: the log may contain network and configuration details, and streaming uses device resources.");
const DEBUG_UNPROTECTED = t("Firmware below 1.0.0: the debug stream is not protected by the device password.");
/** Major version below 1 ("0.14.1") – the unprotected debug stream. */
const belowOne = v => /^0\./.test(String(v || ""));
/** On/off switches of a device, by the key of the setting: label, icon, colour while on (action column colours), the
 *  text when the device does not report the switch, and extra(live, d): the content below the status strip. */
const SWITCHES = {
  eco: {label: t("Eco mode"), icon: "eco", onTone: "good", missing: t("This device does not report an eco mode."),
    extra: () => [el("p", t("The Shelly may restart to apply the change."), "hint")]},
  // Bluetooth: only the on/off switch, no further configuration
  ble: {label: t("Bluetooth"), icon: "ble", onTone: "good", missing: t("This device does not offer a Bluetooth switch."),
    extra: live => [el("p", t("Only the global Bluetooth switch is changed."), "hint"),
      live.ble === true && live.ble_proxy ? el("div", BLE_PROXY, "warnbox") : null]},
  // Shelly cloud: yellow while on, with its connection
  cloud: {label: t("Cloud"), icon: "cloud", onTone: "warn", missing: t("This device does not offer a cloud switch."),
    extra: live => [valueList([[t("Connection"),
      live.cloud ? (live.cloud_connected ? t("Connected to the Shelly cloud") : t("Not connected at the moment")) : null]]),
      el("p", CLOUD_TEXT, "hint")]},
  // Websocket debug log: the Diagnostics page of the device web UI (Gen2+: /#/diagnostics) in a new tab
  debug_ws: {label: t("Websocket debug log"), icon: "bug", onTone: "warn", missing: t("This device does not offer a websocket debug log."),
    extra: (live, d) => [el("p", DEBUG_TEXT, "hint"),
      webUrl(d) ? box("p", null, externalLink(t("Open Diagnostics in the Shelly web UI ↗"), webUrl(d) + "#/diagnostics")) : null,
      belowOne(d.version) ? el("div", DEBUG_UNPROTECTED, "warnbox") : null]},
};
/** Turn a switch of SWITCHES on or off: status strip, its texts, one confirmation; the button names the action
 *  ("Turn on" / "Turn off"). */
export function editSwitch(d, key) {
  const {label, icon: iconName, onTone, missing, extra} = SWITCHES[key], title = `${label} – ${d.name}`;
  withLive(d, title, key, live => {
    if (typeof live[key] !== "boolean") { message(title, missing); return; }
    const target = !live[key];
    // The same change on multiple devices: the value the main button would set is preset there
    const multi = multiEntry(target ? t("Turn on on multiple devices") : t("Turn off on multiple devices"), () => bulkSettings(key, target));
    modal(title, [switchStrip(iconName, label, live[key], onTone), ...extra(live, d), multi].filter(Boolean),
      [{text: t("Cancel")}, {text: target ? t("Turn on") : t("Turn off"), kind: "primary", action: () => saveSettings(d, title, {[key]: target}, true)}]);
  });
}
// Access point form (Gen2+): on/off, network name, protection and range extender in one
// step. The password goes to the Shelly only (never stored or logged by the app); the
// Shelly decides whether it accepts it, its refusal (also of an open access point once
// a password was set) stays in the form with the inputs.
const AP_OPEN_WARNING = t("Anyone within Wi-Fi range can connect to this Shelly and – without a device password – change its settings.");
// Length of an access point password the Shelly accepts (it refuses others with -113)
const AP_PASSWORD_MIN = 8, AP_PASSWORD_MAX = 63;
// WPA2: printable ASCII only (no umlauts or accents), as the server checks it
const AP_PASSWORD_BAD = /[^\x20-\x7e]/u;
/** First character of the password the Shelly cannot use (an invisible one – control,
 *  format, separator – as "?", as the server names it), or null. */
const apPasswordBad = text => { const m = AP_PASSWORD_BAD.exec(text); return m ? (/[\p{C}\p{Z}]/u.test(m[0]) ? "?" : m[0]) : null; };
/** A password of that length in printable ASCII characters. */
const apPasswordFits = text => !apPasswordBad(text) && text.length >= AP_PASSWORD_MIN && text.length <= AP_PASSWORD_MAX;
/** State pill of the access point strip: off, on and open, on with a password. */
const apPill = (on, open) => !on ? t("Off") : open === true ? t("On · open") : open === false ? t("On · password") : t("On");
export function editAccessPoint(d) {
  const label = t("Access point"), title = `${label} – ${d.name}`;
  withLive(d, title, "ap", live => {
    const conf = live.ap_config;
    if (typeof live.ap !== "boolean" || !conf) { message(title, t("This device does not offer an access point switch.")); return; }
    const protectedNow = live.ap && conf.open === false, openNow = live.ap && conf.open === true, error = formError();
    // The tick shows the real state: off = unticked, the fields appear once ticked
    const [enable, enableLabel] = checkbox(t("Access point on"), live.ap);
    const ssid = input("text", {value: conf.ssid || "", maxLength: 29, autocomplete: "off", spellcheck: false});
    // Security: a running protected access point keeps its password unless changed; a
    // running open one shows "Open" chosen (the state of the device)
    const options = protectedNow ? [["keep", t("Keep the current password")], ["password", t("Set a new password")], ["open", t("Open – no password")]]
      : [["password", t("Protect with a password")], ["open", t("Open – no password")]];
    const radios = options.map(([value, text], i) => radio("ap-security", text, openNow ? value === "open" : i === 0, value));
    // Longer than the limit on purpose: a pasted password that is too long stays whole and
    // keeps Save disabled instead of being cut silently
    const password = input("password", {autocomplete: "new-password", maxLength: 128});
    // A character the Shelly cannot use is named below the field at once (Save stays disabled)
    const badChar = el("p", null, "bad"); badChar.hidden = true; badChar.setAttribute("role", "alert");
    password.addEventListener("input", () => {
      const bad = apPasswordBad(password.value);
      badChar.hidden = !bad; badChar.textContent = bad ? t("The password contains a character the Shelly cannot use: {char}", {char: bad}) : "";
    });
    const passwordBlock = box("div", "sub-block", field(t("Password"), password), badChar,
      el("p", t("{min} to {max} characters, letters without umlauts or accents, digits and common symbols only. Sent to the Shelly only – this app does not store it.", {min: AP_PASSWORD_MIN, max: AP_PASSWORD_MAX}), "hint"));
    const [accept, acceptLabel] = checkbox(t("I accept the risk of an open access point"));
    const openBlock = box("div", "sub-block", box("div", "warnbox danger", el("strong", t("Open access point.")), " " + AP_OPEN_WARNING), acceptLabel);
    const [extender, extenderLabel] = checkbox([t("Range extender"), el("span", t("other devices reach your network through this Shelly"), "sub")],
      conf.range_extender === true);
    const choice = () => radios.find(([r]) => r.checked)[0].value;
    const security = section(t("Security"), ...radios.flatMap(([r, l]) => r.value === "password" ? [l, passwordBlock] : r.value === "open" ? [l, openBlock] : [l]));
    const details = box("div", null, field(t("Network name (SSID)"), ssid),
      el("p", t("Empty = the default name (device ID). Up to 29 characters."), "hint"), security,
      conf.range_extender == null ? null : section(t("More options"), extenderLabel));
    const sync = () => {
      details.hidden = !enable.checked; passwordBlock.hidden = choice() !== "password"; openBlock.hidden = choice() !== "open";
    };
    for (const control of [enable, ...radios.map(([r]) => r)]) control.addEventListener("change", sync);
    sync();
    modal(title, [featureStrip("ap", label, live.ap ? "alert" : "off", apPill(live.ap, conf.open)),
      section(label, enableLabel), details,
      el("p", t("Only the access point is changed; the Wi-Fi connection to your network stays as it is."), "hint"),
      // On multiple devices the access point can only be turned off
      multiEntry(t("Turn off on multiple devices"), () => bulkSettings("ap", false)), error.line],
    [{text: t("Cancel")}, {text: t("Save"), kind: "primary", action: () => {
      const form = {enable: enable.checked};
      if (enable.checked) {
        form.security = choice();
        if (ssid.value.trim() !== (conf.ssid || "")) form.ssid = ssid.value.trim();
        if (form.security === "password") form.password = password.value;
        if (form.security === "open") form.accept_open = accept.checked;
        if (conf.range_extender != null && extender.checked !== conf.range_extender) form.range_extender = extender.checked;
      }
      // Unchanged: the same switch and, while on, the protection it has (kept, or open while open), name and extender
      const kept = form.security === "keep" || (openNow && form.security === "open");
      const same = enable.checked === live.ap && (!enable.checked || (kept && !("ssid" in form) && !("range_extender" in form)));
      if (same) { message(title, t("Nothing changed.")); return; }
      saveSettings(d, title, {ap_config: form}, true, error);
    }}]);
    // Save: a password of 8 to 63 printable ASCII characters, an open access point needs the accepted risk
    gateButton(() => !enable.checked || (choice() === "password" ? apPasswordFits(password.value) : choice() !== "open" || accept.checked),
      enable, password, accept, ...radios.map(([r]) => r));
  });
}
/** Restart: one confirmation (not logged); the row then shows the restart. */
export function restartDevice(d) {
  const title = `${t("Restart")} – ${d.name}`;
  confirmDialog({title, button: t("Restart"),
    content: [featureStrip("restart", t("Restart"), "neutral", null), el("p", t("The device will be unavailable for a few seconds."), "hint")],
    // The device row shows "Restarting …" until the Shelly answers again
    action: async () => { await api(`${devUrl(d)}/restart`, {confirm: true}); closeModal(); load(true); }});
}
// Device password. Storing existing access credentials (this app only) is clearly
// separated from changing the protection on the device. The password is
// write-only: the server never returns it; every mode is confirmed here and
// checked again by the server. Gen1 devices may use another user name than "admin": it is
// entered for store and enable (prefilled with the stored one); change keeps the stored name.
const PASSWORD_WARNING = t("Keep the password safe. If it is lost, access to the device may be locked. Recovery may require a factory reset; settings may be lost.");
const PASSWORD_MODES = {
  store: {label: t("Store existing password"), hint: t("The device is already protected: test the password and store it in this app. Nothing is changed on the device."), input: true},
  enable: {label: t("Enable protection"), hint: t("Sets a password on the device (user “admin”)."), input: true, repeat: true, risky: true},
  change: {label: t("Change password"), hint: t("Replaces the password on the device. The stored password is kept until the new one is verified."), input: true, repeat: true, risky: true},
  remove: {label: t("Remove protection"), hint: t("Removes the password from the device. The stored password is deleted only after the device confirms.")},
  forget: {label: t("Forget stored password"), hint: t("Deletes the password stored in this app only. The device stays as it is.")},
};
const PASSWORD_DONE = {store: t("Password tested and stored."), enable: t("Password protection enabled and verified."),
  change: t("Password changed and verified."), remove: t("Password protection removed."), forget: t("Stored password deleted from this app.")};
// Reminder after a change on the device: the Home Assistant Shelly integration needs it too
const PASSWORD_HA = {enable: t("Also enter the password for this device in the Home Assistant Shelly integration."),
  change: t("Also change the password for this device in the Home Assistant Shelly integration."),
  remove: t("Also remove the password for this device in the Home Assistant Shelly integration.")};
const HA_AFTER_SET = t("After setting it, also enter the password for this device in the Home Assistant Shelly integration.");
const NOT_STORED = t("Not stored in this app: the manager can no longer access this device (checks, installations, settings) until the password is stored.");
// Longest password of a device (Gen2+; Gen1: 50) – also the rule of default configurations; the server
// checks it again (credentials.validate_password: 1 to max characters, no control characters)
export const PASSWORD_MAX = 128;
const GEN1_PASSWORD_MAX = 50;
/** Error text of a new password typed twice, or null (device passwords and default configurations). */
export const newPasswordError = (password, again) => !password ? t("No password entered.") : password !== again ? t("The passwords do not match.") : null;
// Gen1 user name: 1–50 printable ASCII characters without space or colon (the server checks it again)
const USERNAME_RE = /^[\x21-\x39\x3b-\x7e]{1,50}$/;
const USERNAME_INVALID = t("The user name must have 1–50 characters: letters, digits and symbols without spaces or colons");
/** Text field of a Gen1 user name with its label. Returns [input, field]. */
function usernameField(label, value) {
  const control = input("text", {value, maxLength: 50, autocomplete: "username", spellcheck: false, autocapitalize: "off"});
  return [control, field(label, control)];
}
/** Modes that fit the reported protection state (unknown: all device modes). */
function passwordModes(d) {
  const p = d.auth_enabled, modes = [];
  if (p !== false) modes.push("store");
  if (p !== true) modes.push("enable");
  if (p !== false) modes.push("change", "remove");
  if (d.password_set) modes.push("forget");
  return modes;
}
/** Password dialog: the protection is read live from the Shelly first (the list may show
 *  the state of the last check). A device that does not answer keeps a stored password
 *  forgettable: the dialog then offers "forget" only, with the reason of the failed read. */
export async function editPassword(d) {
  const title = `${t("Device password")} – ${d.name}`;
  const open = reading(title, READING);
  let live;
  try { live = await api(`${devUrl(d)}/password/state`, {}); }
  catch (e) {
    if (!open()) return;
    if (d.password_set) passwordDialog({...d, auth_enabled: null}, title, e.message); else message(title, e.message, "error");
    return;
  }
  if (open()) passwordDialog({...d, auth_enabled: live.protected, password_set: live.password_set, username: live.username}, title);
}
/** The dialog with the protection read just before (d: the device with that state);
 *  unread: why the protection could not be read (then only "forget" is offered). */
function passwordDialog(d, title, unread) {
  const modes = unread ? ["forget"] : passwordModes(d);
  const [pw, pw2] = [0, 0].map(() => input("password", {autocomplete: "new-password", maxLength: d.gen === 1 ? GEN1_PASSWORD_MAX : PASSWORD_MAX}));
  const pwField = field("", pw), pw2Field = field(t("Repeat password"), pw2);
  // Gen1: the user name for store and enable (prefilled with the stored one, else admin)
  const [user, userField] = usernameField(t("Username"), d.username || "admin");
  const hint = el("p", null, "hint"), radios = el("div", null, "modes"), storage = el("div");
  // "Store in this app": only for enable/change, directly under the selected mode
  const [keep, keepLabel] = checkbox(t("Store in this app"), true, "sub-check");
  const storedText = d.gen === 1 ? t("Gen1: the password is stored in plain text in the app's private storage (needed for Basic Auth); 1–50 characters.") :
    t("Gen2+: only a SHA-256 hash bound to this device is stored.");
  // The chosen mode: only the radio group counts (the tick "Store in this app" sits inside it)
  const modeInput = () => radios.querySelector("input[name=pw-mode]:checked");
  const update = () => {
    const input = modeInput(), mode = input.value, m = PASSWORD_MODES[mode];
    hint.textContent = mode === "enable" && d.gen === 1 ? t("Sets a user name and a password on the device.") : m.hint;
    pwField.hidden = !m.input; pw2Field.hidden = !m.repeat;
    // The name field replaces the user in the label; change keeps the stored name
    const named = d.gen === 1 && (mode === "store" || mode === "enable");
    userField.hidden = !named;
    pwField.firstChild.textContent = named ? t("Password") : t("Password (user “{user}”)", {user: (d.gen === 1 && d.username) || "admin"});
    const choice = mode === "enable" || mode === "change";
    keepLabel.hidden = !choice;
    if (choice) input.parentElement.after(keepLabel);
    // Storage note: yellow (Gen2+ hash: one box with the password warning) or red box (Gen1
    // plain text, or not stored), then the yellow password warning
    if (!choice) storage.replaceChildren(el("p", storedText, "hint"), warnBox([PASSWORD_WARNING]));
    else if (keep.checked && d.gen !== 1) storage.replaceChildren(warnBox([`${storedText} ${HA_AFTER_SET}`, PASSWORD_WARNING]));
    else storage.replaceChildren(warnBox([`${keep.checked ? storedText : NOT_STORED} ${HA_AFTER_SET}`], true), warnBox([PASSWORD_WARNING]));
  };
  keep.onchange = update;
  modes.forEach((mode, i) => {
    const [r, label] = radio("pw-mode", PASSWORD_MODES[mode].label, i === 0, mode); r.onchange = update;
    radios.append(label);
  });
  // Colours of the lock icon: green = protected and stored, yellow = protected without
  // stored password, grey = not protected
  const tone = d.auth_enabled === true ? (d.password_set ? "good" : "warn") : d.auth_enabled === false ? "off" : "unknown";
  const error = formError();
  modal(title, [
    featureStrip("lock", t("Password protection"), tone, d.auth_enabled === true ? t("Protected") : d.auth_enabled === false ? t("Not protected") : t("Unknown")),
    valueList([[t("Stored in this app"), d.password_set ? t("yes") : t("no")]]),   // the protection state is in the strip
    unread ? warnBox([t("The protection could not be read ({error}): only the password stored in this app can be deleted.", {error: unread})]) : null,
    radios, hint, userField, pwField, pw2Field, storage, error.line].filter(Boolean),
  [{text: t("Cancel")}, {text: t("Continue"), kind: "primary", action: () => {
    const mode = modeInput().value, m = PASSWORD_MODES[mode], password = pw.value;
    const wrong = m.input && newPasswordError(password, m.repeat ? pw2.value : password);
    if (wrong) { error.show(wrong); return; }
    const username = userField.hidden ? undefined : user.value;
    if (username !== undefined && !USERNAME_RE.test(username)) { error.show(USERNAME_INVALID); return; }
    passwordConfirm(d, title, mode, m.input ? password : null, (mode !== "enable" && mode !== "change") || keep.checked, username);
  }}]);
  update();
}
/** Second step: explicit confirmation; enable/change additionally need the
 *  "stored securely" acknowledgment before the red button becomes active.
 *  keep = store the new password in this app (enable/change); username = the Gen1 user
 *  name of store/enable (undefined: not sent). */
function passwordConfirm(d, title, mode, password, keep, username) {
  const m = PASSWORD_MODES[mode], content = [el("p", t("{action} for {name}?", {action: m.label, name: d.name})), el("div", PASSWORD_WARNING, "warnbox")];
  const [ack, ackLabel] = checkbox(t("I have stored the password securely"));
  if (m.risky) content.push(ackLabel);
  confirmDialog({title, content, button: mode === "store" ? t("Test & store") : m.label, kind: mode === "forget" || mode === "store" ? "primary" : "danger",
    ack: m.risky ? ack : null, action: async () => {
      await api(`${devUrl(d)}/password`, {mode, password, confirm: true, acknowledged: m.risky ? ack.checked : false, keep, username});
      const done = keep ? PASSWORD_DONE[mode] : `${PASSWORD_DONE[mode]} ${t("It is not stored in this app.")}`;
      modal(title, [messageBody(done, "success"), PASSWORD_HA[mode] ? el("div", PASSWORD_HA[mode], "warnbox") : null].filter(Boolean));
    }});
}

// ---------------------------------------------------------------- Passwords of several devices
// One password for all selected devices; each device is still set, verified, stored and
// logged on its own (same server path as the single-device dialog). Only "store" and
// "set" – removing and forgetting stay in the single-device dialog. "set" enables the
// protection of unprotected devices and changes it on protected ones whose current
// password is stored; other devices are greyed out with the reason. While a Gen1 device is
// chosen an optional user name is offered for the Gen1 devices (Gen2+ always use "admin").
const BULK_TITLE = t("Device passwords");
const BULK_MODES = [["store", t("Store the existing device password in this app")], ["set", t("Set password (enable protection or change it)")]];
// What the action does on a device, as the server names it per device (bulk_step: action
// or the code why the device is skipped); the run checks it again per device
const BULK_ACTIONS = {store: () => t("test and store"), enable: () => t("enable protection"), change: () => t("change password")};
const BULK_SKIPS = {unknown_state: () => t("state unknown – reload device info"), not_protected: () => t("not protected"),
  not_stored: () => t("store the current password first")};
/** [step text, fits] of a device for the action. */
function bulkStep(d, mode) {
  const step = (d.bulk_step || {})[mode] || {};
  if (step.action) return [(BULK_ACTIONS[step.action] || (() => step.action))(), true];
  return [(BULK_SKIPS[step.blocker] || (() => t("busy or not reachable – try again later")))(), false];
}
/** First step: action, devices, password (+ repeat), storage choice. */
export function bulkPasswords() {
  const devices = [...((ui.state && ui.state.devices) || [])].sort((a, b) => collator.compare(a.name || "", b.name || ""));
  const modes = el("div", null, "modes"), list = el("div", null, "bulk-list"), storage = el("div");
  const [pw, pw2] = [0, 0].map(() => input("password", {autocomplete: "new-password", maxLength: PASSWORD_MAX}));
  const pw2Field = field(t("Repeat password"), pw2), pwField = field("", pw);
  const [user, userField] = usernameField(t("Username (Gen1)"), "admin");
  const userHint = el("p", t("Gen1 devices whose password is changed keep their user name; Gen2+ devices always use “admin”."), "hint");
  const [keep, keepLabel] = checkbox(t("Store in this app"), true);
  let boxes = [];
  const mode = () => modes.querySelector("input[name=bulk-mode]:checked").value;
  const chosen = () => boxes.filter(([cb]) => cb.checked).map(([, d]) => d);
  const update = () => {
    const set = mode() === "set", n = chosen().length, gen1 = chosen().some(d => d.gen === 1);
    pw2Field.hidden = !set; keepLabel.hidden = !set;
    userField.hidden = userHint.hidden = !gen1;
    pwField.firstChild.textContent = gen1 ? t("Password") : t("Password (user “{user}”)", {user: "admin"});
    const stored = t("Gen2+: only a SHA-256 hash bound to each device is stored. Gen1: plain text in the app's private storage (1–50 characters).");
    const ha = t("After setting it, also enter the password for these devices in the Home Assistant Shelly integration.");
    // Yellow notes in one box with the password warning; the red note in its own box
    if (!set) storage.replaceChildren(el("p", stored, "hint"), warnBox([PASSWORD_WARNING]));
    else if (keep.checked) storage.replaceChildren(warnBox([`${stored} ${ha}`, PASSWORD_WARNING]));
    else storage.replaceChildren(warnBox([`${NOT_STORED} ${ha}`], true), warnBox([PASSWORD_WARNING]));
    // Step 1 is "Continue" (blue); the red button with the count follows in the confirmation
    gateButton(() => n > 0);
  };
  const fill = () => {
    const m = mode(), fits = devices.filter(d => bulkStep(d, m)[1]);
    const all = input("checkbox", {checked: fits.length > 0, disabled: !fits.length});
    boxes = devices.map(d => {
      const [text, ok] = bulkStep(d, m), cb = input("checkbox", {checked: ok, disabled: !ok});
      cb.onchange = () => { all.checked = boxes.every(([c]) => c.disabled || c.checked); update(); };
      return [cb, d, text, ok];
    });
    all.onchange = () => { for (const [cb] of boxes) if (!cb.disabled) cb.checked = all.checked; update(); };
    const state = d => d.auth_enabled === true ? (d.password_set ? t("protected · stored") : t("protected · not stored")) :
      d.auth_enabled === false ? t("not protected") : t("unknown");
    const row = ([cb, d, text, ok]) => box("div", "bulk-row" + (ok ? "" : " off"),
      box("label", "check", cb, box("span", "bulk-dev", el("span", d.name || "?", "name"), el("span", `Gen ${d.gen || "?"} · ${state(d)}`, "sub"))),
      el("span", (ok ? "→ " : "") + text, ok ? "bulk-step" : "sub"));
    // Devices that do not fit follow the fitting ones, collapsed under "n not possible" (reason per device)
    const unfit = boxes.filter(([, , , ok]) => !ok), rest = el("details", null, "bulk-off");
    rest.append(el("summary", tn(unfit.length, "1 not possible", "{n} not possible")), ...unfit.map(row));
    list.replaceChildren(box("label", "check bulk-all", all, " " + t("All devices that fit ({n} of {total})", {n: fits.length, total: devices.length})),
      ...boxes.filter(([, , , ok]) => ok).map(row), ...(unfit.length ? [rest] : []));
    update();
  };
  BULK_MODES.forEach(([k, label]) => {
    const [r, row] = radio("bulk-mode", label, k === "set", k); r.onchange = fill;
    modes.append(row);
  });
  keep.onchange = update;
  const error = formError();
  modal(BULK_TITLE, [section(t("Action"), modes), section(t("Devices"), devices.length ? list : el("p", t("No devices yet – they are found by the check."), "hint")),
    section(t("Password (every selected device gets it)"), box("div", null, userField, userHint, pwField, pw2Field)),
    keepLabel, storage, error.line],
  [{text: t("Cancel")}, {text: t("Continue"), kind: "primary", action: () => {
    const m = mode(), set = m === "set", picked = chosen(), password = pw.value;
    if (!picked.length) { error.show(t("No device selected.")); return; }
    const wrong = newPasswordError(password, set ? pw2.value : password);
    if (wrong) { error.show(wrong); return; }
    if (password.length > GEN1_PASSWORD_MAX && picked.some(d => d.gen === 1)) {
      error.show(t("Gen1 devices accept 1–50 characters – choose a shorter password or leave the Gen1 devices out.")); return;
    }
    const username = userField.hidden ? undefined : user.value;
    if (username !== undefined && !USERNAME_RE.test(username)) { error.show(USERNAME_INVALID); return; }
    bulkConfirm(m, picked, password, !set || keep.checked, username);
  }}], "lock");
  fill();
}
/** Second step: explicit confirmation ("set" also needs "stored securely"); username = the
 *  user name of the Gen1 devices (undefined: not sent, "admin"). */
function bulkConfirm(mode, picked, password, keep, username) {
  const set = mode === "set", [ack, ackLabel] = checkbox(t("I have stored the password securely"));
  const names = picked.map(d => d.name || "?").join(", ");
  const count = tn(picked.length, "1 device", "{n} devices");
  const content = [el("p", set ? t("Set the password on {count}?", {count}) : t("Test and store the password for {count}?", {count})),
    el("p", names, "hint"), el("div", PASSWORD_WARNING, "warnbox")];
  if (set) content.push(ackLabel);
  confirmDialog({title: BULK_TITLE, icon: "lock", content, button: set ? t("Set on {count}", {count}) : t("Test & store"), kind: set ? "danger" : "primary",
    ack: set ? ack : null, action: async () => {
      modal(BULK_TITLE, [el("p", t("Working on {count} …", {count}), "hint")], [], "lock");
      const r = await api("api/devices/passwords", {mode, devices: picked.map(d => d.id), password, confirm: true,
        acknowledged: set ? ack.checked : false, keep, username});
      bulkResult(mode, r.results, keep);
    }});
}
/** Result per device: green check, red X, yellow "!" (skipped). */
function bulkResult(mode, results, keep) {
  const text = r => r.result === "ok" ? (PASSWORD_DONE[r.action] || t("Done.")) + (keep || r.action === "store" ? "" : " " + t("Not stored in this app.")) :
    r.result === "skipped" ? t("Skipped: {reason}", {reason: r.message}) : t("{error} – nothing changed", {error: r.message});
  const done = mode === "set" && results.some(r => r.result === "ok");
  modal(`${BULK_TITLE} – ${t("result")}`, [...bulkResults(results, text),
    done ? el("div", t("Also enter the new password for these devices in the Home Assistant Shelly integration."), "warnbox") : null].filter(Boolean),
  [{text: t("Close"), kind: "primary"}], "lock");
}

// ---------------------------------------------------------------- One setting on multiple devices
// One setting (the server's BULK_SETTINGS) for the ticked devices in one step: each device is
// still set and read back on its own (same server path as the single-device dialogs), no
// device is restarted automatically. The access point can only be turned off here. The choice
// "HTTPS certificate" sets up a certificate of its own on each ticked device (certificates.js).
// Devices that already have the new value follow the others unticked (tickable: they are
// written again); devices that cannot take it are collapsed under "n not possible" with the
// reason (setting_blocker of the state, per setting).
const MULTI_TITLE = t("Device settings");
// Choices of the list by key (server names; "https": certificates), in this order
const MULTI_LABELS = {ntp: t("NTP server"), eco: t("Eco mode"), cloud: t("Cloud"), ble: t("Bluetooth"), debug_ws: t("Websocket debug log"),
  ap: t("Access point"), https: t("HTTPS certificate")};
// Hint per setting before the general one (NTP: below its field)
const MULTI_HINTS = {eco: t("The Shelly may restart to apply the change."), cloud: CLOUD_TEXT, ble: t("Only the global Bluetooth switch is changed."),
  debug_ws: DEBUG_TEXT, ap: t("Only the access point is turned off; the Wi-Fi connection to your network stays as it is.")};
const MULTI_GENERAL = t("Every device is set and read back on its own. No device is restarted automatically.");
const NTP_HINT = t("Host name or IP address of the time server, as in the dialog of a single device.");
const AP_ONLY_OFF = t("For multiple devices the access point can only be turned off. Turning it on needs its name and password – use the dialog of the device.");
// Reason a device cannot take the setting, by the code of setting_blocker (the last three also of health_blocker: asleep, not
// reachable or an error at the last check); any other code (edit_blocker) = busy or not reachable
const MULTI_SKIPS = {unknown_value: () => t("value unknown – reload device info"), unsupported: () => t("not supported by this device"),
  ble_auto: () => t("Bluetooth runs automatically – no switch"), gen1: () => t("not on Gen 1"),
  asleep: () => t("battery device asleep – wake it up and check it first"), unreachable: () => t("not reachable at the last check – check it first"),
  device_error: () => t("error at the last check – check it first")};
/** Text of a reason code of MULTI_SKIPS (any other code: busy or not reachable). */
const skipText = code => (MULTI_SKIPS[code] || (() => t("busy or not reachable – try again later")))();
// HTTPS certificate: what the app does, the yellow box (three paragraphs) and the hint below it
const HTTPS_TEXT = t("The app creates an own certificate with an own key for every chosen Shelly (self-signed, EC P-256, for its IP address, valid 10 years), stores it on the Shelly and restarts it. From then on the app reaches these Shellys over HTTPS only and accepts exactly their certificates.");
const HTTPS_WARNINGS = [
  t("Each private key is sent to its Shelly once without encryption, because the Shelly only speaks HTTP until then. Anyone able to read along in your network at that moment can copy the key."),
  t("Every key is made for one Shelly only. The app never stores or logs a key."),
  t("The Shellys restart one after the other; each is not reachable for about a minute.")];
const HTTPS_HINT = t("Browsers show a warning for a self-signed certificate. If something goes wrong on a device, nothing is trusted there, it stays on HTTP and the run goes on with the next device.");
/** Value of a setting as the dialogs show it: "On", "Off", the NTP server ("–": unknown or empty). */
const valueText = (key, value) => key === "ntp" ? value || "–" : value === true ? t("On") : value === false ? t("Off") : "–";
/** Row of a device for the setting key and the new value: fit "go" (ticked), "same" (has the value already, unticked)
 *  or "no" (not possible, greyed out; below the name only "Gen n"), the line below the name and the text on the right. */
function multiStep(d, key, value) {
  if (key === "https") return httpsStep(d);
  const sub = t("Gen {gen} · now: {value}", {gen: d.gen || "?", value: valueText(key, d[key])});
  // The server names the reason (none: the device fits); only a state without setting_blocker leaves a value not read as unknown
  const code = d.setting_blocker ? d.setting_blocker[key] || null : d[key] == null ? "unknown_value" : null;
  if (code) return {fit: "no", sub: `Gen ${d.gen || "?"}`, step: skipText(code)};
  if (key === "ntp" ? (d.ntp || "") === value : d[key] === value) {
    return {fit: "same", sub, step: key === "ntp" ? t("already set") : value ? t("already on") : t("already off")};
  }
  return {fit: "go", sub, step: key === "ntp" ? t("→ set") : value ? t("→ turn on") : t("→ turn off")};
}
/** Row of a device for "HTTPS certificate": only devices reached over HTTP that the app can set up (cert_offer setup),
 *  that were fine at the last check (health_blocker) and that are free now (cert_blocker) fit. */
function httpsStep(d) {
  const vars = {gen: d.gen || "?", ip: d.ip || "–"};
  const sub = d.cert ? t("Gen {gen} · {ip} · HTTPS", vars) : t("Gen {gen} · {ip} · HTTP", vars);
  const reason = d.cert ? t("already reached over HTTPS")
    : d.cert_offer !== "setup" ? (d.gen === 1 ? t("not on Gen 1") : d.battery === true ? t("not for battery devices") : t("needs firmware 2.0 or later"))
    : d.health_blocker ? skipText(d.health_blocker)
    : d.cert_blocker ? serverText(blockerText(d.cert_blocker, d)) : null;
  if (reason) return {fit: "no", sub, step: reason};
  return {fit: "go", sub, step: d.https_unused ? t("→ set up – replaces its present certificate") : t("→ set up certificate")};
}
/** Dialog "Device settings": one setting for multiple devices. setting: the preset choice (a key of the list), value: its
 *  preset new value (true/false; NTP: the server) – both can be changed in the dialog. Without a setting (Settings tab)
 *  the list starts with "Choose action" and nothing is preset. */
export function bulkSettings(setting = null, value = null) {
  const known = Object.prototype.hasOwnProperty.call(MULTI_LABELS, setting || "");
  multiDialog(known ? setting : null, known ? value : null, null);
}
/** The dialog for the devices still in Home Assistant, with the choice key (null: "Choose action" first – value,
 *  devices and hints follow the choice, the switch values start unticked and the devices show once there is a value),
 *  the value and – when coming back from the next step – the ticked device IDs. */
function multiDialog(key, value, picked) {
  const devices = ((ui.state && ui.state.devices) || []).filter(d => !d.removed).sort((a, b) => collator.compare(a.name || "", b.name || ""));
  const fresh = !key, select = selectList([...(fresh ? [["", t("Choose action")]] : []), ...Object.entries(MULTI_LABELS)], key || "");
  select.setAttribute("aria-label", t("Setting"));
  const [on, onLabel] = radio("ds-value", t("Turn on"), value === true, "on");
  const [off, offLabel] = radio("ds-value", t("Turn off"), fresh ? false : value !== true, "off");
  const ntp = input("text", {value: typeof value === "string" ? value : "", maxLength: 260, autocomplete: "off", spellcheck: false});
  const switchValue = box("div", "modes", onLabel, offLabel), ntpValue = box("div", null, field(t("NTP server"), ntp), el("p", NTP_HINT, "hint"));
  const apValue = box("div", null, valueList([[t("New value"), t("Off")]]), el("p", AP_ONLY_OFF, "hint"));
  const valueSection = section(t("New value"), switchValue, ntpValue, apValue), httpsText = el("p", HTTPS_TEXT);
  const list = el("div", null, "bulk-list"), hint = el("p", null, "hint"), proxy = el("div");
  const deviceSection = section(t("Devices"), devices.length ? list : el("p", t("No devices yet – they are found by the check."), "hint"));
  const httpsNotes = box("div", null, warnBox(HTTPS_WARNINGS), el("p", HTTPS_HINT, "hint")), error = formError();
  const choice = () => select.value;
  const newValue = () => choice() === "ntp" ? ntp.value.trim() : choice() === "ap" ? false : choice() === "https" ? null : on.checked;
  // A switch needs one of its radios, NTP a server; the access point (off) and HTTPS have their value
  const switchKey = () => !["ntp", "ap", "https", ""].includes(choice());
  const hasValue = () => choice() === "ntp" ? ntp.value.trim() !== "" : !switchKey() || on.checked || off.checked;
  let rows = [];   // [checkbox, device, step] of the shown choice
  // Ticks the user changed, by device ID (only those that differ from the default of the row: "go" ticked, "same" not)
  const changed = new Map();
  const remember = (d, s, checked) => { if (checked === (s.fit === "go")) changed.delete(d.id); else changed.set(d.id, checked); };
  const chosen = () => rows.filter(([cb]) => cb.checked).map(([, d]) => d);
  const update = () => {
    // Bluetooth off on devices Home Assistant uses as a proxy: it turns Bluetooth on again there
    const proxies = choice() === "ble" && newValue() === false ? chosen().filter(d => d.ble_proxy).length : 0;
    proxy.replaceChildren(...(proxies ? [warnBox([tn(proxies,
      "Home Assistant uses {n} of these Shellys as a Bluetooth proxy and turns Bluetooth on again there. To switch it off for good, first set “Bluetooth scanner mode” to “Disabled” in the options of the device in the Shelly integration.",
      "Home Assistant uses {n} of these Shellys as Bluetooth proxies and turns Bluetooth on again there. To switch it off for good, first set “Bluetooth scanner mode” to “Disabled” in the options of the device in the Shelly integration.")])] : []));
    gateButton(() => !!choice() && hasValue() && chosen().length > 0);
  };
  // keep: the ticks the user changed are kept, also while the row of a device changes (typing the NTP server); else
  // every row starts anew
  const fill = keep => {
    const k = choice(), v = newValue();
    if (!keep) changed.clear();
    rows = devices.map(d => {
      const s = multiStep(d, k, v);
      if (picked && s.fit !== "no") remember(d, s, picked.has(d.id));
      const checked = s.fit !== "no" && (changed.get(d.id) ?? s.fit === "go");
      return [input("checkbox", {checked, disabled: s.fit === "no"}), d, s];
    });
    picked = null;
    const of = fit => rows.filter(([, , s]) => s.fit === fit), go = of("go"), unfit = of("no");
    const all = input("checkbox", {checked: go.length > 0 && go.every(([cb]) => cb.checked), disabled: !go.length});
    all.onchange = () => { for (const [cb, d, s] of go) { cb.checked = all.checked; remember(d, s, cb.checked); } update(); };
    for (const [cb, d, s] of rows) {
      cb.onchange = () => { remember(d, s, cb.checked); all.checked = go.length > 0 && go.every(([c]) => c.checked); update(); };
    }
    const row = ([cb, d, s]) => box("div", "bulk-row" + (s.fit === "no" ? " off" : ""),
      box("label", "check", cb, box("span", "bulk-dev", el("span", d.name || "?", "name"), el("span", s.sub, "sub"))),
      el("span", s.step, s.fit === "go" ? "bulk-step" : "sub"));
    const rest = el("details", null, "bulk-off");
    rest.append(el("summary", tn(unfit.length, "1 not possible", "{n} not possible")), ...unfit.map(row));
    list.replaceChildren(box("label", "check bulk-all", all, " " + t("All devices that fit ({n} of {total})", {n: go.length, total: devices.length})),
      ...go.map(row), ...of("same").map(row), ...(unfit.length ? [rest] : []));
    update();
  };
  // The parts of the chosen setting: its new value (none for HTTPS), its hints
  // nothing but the list while no setting is chosen; the devices once there is a value (a switch value, an NTP server)
  const layout = () => {
    const k = choice(), https = k === "https", none = !k;
    valueSection.hidden = https || none; switchValue.hidden = k === "ntp" || k === "ap"; ntpValue.hidden = k !== "ntp"; apValue.hidden = k !== "ap";
    httpsText.hidden = httpsNotes.hidden = !https; hint.hidden = https || none;
    hint.textContent = [MULTI_HINTS[k], MULTI_GENERAL].filter(Boolean).join(" ");
    deviceSection.hidden = none || !hasValue();
  };
  // "Choose action" leaves the list once a setting is chosen
  select.onchange = () => { if (select.options[0].value === "") select.options[0].remove(); layout(); fill(false); };
  on.onchange = off.onchange = () => { layout(); fill(false); };
  ntp.oninput = () => { layout(); fill(true); };
  modal(MULTI_TITLE, [section(t("Setting"), select), valueSection, httpsText, deviceSection, hint, proxy, httpsNotes, error.line],
  [{text: t("Cancel")}, {text: t("Continue"), kind: "primary", action: () => {
    const k = choice(), v = newValue(), ticked = chosen();
    if (!ticked.length) { error.show(t("No device selected.")); return; }
    const back = () => multiDialog(k, v, new Set(ticked.map(d => d.id)));
    if (k === "https") openCertificateRun(ticked.map(d => d.id), back);
    else multiConfirm(k, v, ticked);
  }}], "tune");
  layout(); fill(false);
}
/** Second step: the question, the names, setting and new value; red "Apply to n devices" sends it. The dialog is held
 *  (X, Escape, a close by the browser) until the result or the error of the request replaces it. */
function multiConfirm(key, value, picked) {
  const n = picked.length, vars = {setting: MULTI_LABELS[key]};
  const question = key === "ntp" ? tn(n, "Set {setting} on {n} device?", "Set {setting} on {n} devices?", vars)
    : value ? tn(n, "Turn {setting} on on {n} device?", "Turn {setting} on on {n} devices?", vars)
    : tn(n, "Turn {setting} off on {n} device?", "Turn {setting} off on {n} devices?", vars);
  confirmDialog({title: MULTI_TITLE, icon: "tune", button: tn(n, "Apply to {n} device", "Apply to {n} devices"), cancel: t("Back"),
    back: () => multiDialog(key, value, new Set(picked.map(d => d.id))),
    content: [el("p", question), el("p", picked.map(d => d.name || "?").join(", "), "hint"),
      valueList([[t("Setting"), MULTI_LABELS[key]], [t("New value"), valueText(key, value)]]), el("p", MULTI_GENERAL, "hint")],
    action: async () => {
      const working = box("div", "progress", el("span", null, "spinner"), el("span", t("Working on {count} …", {count: tn(n, "1 device", "{n} devices")})));
      working.setAttribute("role", "status");
      modal(MULTI_TITLE, [working], [{text: t("Close"), cancel: true, hold: true, action: () => {}}], "tune");
      gateButton(() => false);
      const r = await api("api/devices/settings", {setting: key, value, devices: picked.map(d => d.id), confirm: true});
      multiResult(key, value, r.results || []);
    }});
}
/** Result per device (green check, red X, yellow "!"), sorted by name; devices that report a restart is required are
 *  named in a yellow box, red "Restart now" restarts exactly these. */
function multiResult(key, value, results) {
  const sorted = [...results].sort((a, b) => collator.compare(a.name || "", b.name || ""));
  const text = r => r.result === "ok" ? (r.restart_required ? t("Saved and read back · restart required to apply") : t("Saved and read back"))
    : r.result === "skipped" ? t("Skipped: {reason}", {reason: serverText(r.message)}) : serverText(r.message);
  const restart = sorted.filter(r => r.result === "ok" && r.restart_required), n = restart.length;
  const names = restart.map(r => r.name || "?").join(", ");
  modal(t("Device settings – result"), [el("p", t("{setting} → {value}", {setting: MULTI_LABELS[key], value: valueText(key, value)}), "hint"),
    ...bulkResults(sorted, text),
    n ? warnBox([tn(n, "{n} device reports that a restart is required to apply the change: {names}.",
      "{n} devices report that a restart is required to apply the change: {names}.", {names}),
    tn(n, "“Restart now” restarts only this device; it is unavailable for a few seconds.",
      "“Restart now” restarts only these devices; they are unavailable for a few seconds.")]) : null].filter(Boolean),
  n ? [{text: t("Close")}, {text: t("Restart now"), kind: "danger", action: () => restartMany(restart)}] : [{text: t("Close"), kind: "primary"}], "tune");
}
/** Restart the devices of the result without a further question (not logged, like a single restart); the dialog
 *  closes and a toast names how many restarts were sent (yellow when some failed). */
async function restartMany(results) {
  const answers = await Promise.allSettled(results.map(r => api(`${devUrl(r)}/restart`, {confirm: true})));
  const failed = answers.filter(a => a.status === "rejected").length, sent = answers.length - failed;
  closeModal(); load(true);
  toast([sent ? tn(sent, "Restart sent to {n} device", "Restart sent to {n} devices") : null,
    failed ? tn(failed, "{n} device could not be restarted", "{n} devices could not be restarted") : null].filter(Boolean).join(" · "), failed > 0);
}
