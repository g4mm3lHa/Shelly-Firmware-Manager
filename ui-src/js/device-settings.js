// Dialogs for the settings of a single Shelly: name, NTP, power-on action, eco mode, switches,
// websocket debug log, password, restart; passwords of several devices in one step.
import {
  api, box, checkbox, closeModal, collator, confirmDialog, devUrl, el, field, formError, gateButton, guarded, icon, input,
  message, messageBody, modal, modalOpen, radio, section, t, tn, ui, valueList, warnBox, webUrl,
} from "./core.js";
import {load} from "./main.js";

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

/** Show the reading dialog; returns a test whether it is still open (a dialog closed or
 *  replaced meanwhile must not reopen when the answer arrives). */
function reading(title) {
  const wait = el("p", t("Reading current values from the Shelly …"), "hint");
  modal(title, [wait], [{text: t("Cancel")}]);
  return () => wait.isConnected && modalOpen();
}
/** Read the live settings, then continue with next(live); errors are shown. */
async function withLive(d, title, next) {
  const open = reading(title);
  let live;
  try { live = await api(`${devUrl(d)}/settings/refresh`, {}); }
  catch (e) { if (open()) message(title, e.message, "error"); return; }
  if (open()) next(live);
}
/** Send changes; quiet = close the dialog on success unless a restart is required.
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
    await api(`${devUrl(d)}/restart`, {}); closeModal(); load(true);
  })}]);
}
/** Edit the Shelly name (with old -> new confirmation) or the NTP server. */
export function editValue(d, key) {
  const {label, prop} = FIELDS[key], title = `${label} – ${d.name}`;
  withLive(d, title, live => {
    const value = input("text", {value: live[prop] || "", maxLength: key === "name" ? 64 : 260});
    const old = live[prop] || "", error = formError();
    modal(title, [field(label, value), error.line], [{text: t("Cancel")}, {text: key === "name" ? t("Continue") : t("Save"), kind: "primary", action: () => {
      const typed = value.value.trim();
      if (typed === old) { message(title, t("Nothing changed.")); return; }
      if (key !== "name") { saveSettings(d, title, {[key]: typed}, true, error); return; }
      modal(title, [el("p", t("Write this change to {name}?", {name: d.name})), valueList([[t("Current"), old || "–"], [t("New"), typed || "–"]])],
        [{text: t("Cancel")}, {text: t("Apply"), kind: "danger", action: () => saveSettings(d, title, {name: typed}, false)}]);
    }}]);
    value.focus();
  });
}
/** Power-on action of all outputs. */
export function editAop(d) {
  const title = `${t("Power-on action")} – ${d.name}`;
  withLive(d, title, live => {
    if (!live.outputs.length) { message(title, t("This device has no outputs with a power-on action.")); return; }
    const table = el("table", null, "aop-table"), h = el("tr"), selects = [];
    for (const c of [t("Output"), t("Action on power on")]) h.append(el("th", c));
    table.append(box("thead", null, h));
    for (const o of live.outputs) {
      const sel = el("select"); sel.setAttribute("aria-label", o.name);
      for (const v of o.options) { const opt = el("option", aopLabel(v)); opt.value = v; opt.selected = v === o.aop; sel.append(opt); }
      selects.push([o, sel]);
      table.append(box("tr", null, el("td", o.name === o.key ? o.key : `${o.name} (${o.key})`), box("td", null, sel)));
    }
    const strip = featureStrip("aop", t("Power-on action"), aopTone(live.outputs), aopSummary(live.outputs)), error = formError();
    modal(title, [strip, table, error.line], [{text: t("Cancel")}, {text: t("Save"), kind: "primary", action: () => {
      const changed = selects.filter(([o, sel]) => sel.value !== o.aop);
      if (!changed.length) { message(title, t("Nothing changed.")); return; }
      saveSettings(d, title, {aop: Object.fromEntries(changed.map(([o, sel]) => [o.key, sel.value]))}, true, error);
    }}]);
  });
}
/** Eco mode: one confirmation; the button names the action ("Turn on" / "Turn off"). */
export function editEco(d) {
  const title = `${t("Eco mode")} – ${d.name}`;
  withLive(d, title, live => {
    if (typeof live.eco !== "boolean") { message(title, t("This device does not report an eco mode.")); return; }
    const target = !live.eco, word = target ? t("Turn on") : t("Turn off");
    modal(title, [switchStrip("eco", t("Eco mode"), live.eco, "good"),
      el("p", t("The Shelly may restart to apply the change."), "hint")],
    [{text: t("Cancel")}, {text: word, kind: "primary", action: () => saveSettings(d, title, {eco: target}, true)}]);
  });
}
/** Bluetooth: only the on/off switch, no further configuration. [label, colour while on] */
const SWITCHES = {ble: [t("Bluetooth"), "good"]};
// Bluetooth while Home Assistant runs its proxy script on the Shelly: Home Assistant turns
// Bluetooth on again unless its scanner mode is disabled in the Shelly integration
const BLE_PROXY = t("Home Assistant uses this Shelly as a Bluetooth proxy (its script “aioshelly_ble_integration” is running).") + " " +
  t("If you turn Bluetooth off here, Home Assistant turns it on again. To switch it off for good, first set “Bluetooth scanner mode” to “Disabled” in the options of this device in the Shelly integration.");
const CLOUD_TEXT = t("Only the cloud switch is changed. With the cloud off, the Shelly app and other Shelly cloud services no longer reach this device from outside your network. Home Assistant and this app keep working locally.");
/** Shelly cloud: state strip (yellow while on), the connection, one confirmation. */
export function editCloud(d) {
  const title = `${t("Cloud")} – ${d.name}`;
  withLive(d, title, live => {
    if (typeof live.cloud !== "boolean") { message(title, t("This device does not offer a cloud switch.")); return; }
    const target = !live.cloud, word = target ? t("Turn on") : t("Turn off");
    modal(title, [switchStrip("cloud", t("Cloud"), live.cloud, "warn"),
      valueList([[t("Connection"), live.cloud ? (live.cloud_connected ? t("Connected to the Shelly cloud") : t("Not connected at the moment")) : null]]),
      el("p", CLOUD_TEXT, "hint")],
    [{text: t("Cancel")}, {text: word, kind: "primary", action: () => saveSettings(d, title, {cloud: target}, true)}]);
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
  withLive(d, title, live => {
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
      el("p", t("Only the access point is changed; the Wi-Fi connection to your network stays as it is."), "hint"), error.line],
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
export function editSwitch(d, key) {
  const [label, onTone] = SWITCHES[key], title = `${label} – ${d.name}`;
  withLive(d, title, live => {
    if (typeof live[key] !== "boolean") { message(title, t("This device does not offer a Bluetooth switch.")); return; }
    const target = !live[key], word = target ? t("Turn on") : t("Turn off");
    modal(title, [switchStrip(key, label, live[key], onTone),
      el("p", t("Only the global Bluetooth switch is changed."), "hint"),
      key === "ble" && live.ble === true && live.ble_proxy ? el("div", BLE_PROXY, "warnbox") : null].filter(Boolean),
    [{text: t("Cancel")}, {text: word, kind: "primary", action: () => saveSettings(d, title, {[key]: target}, true)}]);
  });
}
// Websocket debug log (Gen2+): the device streams its debug log over a websocket,
// shown live on the Diagnostics page of its web UI. Below firmware 1.0.0 the stream
// is not protected by the device password (Shelly API documentation).
const DEBUG_TEXT = t("The Shelly streams its debug log over a websocket; the Diagnostics page of the Shelly web UI shows it live. Turn it off afterwards: the log may contain network and configuration details, and streaming uses device resources.");
const DEBUG_UNPROTECTED = t("Firmware below 1.0.0: the debug stream is not protected by the device password.");
/** Major version below 1 ("0.14.1") – the unprotected debug stream. */
const belowOne = v => /^0\./.test(String(v || ""));
export function editDebug(d) {
  const label = t("Websocket debug log"), title = `${label} – ${d.name}`;
  withLive(d, title, live => {
    if (typeof live.debug_ws !== "boolean") { message(title, t("This device does not offer a websocket debug log.")); return; }
    const target = !live.debug_ws, word = target ? t("Turn on") : t("Turn off"), content = [switchStrip("bug", label, live.debug_ws, "warn"),
      el("p", DEBUG_TEXT, "hint")];
    const url = webUrl(d);
    if (url) {   // Diagnostics page of the device web UI (Gen2+: /#/diagnostics), new tab
      const a = el("a", t("Open Diagnostics in the Shelly web UI ↗")); a.href = url + "#/diagnostics"; a.target = "_blank";
      a.rel = "noopener noreferrer"; content.push(box("p", null, a));
    }
    if (belowOne(d.version)) content.push(el("div", DEBUG_UNPROTECTED, "warnbox"));
    modal(title, content, [{text: t("Cancel")}, {text: word, kind: "primary", action: () => saveSettings(d, title, {debug_ws: target}, true)}]);
  });
}
/** Restart: one confirmation (not logged); the row then shows the restart. */
export function restartDevice(d) {
  const title = `${t("Restart")} – ${d.name}`;
  confirmDialog({title, button: t("Restart"),
    content: [featureStrip("restart", t("Restart"), "neutral", null), el("p", t("The device will be unavailable for a few seconds."), "hint")],
    // The device row shows "Restarting …" until the Shelly answers again
    action: async () => { await api(`${devUrl(d)}/restart`, {}); closeModal(); load(true); }});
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
  const open = reading(title);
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
  const [pw, pw2] = [0, 0].map(() => input("password", {autocomplete: "new-password", maxLength: d.gen === 1 ? 50 : 128}));
  const pwField = field("", pw), pw2Field = field(t("Repeat password"), pw2);
  // Gen1: the user name for store and enable (prefilled with the stored one, else admin)
  const [user, userField] = usernameField(t("Username"), d.username || "admin");
  const hint = el("p", null, "hint"), radios = el("div", null, "modes"), storage = el("div");
  // "Store in this app": only for enable/change, directly under the selected mode
  const [keep, keepLabel] = checkbox(t("Store in this app"), true, "sub-check");
  const storedText = d.gen === 1 ? t("Gen1: the password is stored in plain text in the app's private storage (needed for Basic Auth); 1–50 characters.") :
    t("Gen2+: only a SHA-256 hash bound to this device is stored.");
  const update = () => {
    const input = radios.querySelector("input:checked"), mode = input.value, m = PASSWORD_MODES[mode];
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
    const mode = radios.querySelector("input:checked").value, m = PASSWORD_MODES[mode], password = pw.value;
    if (m.input && !password) { error.show(t("No password entered.")); return; }
    if (m.repeat && password !== pw2.value) { error.show(t("The passwords do not match.")); return; }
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
  const [pw, pw2] = [0, 0].map(() => input("password", {autocomplete: "new-password", maxLength: 128}));
  const pw2Field = field(t("Repeat password"), pw2), pwField = field("", pw);
  const [user, userField] = usernameField(t("Username (Gen1)"), "admin");
  const userHint = el("p", t("Gen1 devices whose password is changed keep their user name; Gen2+ devices always use “admin”."), "hint");
  const [keep, keepLabel] = checkbox(t("Store in this app"), true);
  let boxes = [];
  const mode = () => modes.querySelector("input:checked").value;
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
    if (!password) { error.show(t("No password entered.")); return; }
    if (set && password !== pw2.value) { error.show(t("The passwords do not match.")); return; }
    if (password.length > 50 && picked.some(d => d.gen === 1)) { error.show(t("Gen1 devices accept 1–50 characters – choose a shorter password or leave the Gen1 devices out.")); return; }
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
const BULK_ICONS = {ok: ["check", "msg-success"], error: ["close", "msg-error"], skipped: ["alert", "msg-warning"]};
/** Result per device: green check, red X, yellow "!" (skipped). */
function bulkResult(mode, results, keep) {
  const count = k => results.filter(r => r.result === k).length;
  const text = r => r.result === "ok" ? (PASSWORD_DONE[r.action] || t("Done.")) + (keep || r.action === "store" ? "" : " " + t("Not stored in this app.")) :
    r.result === "skipped" ? t("Skipped: {reason}", {reason: r.message}) : t("{error} – nothing changed", {error: r.message});
  const done = count("ok") > 0 && mode === "set";
  modal(`${BULK_TITLE} – ${t("result")}`, [
    el("p", t("{done} done · {failed} failed · {skipped} skipped", {done: count("ok"), failed: count("error"), skipped: count("skipped")}), "hint"),
    box("div", "bulk-res", ...results.map(r => box("div", "bulk-res-row " + BULK_ICONS[r.result][1],
      box("span", "msg-icon sm", icon(BULK_ICONS[r.result][0])), box("span", "bulk-dev", el("span", r.name, "name"), el("span", text(r), "sub"))))),
    done ? el("div", t("Also enter the new password for these devices in the Home Assistant Shelly integration."), "warnbox") : null].filter(Boolean),
  [{text: t("Close"), kind: "primary"}], "lock");
}
