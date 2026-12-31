// Settings tab: app options with validation hints and the download base URL notice;
// the blocks of export / import of the firmware store (card "Firmware & Storage") and of
// the backups (card "Backups"), the cards "Device Passwords" and "Device Settings" (multiple
// devices) and the choice of the action icons of the Devices tab (card "Display").
import {
  $, ackGate, api, attachTip, box, card, checkbox, closeModal, dialogStep, el, field, filePassword, fmt, fmtSize, formError, guarded, icon,
  iconButton, input, labelTip, mb, message, messageBody, modal, passwordCopy, section, selectList, stepAnswer, awaitDownload, t, tn, toast, ui,
  uploadFile, valueList, warnBox,
} from "./core.js";
import {autoLanguage, setLanguage, storeLanguage} from "./i18n.js";
import {languageChoice, LANGUAGES} from "./lang.js";
import {bulkPasswords, bulkSettings} from "./device-settings.js";
import {openActionChooser} from "./devices.js";
import {downgradeWarning} from "./install.js";
import {connectionRow} from "./diagnosis.js";
import {keyList} from "./backups.js";
import {resetHow} from "./default-config.js";

// ---------------------------------------------------------------- App settings
// All app options, grouped into cards in this order (Title Case card heads). Saving
// stores them in the app (settings.json) and restarts it, unless only options of NO_RESTART
// changed. [key, label, type, description, group]
// in English, translated when shown. The base colour
// (group "Display") stands in the card Display with the language (languageCard).
const OPTION_GROUPS = ["Checks", "Download Server", "Firmware & Storage", "Backups", "Home Assistant", "Logs", "Advanced"];
const STORAGE = "Firmware & Storage";
export const OPTION_FIELDS = [
  ["check_interval_days", "Check every (days)", "number", "1–30 days", "Checks"],
  ["check_time", "Check time", "time", "Local time of Home Assistant", "Checks"],
  ["offer_after_days", "Offer updates only after (days)", "number", "Holds a new firmware version back until it is this many days old (age from its build date); 0 = offer at once. 0–60, default 0", "Checks"],
  ["host_port", "Host port", "port", "Port of the download server on the Home Assistant host; the Shellys fetch the firmware there. Default 8098. Saving sets it in Home Assistant and restarts the app.", "Download Server"],
  ["download_base_url", "Download base URL for the Shellys", "text", "LAN IP address of Home Assistant + the host port above, e.g. http://192.168.1.20:8098 (no host name; IP addresses only in private networks). Required for installations", "Download Server"],
  ["restrict_downloads_to_devices", "Serve downloads only to known Shellys", "bool", "Switch off if downloads are rejected from 172.30.x.x", "Download Server"],
  ["gen1_updates_enabled", "Enable Gen1 updates", "bool", "Gen1 firmware is only available via plain HTTP without a checksum", STORAGE],
  ["allow_downgrade", "Allow downgrades", "bool", "Installing an older stored firmware on Gen2+ devices (device menu and Firmware tab); off by default", STORAGE],
  ["beta_firmware", "Offer beta firmware", "bool", "Also offers beta versions of the Shelly update server – Gen2+ only, Gen1 devices get no beta versions. They are marked “Beta”, listed under “Beta Updates” and installed only after your approval and an extra confirmation; the offer delay does not apply to them. Off by default", STORAGE],
  ["keep_installed", "Keep installed versions", "bool", "Also stores the firmware a device already runs while Shelly still offers it (Gen2+ only), so that a downgrade stays possible after a bad update; on by default", STORAGE],
  ["import_max_mb", "Max. import size (MB)", "number", "Largest file accepted by “Import firmware” and “Import backups”; 1–2048, default 100", STORAGE],
  ["backup_before_install", "Back up before every installation", "bool", "Stores the settings of a device right before an update or downgrade is installed on it; on by default", "Backups"],
  ["backup_keep", "Keep backups per device", "number", "The newest backups of each device are kept, older ones are removed automatically; a backup marked “Kept” stays. 1–50, default 10", "Backups"],
  ["backup_keys_store", "Store keys of device backups", "bool", "Stores the key of every device backup (native) encrypted in this app, like the device passwords: device backups can then also run in schedules, and “Show key” shows a key again. Off: the key is shown in the result of the backup run until you confirm that you saved it, and stored nowhere. Off by default", "Backups"],
  ["backup_native_parallel", "Devices backed up at the same time (device backups)", "number", "Device backups (native) that run at the same time; each device restarts once. App backups are not limited by it. 1–5, default 1", "Backups"],
  ["default_config_manage", "Manage default configurations", "bool", "Offers “Default configuration” in the Devices tab for every Shelly that can keep one (firmware 2.2.0 and later): the Shelly keeps a copy of its whole setup, and a factory reset restores it. Off: a default configuration that is set is only shown. Off by default", "Backups"],
  ["default_config_passwords_store", "Store passwords of default configurations", "bool", "Stores the password of every default configuration set in this app encrypted, like the device passwords: replacing and removing then need no input. Needs “Manage default configurations”. Off by default", "Backups"],
  ["ha_sensors", "Sensors in Home Assistant", "bool", "Shows the number of available updates, the time of the last check and whether the app is working as three entities in Home Assistant – for dashboards and automations. An automation can also start a check with the event “shelly_firmware_manager_check” (at most every 15 minutes). Never an IP address, MAC address or device ID. Off by default", "Home Assistant"],
  ["ha_sensor_details", "Device list in the update sensor", "bool", "Adds the devices with an available update to the update sensor: name, installed and available version. Only with “Sensors in Home Assistant”. Off by default", "Home Assistant"],
  ["ha_install_event", "Start installations with an event", "bool", "The event “shelly_firmware_manager_install” installs all updates of the section “Updates Available” whose file is ready, without asking again (at most every 15 minutes). Never a beta version or a downgrade; battery devices and devices whose last installation failed are left out. Only with “Sensors in Home Assistant”. Off by default", "Home Assistant"],
  ["log_entry_limit", "Max. log size (entries)", "number", "100–3000", "Logs"],
  ["log_retention_days", "Log retention (days)", "number", "1–365", "Logs"],
  ["max_parallel_installs", "Max. parallel installations", "number", "1–20; further approvals wait", "Advanced"],
  ["resolve_host_names", "Resolve host names", "bool", "Looks up each device's host name (<device id>.local) at every check and shows the column “Host name”; off by default", "Advanced"],
  ["pinned_certificates", "Pinned certificates", "pins", "Host below shelly.cloud + SHA-256 fingerprint; several entries per host allowed", "Advanced"],
  ["base_color", "Base colour", "color", "Colour of the surfaces, buttons and links of this app. Default: neutral grey surfaces; buttons and links in the colour of the Home Assistant theme.", "Display"],
];
// The blocks of export / import stand directly before these options: the firmware store in
// the card "Firmware & Storage", the backup store in the card "Backups" (after the line how
// many backups are stored)
const BLOCKS_BEFORE = {import_max_mb: "firmware", backup_keys_store: "backups"};
// IDs of the entities the option "Sensors in Home Assistant" writes (server: ha_sensors.ENTITIES);
// shown untranslated under the option
const HA_ENTITIES = ["sensor.shelly_firmware_manager_updates", "sensor.shelly_firmware_manager_last_check",
  "binary_sensor.shelly_firmware_manager_busy"];
// Event of the option "Start installations with an event" (server: ha_sensors.INSTALL_EVENT)
const INSTALL_EVENT = "shelly_firmware_manager_install";
/** Entity ID as a code element that may break only after "." or "_": a word break
 *  opportunity (wbr) follows each of these characters, built as DOM nodes. */
function entityCode(id) {
  const parts = id.match(/[^._]+[._]?/g);
  return box("code", null, ...parts.flatMap((part, i) => i < parts.length - 1 ? [part, el("wbr")] : [part]));
}
/** Line under "Sensors in Home Assistant": the entity IDs (monospace) and who sees them. */
function haSensorsNote() {
  return box("div", "desc set-note ha-entities", el("span", t("Entities in Home Assistant:")), ...HA_ENTITIES.map(entityCode),
    el("span", t("Every Home Assistant user sees them, and Home Assistant records their history. Applies without a restart; turning it off removes them.")));
}
let settingsInputs = {};
/** Line under "Keep installed versions": storage of the versions the Gen2+ devices run
 *  (stored, downloaded by the next check with an estimated size) and the free space. */
function installedNote(v) {
  if (!v || !(v.stored + v.pending)) return "";
  const total = v.stored + v.pending, parts = [t("{n} stored ({size})", {n: v.stored, size: mb(v.stored_size)})];
  if (v.pending) parts.push(t("{n} downloaded at the next check", {n: v.pending}) +
    (v.pending_size ? " " + t("(about {mb} MB each)", {mb: Math.max(1, Math.round(v.pending_size / 1048576))}) : ""));
  return tn(total, "1 installed version: {parts}.", "{n} installed versions: {parts}.", {parts: parts.join(", ")}) +
    (v.free != null ? " " + t("Free: {size}.", {size: fmtSize(v.free)}) : "");
}

// The Shellys download the firmware from download_base_url, so it must point to Home
// Assistant in the local network. The server accepts only an IP address in the private
// networks (10/8, 172.16/12, 192.168/16, fc00::/7) or an ASCII host name, and refuses user
// name/password, query and fragment; the Settings tab names the reason while typing (no
// blocking). The checks read the typed text, not the normalised URL, so a number form such
// as 3232235778 is judged like the server does. A host name gets a hint, because Shellys
// often cannot resolve names. Other format errors get no hint (the server reports them).
const OCTET = "(25[0-5]|2[0-4]\\d|1\\d\\d|[1-9]?\\d)";
const IPV4 = new RegExp(`^${OCTET}(\\.${OCTET}){3}$`);
const LAN_IPV4 = new RegExp(`^(10\\.${OCTET}|172\\.(1[6-9]|2\\d|3[01])|192\\.168)\\.${OCTET}\\.${OCTET}$`);
const LAN_IPV6 = /^\[f[cd][0-9a-f]{2}:/i;
const NUMERIC_HOST = /^(0x[0-9a-f]*|[0-9]+)(\.(0x[0-9a-f]*|[0-9]+))*\.?$/i;
const LABEL = "[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?";
const HOST_NAME = new RegExp(`^${LABEL}(\\.${LABEL})*\\.?$`, "i");
const HINT_NOT_PRIVATE = t("Not accepted: this IP address is not in a private network (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, fc00::/7). Use the LAN IP of Home Assistant.");
const HINT_CREDENTIALS = t("Not accepted: the address must not contain a user name or password.");
const HINT_QUERY = t("Not accepted: the address must not contain a query (?…) or a fragment (#…).");
const HINT_LOCALHOST = t("This host is not in your local network. The Shellys download the firmware from this URL – use the LAN IP of Home Assistant.");
const SUGGESTION_NOTE = t("Suggestion from the address of this page – please check it before saving.");
const HINT_HOST_NAME = t("Use the LAN IP address of Home Assistant instead of a host name – Shellys often cannot resolve host names, the update then fails with a connection error.");
/** Hint text for the URL (rejection reason or advice), else "". */
function lanHint(value) {
  if (/[^\x21-\x7e]/.test(value)) return "";   // spaces, control or non-ASCII characters: the server refuses
  let url = null;
  try { url = new URL(value); } catch (e) { /* invalid: judged by the typed host below */ }
  if (url && (url.username || url.password)) return HINT_CREDENTIALS;
  if (url && (url.search || url.hash)) return HINT_QUERY;
  const authority = (/^[a-z][a-z0-9+.-]*:\/\/([^/?#]*)/i.exec(value) || [])[1];
  if (authority === undefined) return "";
  const typed = authority.replace(/^.*@/, "");
  if (typed.startsWith("[")) return !url ? "" : LAN_IPV6.test(url.hostname) ? "" : HINT_NOT_PRIVATE;
  const host = typed.replace(/:[^:]*$/, "");
  if (IPV4.test(host)) return LAN_IPV4.test(host) ? "" : HINT_NOT_PRIVATE;
  if (NUMERIC_HOST.test(host)) return HINT_NOT_PRIVATE;
  if (!url || host.length > 253 || !HOST_NAME.test(host)) return "";
  return host.replace(/\.$/, "").toLowerCase() === "localhost" ? HINT_LOCALHOST : HINT_HOST_NAME;
}

/** Suggestion for an empty download base URL: the address this page was opened with
 *  (the browser's Home Assistant address) on the download port, only if that host is an IP
 *  address in a private network; "" otherwise (host name, public address, localhost). */
function suggestedBaseUrl() {
  const host = location.hostname;
  const lan = IPV4.test(host) ? LAN_IPV4.test(host) : LAN_IPV6.test(host);
  return lan ? `http://${host}:${(ui.options && ui.options.host_port) || 8098}` : "";
}

// ---- Host port of the download server
// Not an option of settings.json: the server reads it from the Supervisor ("network" of
// this app) and sets it there when it is saved; it applies with the restart of the app.
/** Line under "Host port": not readable, switched off, or the risk of a port in use. */
function hostPortNote(o) {
  if (!o.host_port_known) return t("Could not be read from Home Assistant – change it in the Configuration tab of the app (Network).");
  if (o.host_port == null) return t("The download server is switched off in Home Assistant. Enter a port to switch it on.");
  return t("Saving checks that no other program on the Home Assistant host uses the new port – a port in use would stop the app from starting.");
}
/** Warning under the download base URL while its port is not the host port typed above
 *  (live, saving stays possible); "" without a readable host port or a parsable address. */
function portHint(value, portInput) {
  const host = portInput && !portInput.disabled ? portInput.value.trim() : "";
  if (!/^\d{1,5}$/.test(host)) return "";
  let url;
  try { url = new URL(value); } catch (e) { return ""; }
  if (!/^https?:$/.test(url.protocol)) return "";
  const port = url.port || (url.protocol === "https:" ? "443" : "80");
  return Number(port) === Number(host) ? "" : t("Port {port} of the address is not the host port {host} – the Shellys cannot reach the download server this way.", {port, host: Number(host)});
}
// Address part "scheme://host:port" of a download base URL
const URL_PORT = /^(https?:\/\/[^/?#]*):(\d+)(?=$|[/?#])/i;
/** The download base URL follows a changed host port while it uses the previous port
 *  (visible in the field before saving; another port in the address stays). */
function followPort(portInput, urlInput) {
  if (!portInput || !urlInput) return;
  let previous = portInput.value.trim();
  portInput.addEventListener("input", () => {
    const next = portInput.value.trim(), m = URL_PORT.exec(urlInput.value.trim());
    if (m && previous && m[2] === previous && /^\d{1,5}$/.test(next)) {
      urlInput.value = urlInput.value.trim().replace(URL_PORT, `$1:${next}`);
      urlInput.dispatchEvent(new Event("input", {bubbles: true}));
    }
    if (/^\d{1,5}$/.test(next)) previous = next;
  });
}
/** Line under "Keep backups per device": what is stored now and where it is managed. */
function backupsNote(totals) {
  const where = t("Manage them in the Backups & Config tab; a schedule with the action “Backup” stores them regularly.");
  if (!totals || !totals.count) return t("No backups are stored yet.") + " " + where;
  const size = fmtSize(totals.size);
  const stored = totals.count === 1 ? t("1 backup of 1 device is stored ({size}), encrypted.", {size})
    : totals.devices === 1 ? t("{n} backups of 1 device are stored ({size}), encrypted.", {n: totals.count, size})
      : t("{n} backups of {devices} devices are stored ({size}), encrypted.", {n: totals.count, devices: totals.devices, size});
  return stored + " " + where;
}
/** Help of an option: the i-icon after its name and the visually hidden description (id
 *  "<id>-help"); the text is the tooltip of the name and the icon. Returns [icon, description]. */
function optionHelp(lab, id, label, desc) {
  const help = el("div", desc, "sr-only"); help.id = id + "-help";
  const info = el("button", null, "icon help"); info.type = "button"; info.append(icon("info"));
  info.setAttribute("aria-label", t("Help: {name}", {name: label})); info.setAttribute("aria-describedby", help.id);
  attachTip(lab, () => desc, true); attachTip(info, () => desc, true);
  return [info, help];
}
/** Build the grouped settings cards with the common save area ("Unsaved changes" hint and
 *  "Save settings") above and below them. */
export function renderSettings() {
  const o = ui.options; settingsInputs = {};
  if (!o) { $("settings-form").replaceChildren(box("div", "card", box("div", "card-body", el("p", t("Loading …"), "hint")))); return; }
  savedBase = BASE_COLORS.some(c => c[0] === o.base_color) ? o.base_color : "default"; showBase(savedBase);
  const cards = OPTION_GROUPS.map(group => {
    const form = el("div", null, "form");
    for (const [key, english, type, descEn] of OPTION_FIELDS.filter(f => f[4] === group)) {
      if (BLOCKS_BEFORE[key]) form.append(transferBlock(BLOCKS_BEFORE[key]));
      const label = t(english), desc = t(descEn);
      const id = "opt-" + key, lab = el("label", label); lab.htmlFor = id;
      const control = type === "bool" ? input("checkbox", {checked: !!o[key]}) : type === "number" ? input("number", {value: o[key]})
        : type === "port" ? input("number", {value: o[key] ?? "", min: 1, max: 65535, disabled: !o.host_port_known})
        : type === "time" ? input("time", {step: 60, value: o[key] || ""}) : type === "pins" ? pinsEditor(o[key] || []) : input("text", {value: o[key] ?? ""});
      if (key === "download_base_url" && !control.value) control.value = suggestedBaseUrl();   // only a suggestion: counts as unsaved
      control.id = id; settingsInputs[key] = control;
      if (key === "allow_downgrade") control.addEventListener("change", () => { if (control.checked) confirmDowngrades(control); });
      if (key === "backup_keys_store") control.addEventListener("change", () => confirmKeys(control));
      if (key === "backup_native_parallel") Object.assign(control, {min: 1, max: 5});
      if (key === "default_config_manage") control.addEventListener("change", () => confirmDefaults(control));
      if (key === "default_config_passwords_store") {   // greyed out while default configurations are not managed
        control.disabled = !settingsInputs.default_config_manage.checked;
        control.addEventListener("change", e => confirmDefaultPasswords(control, e.isTrusted));
      }
      if (key === "ha_install_event") control.addEventListener("change", () => confirmInstallEvent(control));
      if (key === "ha_sensor_details" || key === "ha_install_event") {   // greyed out while the sensors are off in the form (tick kept)
        const sensors = settingsInputs.ha_sensors;
        control.disabled = !sensors.checked; sensors.addEventListener("change", () => { control.disabled = !sensors.checked; });
      }
      // One block per option: name with help icon, control (and the live warning of
      // the download base URL). On wide screens the block is "display: contents", so the
      // name/control grid is unchanged. The help text is a tooltip of the name and the
      // icon; it stays in the page (visually hidden) as description of the control.
      const [info, help] = optionHelp(lab, id, label, desc);
      control.setAttribute("aria-describedby", help.id);
      let warn = null, suggest = null;
      if (key === "download_base_url") {   // live hints while typing (address, port), no blocking
        warn = el("div", null, "desc warnc"); warn.id = id + "-warn"; warn.setAttribute("role", "status");
        // Note under the field while it still holds the suggested address
        const suggested = !o[key] && control.value;
        suggest = el("div", SUGGESTION_NOTE, "desc"); suggest.id = id + "-suggest";
        const portInput = settingsInputs.host_port;   // its field comes first in the card
        const update = () => {
          warn.textContent = [lanHint(control.value.trim()), portHint(control.value.trim(), portInput)].filter(Boolean).join(" ");
          warn.hidden = !warn.textContent;
          suggest.hidden = !(suggested && control.value === suggested);
        };
        control.addEventListener("input", update); if (portInput) portInput.addEventListener("input", update); update();
        control.setAttribute("aria-describedby", `${help.id} ${warn.id} ${suggest.id}`);
      }
      const note = key === "host_port" ? el("div", hostPortNote(o), "desc set-note")
        : key === "keep_installed" ? el("div", installedNote(o.installed_versions), "desc set-note")
        : key === "backup_keep" ? el("div", backupsNote(ui.state && ui.state.backup_totals), "desc set-note")
        : key === "ha_sensors" ? haSensorsNote()
        : key === "ha_sensor_details" ? el("div", t("The device names then also appear in Home Assistant and its history."), "desc set-note") : null;
      form.append(box("div", `set-field t-${type}`, box("div", "set-name", lab, info), box("div", "set-control", control), help, warn, suggest, note));
      if (key === "download_base_url") form.append(connectionRow(control));   // "Test connection" and the last result
    }
    return card(null, t(group), box("div", "card-body", form));
  });
  followPort(settingsInputs.host_port, settingsInputs.download_base_url);
  cards.unshift(passwordsCard(), deviceSettingsCard());   // Device Passwords first, then Device Settings
  cards.push(languageCard());       // Display last
  // The common save area twice in the same state: above the cards (right; phones: full
  // width over the first card) and below them. The hint shows only while something changed.
  const areas = ["form-actions-top", "form-actions"].map(cls => {
    const save = el("button", t("Save settings"), "primary"); save.onclick = () => saveOptions();
    const dirty = el("span", t("Unsaved changes"), "unsaved"); dirty.hidden = true;
    return box("div", cls, dirty, save);
  });
  const markDirty = () => { const clean = !settingsDirty(); for (const area of areas) area.firstChild.hidden = clean; };
  const wrap = box("div", "settings-grid");
  settingsCards = cards; layoutSettings(wrap);
  wrap.addEventListener("input", markDirty); wrap.addEventListener("change", markDirty); wrap.addEventListener("click", () => setTimeout(markDirty));
  $("settings-form").replaceChildren(areas[0], wrap, areas[1], changelogNote());
  markDirty();   // a suggested download base URL is an unsaved change
}
/** True while the form of the Settings tab holds a change that is not saved (the state of
 *  "Unsaved changes"); false while the form is still loading. */
export function settingsDirty() { return !!ui.options && "base_color" in settingsInputs && Object.keys(optionChanges()).length > 0; }
/** Dialog "Unsaved changes" before a step that would drop the changes of the form: leaving
 *  the Settings tab (next.go switches to next.view) or a new language (next.language, the
 *  page reloads). "Discard" takes the step without saving; the blue "Save" runs the normal
 *  save flow and takes the step after it; the X and Escape stay on the tab with the changes. */
export function confirmLeave(next) {
  const go = () => { closeModal(); if (next.language) setLanguage(next.language); else next.go(); };
  modal(t("Unsaved changes"), [el("p", t("The settings are not saved yet."))],
    [{text: t("Discard"), action: go}, {text: t("Save"), kind: "primary", action: () => saveOptions(next)}]);
}
/** Popup when "Allow downgrades" is ticked: the red downgrade warning; the red "Enable"
 *  needs the tick "I understand the risk". Cancel, the X and Escape take the tick back.
 *  Like every option it applies only after saving. */
function confirmDowngrades(control) {
  const [ack, ackLabel] = checkbox(t("I understand the risk"));
  const untick = () => { control.checked = false; control.dispatchEvent(new Event("change", {bubbles: true})); closeModal(); };
  modal(t("Allow downgrades?"), [downgradeWarning(), ackLabel, el("p", t("Applies only after saving."), "hint")],
    [{text: t("Cancel"), cancel: true, action: untick}, {text: t("Enable"), kind: "danger", action: closeModal}], "history");
  ackGate(ack);
}
/** Popup when "Start installations with an event" is ticked: what the event installs; the red
 *  "Enable" needs the tick that names the risk. Cancel, the X and Escape take the tick back.
 *  Applies only after saving. */
function confirmInstallEvent(control) {
  if (!control.checked || ui.options.ha_install_event) return;   // off, or back to the saved value: nothing to confirm
  const [ack, ackLabel] = checkbox(
    t("Any Home Assistant automation or script can then start installations without asking again. Only stable updates from “Updates Available” are installed."),
  );
  const untick = () => { control.checked = false; control.dispatchEvent(new Event("change", {bubbles: true})); closeModal(); };
  modal(t("Start installations with an event?"), [
    el("p", t("The event “{event}” then installs every update whose file is ready. The devices restart during the installation.", {event: INSTALL_EVENT})),
    ackLabel, el("p", t("Applies only after saving."), "hint")],
  [{text: t("Cancel"), cancel: true, action: untick}, {text: t("Enable"), kind: "danger", action: closeModal}], "chip");
  ackGate(ack);
}
/** Popup when "Store keys of device backups" is switched: on – what storing means (blue
 *  "Store keys"); off – the stored keys are deleted with the save and the schedules of device
 *  backups are paused (red "Delete keys"). Cancel, the X and Escape take the change back.
 *  Like every option it applies only after saving. */
function confirmKeys(control) {
  const undo = () => { control.checked = !control.checked; control.dispatchEvent(new Event("change", {bubbles: true})); closeModal(); };
  if (control.checked === !!ui.options.backup_keys_store) return;   // back to the saved value: nothing to confirm
  if (control.checked) {
    modal(t("Store keys of device backups?"), [
      el("p",
        t("From now on the key of every device backup is stored encrypted in this app, like the device passwords. Device backups can then also run in schedules, and “Show key” shows a key again.")),
      warnBox([
        t("Anyone who can read the data of this app can decrypt the keys, and with a backup file read the whole device backup, including the Wi-Fi password."),
        t("The keys of earlier device backups were shown in the result of their run and are not stored; only new backups are covered.")])],
    [{text: t("Cancel"), cancel: true, action: undo}, {text: t("Store keys"), kind: "primary", action: closeModal}], "key");
    return;
  }
  modal(t("Stop storing keys?"), [
    el("p",
      t("The stored keys of all device backups will be deleted when you save the settings. These backups can then only be restored with a key you saved yourself.")),
    warnBox([
      t("Schedules with the backup type “Device backup (native)” are paused (“No device backup without stored keys”). “Show key” disappears."),
    ], true)],
  [{text: t("Cancel"), cancel: true, action: undo}, {text: t("Delete keys"), kind: "danger", action: closeModal}], "key");
}
let storeBeforeOff = null;   // tick of "Store passwords …" before Manage was unticked (back with Manage)
/** Popup when "Manage default configurations" is switched: on – what a default configuration
 *  means (yellow box) and the tick that also stores their passwords (sets "Store passwords of
 *  default configurations"), blue "Turn on"; off – "Store passwords …" goes off with it, and
 *  while passwords are stored a red "Delete passwords" confirms that they are deleted with the
 *  save. Cancel, the X and Escape take the change back; ticking Manage again before the save
 *  also gives "Store passwords …" its tick back. Applies only after saving. */
function confirmDefaults(control) {
  const store = settingsInputs.default_config_passwords_store, o = ui.options, before = store.checked;
  store.disabled = !control.checked;
  if (control.checked === !!o.default_config_manage) {   // back to the saved value: nothing to confirm
    if (control.checked && storeBeforeOff !== null && store.checked !== storeBeforeOff) {   // its tick comes back too
      store.checked = storeBeforeOff; store.dispatchEvent(new Event("change", {bubbles: true}));
    }
    storeBeforeOff = null;
    return;
  }
  const undo = () => {
    store.checked = before; control.checked = !control.checked; control.dispatchEvent(new Event("change", {bubbles: true})); closeModal();
  };
  if (!control.checked) {
    storeBeforeOff = before; store.checked = false;
    if (!(o.default_config_passwords_store && o.default_config_manage)) return;
    modal(t("Stop managing default configurations?"), [
      el("p", t("The default configurations stay on the Shellys and are still shown. The stored passwords of all default configurations will be deleted when you save the settings.")),
      warnBox([t("Without its password only a reset to the true factory settings on the device itself removes a default configuration.") + " " + resetHow()],
        true)],
    [{text: t("Cancel"), cancel: true, action: undo}, {text: t("Delete passwords"), kind: "danger", action: closeModal}], "fileCog");
    return;
  }
  const [tick, tickLabel] = checkbox(t("Also store these passwords in this app (encrypted, like the device passwords)"), store.checked);
  modal(t("Manage default configurations?"), [
    el("p", t("From now on the Devices tab offers “Default configuration” for every Shelly that supports it (firmware 2.2.0 and later).")),
    warnBox([t("A default configuration stays on the Shelly: after a factory reset the device comes back with that setup, including the Wi-Fi access data."),
      t("It is protected by its own password. Without that password only a reset to the true factory settings on the device itself removes it.")
        + " " + resetHow()]),
    tickLabel, el("p", t("Can be changed at any time with the setting “Store passwords of default configurations”."), "hint")],
  [{text: t("Cancel"), cancel: true, action: undo}, {text: t("Turn on"), kind: "primary", action: () => {
    store.checked = tick.checked; store.dispatchEvent(new Event("change", {bubbles: true})); closeModal();
  }}],
  "fileCog");
}
/** Popup when "Store passwords of default configurations" is switched: on while no passwords
 *  are stored – they are stored encrypted in this app (yellow box, blue "Store passwords");
 *  off while passwords are stored – they are deleted with the save (red "Delete passwords").
 *  Cancel, the X and Escape take the change back. byUser: ticked by the user; a tick set by
 *  "Manage default configurations?" (its own tick) or given back with Manage is not asked again.
 *  Applies only after saving. */
function confirmDefaultPasswords(control, byUser) {
  const o = ui.options, stored = !!(o.default_config_passwords_store && o.default_config_manage);
  if (control.checked === stored) return;   // back to the saved value: nothing to confirm
  const undo = () => { control.checked = !control.checked; control.dispatchEvent(new Event("change", {bubbles: true})); closeModal(); };
  if (control.checked) {
    if (!byUser) return;
    modal(t("Store passwords of default configurations?"), [
      el("p", t("From now on the passwords of default configurations are stored encrypted in this app, like the device passwords.")),
      el("p", t("Replacing or removing a default configuration then uses its stored password automatically.")),
      warnBox([t("Anyone who can read the data of this app can decrypt the stored passwords.")])],
    [{text: t("Cancel"), cancel: true, action: undo}, {text: t("Store passwords"), kind: "primary", action: closeModal}], "fileCog");
    return;
  }
  modal(t("Stop storing passwords?"), [
    el("p", t("The stored passwords of all default configurations will be deleted when you save the settings. Replacing or removing a default configuration then asks for its password again.")),
    warnBox([t("Without its password only a reset to the true factory settings on the device itself removes a default configuration.") + " " + resetHow()],
      true)],
  [{text: t("Cancel"), cancel: true, action: undo}, {text: t("Delete passwords"), kind: "danger", action: closeModal}], "fileCog");
}
// Columns of the Settings tab: the cards fill independent stacks from left to right (card
// n goes to stack n mod columns), so the cards of a column follow each other without the
// gaps of shared row heights. Three columns from 1600 px, two from 1168 px (two cards of
// at least 560 px), else one. A changed width moves the same card elements: typed values stay.
const SETTINGS_THREE = matchMedia("(min-width:1600px)"), SETTINGS_TWO = matchMedia("(min-width:1168px)");
let settingsCards = [];
/** Distribute the settings cards over the column stacks of the grid element. */
function layoutSettings(wrap) {
  const n = SETTINGS_THREE.matches ? 3 : SETTINGS_TWO.matches ? 2 : 1;
  const stacks = Array.from({length: n}, () => box("div", "set-stack"));
  settingsCards.forEach((card, i) => stacks[i % n].append(card));
  wrap.replaceChildren(...stacks);
}
for (const query of [SETTINGS_THREE, SETTINGS_TWO]) {
  query.addEventListener("change", () => { const wrap = document.querySelector(".settings-grid"); if (wrap) layoutSettings(wrap); });
}
// Path of this app's page in Home Assistant (server: slug from the Supervisor); the list
// of apps until it is known
const APP_LIST_PAGE = "/config/apps";
let appPage = APP_LIST_PAGE;
/** Last line of the tab: where the changelog is – the info card of the app page in
 *  Home Assistant has the link "Changelog" next to the version. The link opens the
 *  page in the whole window (the app runs in a frame of Home Assistant). */
function changelogNote() {
  const link = el("a", t("app page in Home Assistant")); link.href = appPage; link.target = "_top"; link.id = "set-changelog";
  if (appPage === APP_LIST_PAGE) api("api/settings/app-page").then(r => { appPage = r.url; link.href = appPage; }).catch(() => {});
  return box("p", "hint set-changelog", t("What changed in each version: open the"), " ", link, " ", t("and choose “Changelog” next to the version."));
}
/** Editable list of host + fingerprint rows. */
function pinsEditor(pins) {
  const wrap = el("div", null, "pins"), rows = el("div"); rows.style.flexDirection = "column";
  const addRow = (host = "", sha = "") => {
    const h = input("text", {value: host, placeholder: t("host, e.g. updates.shelly.cloud")});
    const s = input("text", {value: sha, placeholder: t("SHA-256 AB:CD:…"), className: "mono"});
    h.setAttribute("aria-label", t("Host")); s.setAttribute("aria-label", t("SHA-256 fingerprint"));
    const row = box("div", null, h, s, iconButton("delete", t("Remove entry"), () => row.remove(), "red"));
    rows.append(row);
  };
  pins.forEach(p => addRow(p.host, p.sha256));
  const add = el("button", t("Add entry")); add.type = "button"; add.onclick = () => addRow();
  wrap.append(rows, box("div", null, add));
  wrap.values = () => [...rows.children].map(r => { const [h, s] = r.querySelectorAll("input"); return {host: h.value.trim().toLowerCase(), sha256: s.value.trim()}; })
    .filter(p => p.host || p.sha256);
  return wrap;
}
/** Changed options compared with the loaded values. */
function optionChanges() {
  const o = ui.options, changes = {};
  for (const [key, , type] of OPTION_FIELDS) {
    const input = settingsInputs[key];
    let value;
    if (type === "port" && !o.host_port_known) continue;   // not readable: cannot be changed here
    if (type === "bool") value = input.checked;
    else if (type === "number") value = Number(input.value);
    else if (type === "port") value = input.value.trim() === "" ? null : Number(input.value);
    else if (type === "pins") value = input.values();
    else if (type === "color") value = input.querySelector("input:checked").value;
    else value = input.value.trim();
    // A missing optional switch (allow_downgrade, beta_firmware) counts as off
    const old = type === "pins" ? o[key] || [] : type === "text" || type === "port" ? o[key] ?? (type === "port" ? null : "") :
      type === "bool" ? !!o[key] : o[key];
    if (JSON.stringify(value) !== JSON.stringify(old)) changes[key] = value;
  }
  return changes;
}
// Options that apply without a restart of the app (server: app_options.NO_RESTART): a save
// that changes only these keeps the app running and the page open
const NO_RESTART = new Set(["base_color", "backup_keys_store", "backup_native_parallel", "default_config_manage", "default_config_passwords_store",
  "ha_sensors", "ha_sensor_details", "ha_install_event"]);
// Waiting for the restart after "Save settings": poll interval, time after which any
// answer reloads the page (restart not noticed), poll interval after that time (ms)
const RESTART_POLL = 500, RESTART_GIVE_UP = 60000, RESTART_SLOW_POLL = 2000;
/** Collect changed options, confirm, save and wait for the app restart (none if only
 *  options without a restart changed: the form then shows the saved options again).
 *  next (from "Unsaved changes", see confirmLeave): the step that follows the save – without
 *  a restart it runs at once; with a restart the new language is stored before and the page
 *  reloads in it on the Settings tab, or it opens next.view after the reload. Cancel stays
 *  on the tab with the changes. */
function saveOptions(next) {
  const changes = optionChanges();
  if (!Object.keys(changes).length) { message(t("Settings"), t("Nothing changed.")); return; }
  const names = Object.keys(changes).map(k => t(OPTION_FIELDS.find(f => f[0] === k)[1]));
  const restart = Object.keys(changes).some(k => !NO_RESTART.has(k));
  const port = "host_port" in changes ? el("p", t("The app restarts with port {port}. Before that it checks that no other program on the Home Assistant host uses this port. If the app does not come back, reset the port in the Configuration tab of the app (Network).", {port: changes.host_port}), "warnbox") : null;
  const note = restart ? el("p", t("The app restarts to apply the settings; this page reconnects automatically."), "hint") : null;
  modal(t("Save settings?"), [el("p", t("Changed: ") + names.join(", ")), port, note].filter(Boolean),
    [{text: t("Cancel")}, {text: restart ? t("Save & restart") : t("Save"), kind: "primary", action: () => guarded(t("Save settings?"), undefined, async () => {
      // Options switched off (some delete stored keys or passwords, see their popups) are confirmed on the server too
      const r = await api("api/settings", Object.values(changes).includes(false) ? {...changes, confirm: true} : changes);
      if (!r.changed.length) { message(t("Settings"), t("Nothing changed.")); return; }
      ui.options = {...ui.options, ...changes};   // saved: the form no longer counts as changed (also while the app restarts)
      if (!r.restarting) {
        closeModal(); renderSettings(); toast(t("Settings saved"));
        if (next && next.language) setLanguage(next.language);
        else if (next) next.go();
        return;
      }
      if (next && next.language) storeLanguage(next.language);
      modal(t("Settings saved"), [el("p", t("The app is restarting …"), "hint")], []);
      waitForRestart(next && next.view);
    })}]);
}
/** Poll until the restarted app answers with a new start mark ("start_id" of the state),
 *  then reload the page on the Settings tab or the given tab (marker "#<tab>" in the
 *  address, removed again at the start, see main.js). After 60 s without a new mark the
 *  page reloads as soon as the app answers at all, and asks less often. */
function waitForRestart(view = "settings") {
  try { history.replaceState(null, "", "#" + view); } catch (e) { /* page opens on Devices */ }
  const before = ui.state && ui.state.start_id;
  const started = Date.now();
  const probe = async () => {
    const late = Date.now() - started > RESTART_GIVE_UP;
    try {
      const s = await api("api/state");
      if (s.start_id !== before || late) { location.reload(); return; }
    } catch (e) { /* restarting: no answer yet */ }
    setTimeout(probe, late ? RESTART_SLOW_POLL : RESTART_POLL);
  };
  setTimeout(probe, RESTART_POLL);
}

// ---------------------------------------------------------------- Firmware store and backups: export / import
// The firmware store (readable folders per generation and firmware ID) and the backups of
// the device settings (Backups/<id>.sfmb, encrypted) each move to another Home
// Assistant instance as one ZIP file with manifest.json and SHA256SUMS.txt. The app
// generates the export password and shows it once; it seals the file (HMAC over the
// manifest with every SHA-256): the import checks that nothing was changed. Both use the
// same dialogs; TRANSFERS holds what differs.
/** Block "Firmware store" (card "Firmware & Storage") or "Backup store" (card "Backups")
 *  with the Export and Import buttons (full width of the card, between the options). */
function transferBlock(kind) {
  const k = TRANSFERS[kind];
  const ex = el("button", null, "icon-text sm"); ex.append(icon("exportIcon"), " " + k.exportLabel); ex.id = k.id + "-export";
  const im = el("button", null, "icon-text sm"); im.append(icon("importIcon"), " " + k.importLabel); im.id = k.id + "-import";
  ex.onclick = () => exportDialog(kind); im.onclick = () => importDialog(kind);
  const block = box("div", "set-store", el("div", k.name, "set-store-name"), el("p", k.hint, "hint"), box("div", "store-btns", ex, im));
  block.id = k.id + "-block";
  return block;
}
// Base colour of the app (option base_color): the server writes the saved value into the
// root element (data-base-color, see style.css); a dot of the card Display previews its colour
// there at once. Saving keeps it; leaving the tab without saving ("Discard" in the dialog
// "Unsaved changes") or rendering the form again from the saved options shows the saved
// colour again.
const BASE_COLORS = [["default", t("Default")], ["blue", t("Blue")], ["teal", t("Teal")], ["green", t("Green")],
  ["violet", t("Violet")], ["orange", t("Orange")]];
let savedBase = document.documentElement.dataset.baseColor;
const showBase = value => { document.documentElement.dataset.baseColor = value; };
/** Show the saved base colour again (the Settings tab is left). */
export function resetBaseColor() { if (savedBase) showBase(savedBase); }
/** Row "Base colour": one radio group of round swatches (name as accessible name and tooltip),
 *  the name of the chosen one after the dots. */
function baseColorRow() {
  const [, english, , descEn] = OPTION_FIELDS.find(f => f[0] === "base_color");
  const label = t(english), desc = t(descEn), id = "opt-base_color";
  const lab = el("label", label); lab.id = id + "-label";
  const [info, help] = optionHelp(lab, id, label, desc);
  const group = box("div", "swatches"); group.id = id;
  group.setAttribute("role", "radiogroup"); group.setAttribute("aria-labelledby", lab.id); group.setAttribute("aria-describedby", help.id);
  const current = savedBase || "default", name = el("span", "", "swatch-name"); name.setAttribute("aria-hidden", "true");
  for (const [code, text] of BASE_COLORS) {
    const dot = input("radio", {name: "base-color", value: code, checked: code === current});
    labelTip(dot, text);
    dot.addEventListener("change", () => { showBase(code); name.textContent = text; });
    if (dot.checked) name.textContent = text;
    group.append(box("label", "swatch", dot));
  }
  group.append(name);
  settingsInputs.base_color = group;
  return box("div", "set-field t-color", box("div", "set-name", lab, info), box("div", "set-control", group), help);
}
/** Row "Action icons": the button "Choose icons" opens the list "Action icons" of the Devices
 *  tab (devices.js; kept in this browser, applies at once, not part of the form). */
function actionIconsRow() {
  const label = t("Action icons"), id = "set-action-icons";
  const desc = t("Which icons the Devices tab shows for every device, and in which order: in the column “Action” on wide screens, as buttons in the details of a tile on phones. Kept in this browser only.");
  const lab = el("label", label); lab.htmlFor = id;
  const [info, help] = optionHelp(lab, id, label, desc);
  const choose = el("button", null, "icon-text sm"); choose.type = "button"; choose.id = id; choose.append(icon("tune"), " " + t("Choose icons"));
  choose.setAttribute("aria-haspopup", "true"); choose.setAttribute("aria-expanded", "false"); choose.setAttribute("aria-describedby", help.id);
  choose.onclick = () => openActionChooser(choose);
  return box("div", "set-field t-button", box("div", "set-name", lab, info), box("div", "set-control", choose), help);
}
/** Card "Display": language of this page (stored in this browser only), the base colour
 *  of the app (an app option, saved with "Save settings") and the action icons of the
 *  Devices tab (kept in this browser only). */
function languageCard() {
  const auto = LANGUAGES.find(l => l[0] === autoLanguage)[1];
  const select = selectList(LANGUAGES.map(([code, name]) => [code, code === "auto" ? t("Same as Home Assistant ({language})", {language: auto}) : name]),
    languageChoice());
  select.id = "set-language";
  // A new language reloads the page: with unsaved changes the dialog asks first; the
  // selection shows the language of the page until the new one applies
  select.onchange = () => {
    const language = select.value;
    if (!settingsDirty()) { setLanguage(language); return; }
    select.value = languageChoice(); confirmLeave({language});
  };
  const lab = el("label", t("Language")); lab.htmlFor = select.id;
  return card(null, t("Display"), box("div", "card-body",
    box("div", "form", box("div", "set-field t-select", box("div", "set-name", lab), box("div", "set-control", select)), baseColorRow(),
      actionIconsRow()),
    el("p", t("The language applies at once and only in this browser – no “Save settings” needed. The base colour is saved with “Save settings” for all browsers; the action icons are kept in this browser only. The activity log, texts the Shelly itself sends and the documentation stay English."), "hint lang-note")));
}
/** Settings card that opens the dialog for passwords of multiple devices. */
function passwordsCard() {
  const pw = el("button", null, "icon-text sm"); pw.append(icon("lock"), " " + t("Device passwords")); pw.id = "set-passwords"; pw.onclick = bulkPasswords;
  return card(null, t("Device Passwords"), box("div", "card-body",
    el("p", t("Store the existing password or set a new one on multiple devices in one step (each device is set, verified and stored on its own)."), "hint"),
    box("div", "store-btns", pw)));
}
/** Settings card that opens the dialog "Device settings": one setting on multiple devices
 *  (device-settings.js; nothing preset). */
function deviceSettingsCard() {
  const b = el("button", null, "icon-text sm"); b.append(icon("tune"), " " + t("Device settings")); b.id = "set-device-settings";
  b.onclick = () => bulkSettings();
  return card(null, t("Device Settings"), box("div", "card-body",
    el("p", t("Apply one setting to multiple devices in one step: NTP server, eco mode, cloud, Bluetooth, websocket debug log, access point off or HTTPS certificates (each device is set and read back on its own)."), "hint"),
    box("div", "store-btns", b)));
}
// The seal proves that the file was not changed since the export, not who created it: a
// warning in step 1 of each import, every new file or backup is stored as "Imported"
const IMPORT_OWN = t("Import only a store you exported yourself. The password proves that the file was not changed after the export – it does not prove who created it. A file from someone else can contain manipulated firmware.");
const BACKUPS_OWN = t("Import only backups you exported yourself. The password proves that the file was not changed after the export – it does not prove who created it. A file from someone else can contain manipulated settings, scripts or webhooks.");
const IMPORT_MARK = t("Every file is stored as “Imported”, whatever the export says about its source. An imported file is used for an update only once the Shelly update server offers exactly this file (same SHA-256, Gen2+ only); it then counts as downloaded. While Shelly cannot be reached, imported files are offered only for a manual installation at your own risk.");
const BACKUPS_MARK = t("Every new backup is stored encrypted with the key of this app and marked “Imported”; a backup marked “Kept” in the export stays kept. Backups already stored are left as they are, nothing is changed on the devices.");
// What differs between the two transfers: block and button texts, API path, dialog titles,
// the value list of the export, the hint and the warning of import step 1, step 2
const TRANSFERS = {
  firmware: {
    id: "store", name: t("Firmware store"), exportLabel: t("Export firmware"), importLabel: t("Import firmware"), api: "api/firmware",
    hint: t("Move the complete firmware store to another Home Assistant instance: export it as one ZIP file (sealed with a password) and import it there. The backups have their own export in the card “Backups”; device passwords are not exported."),
    exportTitle: t("Export firmware"), importTitle: t("Import firmware"),
    exportValues: x => [[t("Files"), t("{files} ({downloads} downloaded, {uploads} uploaded, {imports} imported)",
      {files: x.files, downloads: x.downloads, uploads: x.uploads, imports: x.imports || 0})], [t("Size"), mb(x.size)]],
    exported: t("The export is being created – your browser downloads it in a moment. Damaged stored files are left out (see the log)."),
    choose: t(
      "Choose a file created by “Export firmware” of this app and enter its export password. The file is checked completely before anything is stored."),
    own: IMPORT_OWN, summary: firmwareSummary,
  },
  backups: {
    id: "backup-store", name: t("Backup store"), exportLabel: t("Export backups"), importLabel: t("Import backups"), api: "api/backups/store",
    hint: t("Move all backups of the device settings (app and device backups, with their marks) to another Home Assistant instance: export them as one ZIP file (sealed with a password) and import them there. The keys of device backups are not exported."),
    exportTitle: t("Export backups"), importTitle: t("Import backups"),
    exportValues: x => [[t("Backups"), tn(x.backups, "{n} backup of device settings", "{n} backups of device settings") +
      (x.native_backups ? " · " + tn(x.native_backups, "1 device backup", "{n} device backups") : "")], [t("Size"), fmtSize(x.size)]],
    exported: t("The export is being created – your browser downloads it in a moment. Damaged backups are left out (see the log)."),
    choose: t("Choose a file created by “Export backups” of this app (or a firmware store export of an earlier version that holds backups) and enter its export password. The file is checked completely before anything is stored."),
    own: BACKUPS_OWN, summary: backupsSummary,
  },
};
/** Export: the server generates the password (shown only here) and a download link
 *  (see awaitDownload); "Export" is enabled after "I have saved the password". The backup
 *  export offers the stored keys of its device backups. */
async function exportDialog(kind) {
  const k = TRANSFERS[kind], title = k.exportTitle;
  const x = await stepAnswer(title, "exportIcon", () => api(`${k.api}/export`, {}));
  if (!x) return;
  const prepared = Date.now();
  const [out, copy] = passwordCopy(x.password, t("Export password"), "mono");
  const [ack, ackLabel] = checkbox(t("I have saved the password"));
  modal(title, [
    valueList([...k.exportValues(x), [t("File"), x.filename]]),
    field(t("Export password (generated, shown only now)"), box("div", "pw-row", out, copy)),
    el("div", t("The password seals the file: the import checks that no file and no entry was changed. It is not stored anywhere – the file cannot be imported without it."), "warnbox"),
    x.native_backups ? storedKeys() : null,
    ackLabel].filter(Boolean),
  [{text: t("Cancel")}, {text: t("Export"), kind: "primary", action: async () => {
    // A download through a link cannot show the answer of the server: an export known to be
    // expired is refused here at once, every other refusal comes from its status route
    if (Date.now() - prepared > x.expires_in * 1000) { message(title, t("Export expired – please start it again."), "error", "exportIcon"); return; }
    const sent = await awaitDownload(`${k.api}/export/${encodeURIComponent(x.token)}`, x.filename,
      {title, titleIcon: "exportIcon", waiting: t("Preparing the export …")});
    if (sent) modal(title, [messageBody(k.exported, "success")], undefined, "exportIcon");
  }}], "exportIcon");
  ackGate(ack);
}
/** Section of the backup export dialog: the export carries device backups without their
 *  keys; "Show stored keys" fetches the keys stored in this app (POST, never kept by the
 *  page) and lists them like the result of a run (device · date, copy icon, "Copy all"). */
function storedKeys() {
  const show = el("button", t("Show stored keys"), "small"); show.type = "button";
  const node = section(t("Keys of the device backups"),
    el("p", t("The export carries device backups but not their keys. Without its key a device backup cannot be restored after an import."), "hint"),
    show);
  show.onclick = async () => {
    show.disabled = true;
    let keys;
    try { keys = (await api("api/backups/keys", {})).keys; } catch (e) { show.disabled = false; toast(e.message, true); return; }
    show.replaceWith(...(keys.length ? [...keyList(keys, k => `${k.device} · ${fmt(k.at)}`),
      warnBox([t("The backups also contain the Wi-Fi passwords of the devices. Keep the keys and the files apart.")])]
      : [el("p", t("No keys of device backups are stored in this app."), "hint")]));
  };
  return node;
}
/** Import step 1 of the firmware store (kind "firmware") or the backups ("backups"):
 *  export file and its password; the file is uploaded and checked completely (seal, every
 *  file of its part) before anything is stored. A refused file brings back this step with
 *  the file, the password and the error. welcome (the first-start dialog): {back() – Cancel
 *  returns there, done(text, tone) – the result goes there}; the import then leaves the
 *  first-start question open (keep_first_start). */
export function importDialog(kind, welcome) {
  const k = TRANSFERS[kind], max = (ui.state && ui.state.import_max_mb) || 100;
  const file = input("file", {accept: ".zip,application/zip"}), pw = filePassword(t("XXXX-XXXX-XXXX-XXXX-XXXX")), error = formError();
  const content = [
    el("p", k.choose, "hint"),
    field(t("Export file (.zip, max. {max} MB – see “Max. import size”)", {max}), file),
    field(t("Export password"), pw),
    el("div", k.own, "warnbox"), error.line];
  const back = welcome ? welcome.back : undefined;
  const form = () => modal(k.importTitle, content, [{text: t("Cancel"), cancel: true, action: back},
    {text: t("Check file"), kind: "primary", action: async () => {
    const f = file.files[0];
    if (!f) { error.show(t("No file chosen.")); return; }
    if (f.size > max * 1048576) { error.show(t("The file is larger than the maximum import size ({max} MB). Raise “Max. import size” in the settings first.", {max})); return; }
    if (!pw.value.trim()) { error.show(t("Enter the export password.")); return; }
    await checkImport(k, f, pw.value, text => { form(); error.show(text); }, welcome);
  }}], "importIcon");
  form();
}
/** Upload and check; shows the summary, or refused(error). The staged file is discarded after an
 *  error and when the dialog was closed meanwhile (nothing opens then). */
async function checkImport(k, f, password, refused, welcome) {
  const status = el("p", t("Uploading {name} ({size}) …", {name: f.name, size: mb(f.size)}), "hint");
  modal(k.importTitle, [status], [], "importIcon");
  const open = dialogStep();
  let token = null;
  const discard = () => { if (token) api(`${k.api}/import/cancel`, {token}).catch(() => {}); };
  try {
    token = (await uploadFile(f, `${k.api}/import`, (sent, total) => {
      status.textContent = sent < total ? t("Uploading {name} … {percent} %", {name: f.name, percent: Math.floor(sent * 100 / total)}) : t("Checking {name} …", {name: f.name});
    })).token;
    const checked = open() ? await api(`${k.api}/import/check`, {token, password}) : null;
    if (open()) k.summary(k, token, f, checked, welcome); else discard();
  } catch (e) {
    discard();
    if (open()) refused(e.message);
  }
}
/** Import step 2 of both kinds: the checked content, the trust tick and the import button
 *  (enabled only after the tick: the seal proves no origin); result(answer) gives [text,
 *  tone] of the confirmed import. Cancel discards the staged file. */
function importStep2(k, token, content, label, result, welcome) {
  const title = k.importTitle;
  const cancel = async () => {
    await api(`${k.api}/import/cancel`, {token}).catch(() => {});
    if (welcome) welcome.back(); else closeModal();
  };
  const [ack, ackLabel] = checkbox(t("I created this export myself or I trust its source"));
  modal(title, [...content.filter(Boolean), ackLabel],
    [{text: t("Cancel"), cancel: true, action: cancel}, {text: label, kind: "primary", action: () => guarded(title, "importIcon", async () => {
      const [text, tone] = result(await api(`${k.api}/import/confirm`, {token, acknowledged: ack.checked, keep_first_start: !!welcome}));
      if (welcome) welcome.done(text, tone); else message(title, text, tone, "importIcon");
    })}], "importIcon");
  ackGate(ack);
}
const IMPORT_GROUPS = [["new", t("new – will be stored as “Imported”"), "p-uptodate"], ["same", t("already stored – data added if missing"), ""],
  ["conflict", t("conflict – stored file kept"), "p-available"]];
/** Import step 2 of the firmware store: result of the check as counts; every group can be
 *  expanded, conflicts are expanded from the start. Nothing is stored before "Import". The
 *  backups of a combined export of an earlier version are left out (named here). */
function firmwareSummary(k, token, f, r, welcome) {
  // The source named in the export is only its creator's claim: it is not shown
  const line = e => `${e.type} ${e.version}${e.gen === 1 ? " (Gen1)" : ""}` + (e.note ? ` – ${e.note}` : "");
  const groups = IMPORT_GROUPS.map(([key, label, cls]) => {
    const rows = r[key] || [], d = el("details");
    d.open = key === "conflict" && rows.length > 0;
    d.append(box("summary", "imp-sum", el("span", String(rows.length), "pill " + cls), " " + label),
      rows.length ? box("ul", "imp-list", ...rows.map(e => el("li", line(e)))) : el("p", t("none"), "hint"));
    return d;
  });
  const n = r.new.length, label = n ? tn(n, "Import 1 file", "Import {n} files") : t("Finish import");
  importStep2(k, token, [
    messageBody(tn(r.files, "Seal and the file checked – nothing was changed since the export.", "Seal and all {n} files checked – nothing was changed since the export."), "success"),
    valueList([[t("File"), f.name], [t("Exported"), r.exported ? fmt(r.exported) : "–"], [t("Size"), mb(r.size)]]),
    section(t("Result"), box("div", "imp-groups", ...groups)),
    r.backups_skipped ? el("p", tn(r.backups_skipped,
      "The file also holds 1 backup (export of an earlier version). It is not imported here – use “Import backups” in the card “Backups”.",
      "The file also holds {n} backups (export of an earlier version). They are not imported here – use “Import backups” in the card “Backups”."), "hint") : null,
    el("p", IMPORT_MARK, "hint")], label, c => {
    const parts = [tn(c.stored, "1 new file stored as “Imported”", "{n} new files stored as “Imported”")];
    if (c.updated) parts.push(tn(c.updated, "data added to 1 stored file", "data added to {n} stored files"));
    if (c.conflicts) parts.push(tn(c.conflicts, "1 conflict – the stored files were kept", "{n} conflicts – the stored files were kept"));
    if (c.backups_skipped) parts.push(tn(c.backups_skipped, "1 backup left out", "{n} backups left out"));
    return [parts.join(", ") + ".", c.conflicts ? "warning" : "success"];
  }, welcome);
}
/** Import step 2 of the backups: counts of the checked file (in the file, new). The
 *  firmware of a combined export of an earlier version is left out (named here). */
function backupsSummary(k, token, f, r, welcome) {
  const n = r.backups_new || 0, label = n ? tn(n, "Import 1 backup", "Import {n} backups") : t("Finish import");
  importStep2(k, token, [
    messageBody(tn(r.backups, "Seal and the backup checked – nothing was changed since the export.",
      "Seal and all {n} backups checked – nothing was changed since the export."), "success"),
    valueList([[t("File"), f.name], [t("Exported"), r.exported ? fmt(r.exported) : "–"], [t("Size"), fmtSize(f.size)],
      [t("Backups"), t("{n} in the file · {new} new", {n: r.backups, new: n})]]),
    r.files_skipped ? el("p", tn(r.files_skipped,
      "The file also holds 1 firmware file (export of an earlier version). It is not imported here – use “Import firmware” in the card “Firmware & Storage”.",
      "The file also holds {n} firmware files (export of an earlier version). They are not imported here – use “Import firmware” in the card “Firmware & Storage”."), "hint") : null,
    el("p", BACKUPS_MARK, "hint")], label, c => {
    const parts = [tn(c.backups, "{n} backup of device settings imported", "{n} backups of device settings imported")];
    if (c.same) parts.push(tn(c.same, "1 already stored", "{n} already stored"));
    if (c.damaged) parts.push(tn(c.damaged, "1 damaged backup left out (see the log)", "{n} damaged backups left out (see the log)"));
    if (c.files_skipped) parts.push(tn(c.files_skipped, "1 firmware file left out", "{n} firmware files left out"));
    return [parts.join(", ") + ".", c.damaged ? "warning" : "success"];
  }, welcome);
}
