// Tab "Backups & Config": the stored backups of the device settings per Shelly, "Back up now",
// "Set default config" (default configurations of several devices, see default-config.js), download and import of
// single backups, and restoring a backup to its device (preview of the differences,
// confirmation, progress, result). The server reads, stores and writes (manager_backups);
// the page shows its lists and the state of its two jobs (run of several devices, restore).
import {
  $, ackGate, api, box, card, cardHead, cell, checkbox, checkLine, closeModal, collator, confirmDialog, copyText, deviceChoice, devUrl,
  dialogStep, diffTable, el, empty, emptyCard,
  filePassword, filterControl, fmt, fmtSize, formError, gateButton, guarded, icon, iconButton, input, matches, message,
  field, messageBody, modal, modalOpen, modelGen, passwordCopy, radio, searchText, searchTool, section, setTip, stepAnswer, t, tn,
  awaitDownload,
  selectList, toast, ui, uploadFile, valueList, warnBox,
} from "./core.js";
import {blockerText} from "./devices.js";
import {load, render} from "./main.js";
import {areaChoice} from "./overview.js";
import {RUN_KIND, openDefaultRun, openSetDefaultConfig, runProgress, runSummary} from "./default-config.js";
import {serverText} from "./server-texts.js";

// ---------------------------------------------------------------- Texts and small parts
// Reason of a backup: [label, tag class]; the automatic ones before a change are coloured
const REASONS = {manual: [t("Manual"), ""], update: [t("Before update"), "primary"], downgrade: [t("Before downgrade"), "primary"],
  schedule: [t("Schedule"), ""], restore: [t("Before restore"), "primary"], uploaded: [t("Uploaded"), ""]};
/** Label of the reason of a backup ("Manual", "Before update" …). */
export const reasonLabel = reason => (REASONS[reason] || [reason || "–"])[0];
// A device whose newest backup is older than this many days is listed by the filter "Older than 30 days"
const OLD_DAYS = 30;
// The dialog of a running job asks the server for its state this often
const POLL_MS = 1000;
/** What a backup contains ("Settings · 2 scripts · 3 schedules · 1 webhook"; Gen1:
 *  "Settings · 1 action"). */
function partsText(p) {
  if (!p) return "–";
  if (p.actions != null) return [t("Settings"), tn(p.actions, "{n} action", "{n} actions")].join(" · ");
  return [t("Settings"), tn(p.scripts ?? 0, "{n} script", "{n} scripts"), tn(p.schedules ?? 0, "{n} schedule", "{n} schedules"),
    tn(p.webhooks ?? 0, "{n} webhook", "{n} webhooks")].join(" · ");
}
/** What a backup contains: a device backup (native) is the complete backup of the device. */
const contentsText = b => b.kind === "native" ? t("Complete device backup") : partsText(b.parts);
const isNative = b => b.kind === "native";
/** "2026-11-22 03:30 · Schedule" of a backup. */
const backupText = b => `${fmt(b.at)} · ${reasonLabel(b.reason)}`;
/** Reason tag of a backup with its note (update: "1.4.0 → 1.5.0", schedule: its name)
 *  and the mark of an imported backup. */
function reasonTag(b) {
  const [label, cls] = REASONS[b.reason] || [b.reason || "–", ""];
  return box("span", "bk-why", el("span", label, "tag " + cls), b.note ? el("span", b.reason === "schedule" ? `“${b.note}”` : b.note, "sub") : null,
    b.imported && b.reason !== "uploaded" ? el("span", t("Imported"), "tag") : null, isNative(b) ? el("span", t("Device backup (native)"), "tag sev-success") : null);
}
/** Cell of a row; on phones a labelled line of the tile (data-label). */
const bkCell = (label, cls, ...nodes) => cell("bk-c " + cls, label, ...nodes);
/** Firmware of a backup. A Gen1 string ("20230913-114008/v1.14.0-gcb84623") is two parts that
 *  break right after its "/" (build date, then version) and shows the whole string as its tooltip. */
function fwText(fw) {
  const cut = fw ? fw.indexOf("/") + 1 : 0;
  if (!cut) return el("span", fw || "–", "nowrap");
  const node = box("span", "bk-ver", el("span", fw.slice(0, cut)), el("span", fw.slice(cut)));
  setTip(node, fw);
  return node;
}
/** Head of a dialog about one device: name and model left, an optional pill right. */
const deviceHead = (d, pill) => box("div", "bk-dhead", box("div", null, el("div", d.name, "name"), el("div", modelGen(d), "sub")),
  pill ? el("span", pill, "pill") : null);
/** Backups of a device that count for the limit ("n of N"): the kept ones do not. */
const counted = list => list.filter(b => !b.kept).length;
/** "7 of 10" and, if some are kept, "+ 2 kept". */
function storedText(list, keep) {
  const kept = list.length - counted(list);
  return t("{n} of {keep}", {n: counted(list), keep}) + (kept ? " " + t("+ {n} kept", {n: kept}) : "");
}

// ---------------------------------------------------------------- Data
/** Fetch the lists of the tab again and render. */
async function reloadBackups() {
  ui.backups = await api("api/backups");
  render(true);
}
/** Where a dialog returns to when it is done: the tab (dialog closed, lists fetched
 *  again) or the "Backups" dialog of a device. */
const toTab = async () => { closeModal(); try { await reloadBackups(); } catch (e) { toast(e.message, true); } };
/** A job runs that reads or writes devices: no second one is started meanwhile. */
const jobRunning = s => !!(s && ((s.backup_job && !s.backup_job.finished) || (s.restore && !s.restore.finished)));
/** Follow a job of the server while its dialog shows node: draw(state) is called with
 *  every fresh state until it returns true (the job ended) or the dialog shows something
 *  else. A failed request (app restarting, session renewed) is repeated. */
export async function follow(node, draw) {
  for (;;) {
    let s;
    try { s = await api("api/state"); } catch (e) { s = null; }
    if (!node.isConnected || !modalOpen()) return;
    if (s && draw(s)) return;
    await new Promise(resolve => { setTimeout(resolve, POLL_MS); });
  }
}

// ---------------------------------------------------------------- One backup (row)
/** One backup as a row: the tab and the "Backups" dialog of a device use the same rows.
 *  d: its device (id null: no longer listed – download and delete only); back: where
 *  the dialogs opened from the row return to. */
function backupRow(d, b, back) {
  const restore = el("button", t("Restore"), "small"); restore.onclick = () => openRestore(d, b, back);
  // A device backup of a device no longer listed can still go to another listed device of its model (the dialog offers them)
  if (!d.id && !isNative(b)) {
    restore.disabled = true; setTip(restore, t("The device of this backup is no longer listed – it can only be downloaded or deleted"));
  }
  const when = fmt(b.at);
  const keep = iconButton("pin", b.kept ? t("Kept – click to let it be removed automatically again") : t("Keep – never remove this backup automatically"),
    async () => {
      const open = dialogStep();   // a dialog opened or closed meanwhile stays as it is
      try { await api(`api/backups/${encodeURIComponent(b.id)}/keep`, {kept: !b.kept}); if (open()) await back(); else load(true); }
      catch (e) { toast(e.message, true); }
    }, "bk-keep" + (b.kept ? " on" : ""));
  keep.setAttribute("aria-pressed", String(!!b.kept));
  const row = box("div", "bk-item",
    bkCell("", "bk-date", el("span", when, "nowrap"), b.kept ? box("span", "bk-pin", icon("pin"), el("span", t("Kept"))) : null),
    bkCell(t("Reason"), "bk-reason", reasonTag(b)),
    bkCell(t("Firmware"), "bk-fw", fwText(b.fw)),
    bkCell(t("Contents"), "bk-parts", el("span", contentsText(b)), b.parts && b.parts.partial ? el("span", t("Actions not readable"), "tag warn") : null),
    bkCell(t("Size"), "bk-size", el("span", fmtSize(b.size), "nowrap")),
    bkCell("", "bk-btns", restore,
      // "Show key": a device backup whose key is stored in this app (option on)
      b.key ? iconButton("key", t("Show key"), () => openKey(d, b, back)) : null,
      iconButton("download", t("Download the backup of {time}", {time: when}), () => openDownload(d, b, back)),
      keep,
      iconButton("delete", t("Delete the backup of {time}", {time: when}), () => deleteBackup(d, b, back), "red")));
  row.dataset.key = b.id;   // the keyboard focus stays in this row when the list is redrawn
  return row;
}
const listHead = () => box("div", "bk-item bk-head", ...[[t("Date"), "bk-date"], [t("Reason"), "bk-reason"], [t("Firmware"), "bk-fw"],
  [t("Contents"), "bk-parts"], [t("Size"), "bk-size"], ["", "bk-btns"]].map(([text, c]) => el("div", text, "bk-c " + c)));

// ---------------------------------------------------------------- Tab "Backups & Config"
// Devices whose backups are expanded (device ID, or "mac:…" of one no longer listed) and the filter
const view = {open: new Set(), filter: "all"};
const keyOf = d => d.id || `mac:${d.mac}`;
/** Why a device has no backup (card "No Backup"). */
function noneText(none) {
  const time = none.at ? fmt(none.at) : "–";
  switch (none.reason) {
    case "removed": return t("Removed from Home Assistant – not backed up any more.");
    case "password": return t("Protected, and its password is not stored in this app.");
    case "asleep": return t("Battery device – asleep at every attempt. It is backed up as soon as a run reaches it awake.");
    case "unreachable": return t("Not reachable at the last attempt ({time}).", {time});
    case "failed": return t("The last attempt failed ({time}): {error}", {time, error: none.message || "–"});
    default: return t("No backup yet.");
  }
}
/** Why "Back up now" is not possible for a device right now (tooltip), or null. */
function backupBlocker(d, s) {
  if (!d.id) return t("No longer listed");
  if (d.removed) return t("Removed from Home Assistant – not backed up any more.");
  if (jobRunning(s)) return s.restore && !s.restore.finished ? t("A backup is being restored") : t("A backup run is in progress");
  return null;
}
/** Row of a device with backups; expanded: its backups below it. */
function deviceRow(d, keep) {
  const list = d.backups, last = list[0], key = keyOf(d), open = view.open.has(key);
  const total = list.reduce((sum, b) => sum + (b.size || 0), 0);
  const toggle = el("button", null, "icon bk-tog" + (open ? " open" : "")); toggle.setAttribute("aria-expanded", String(open));
  toggle.setAttribute("aria-label", open ? t("Hide the backups of {name}", {name: d.name}) : t("Show the backups of {name}", {name: d.name}));
  toggle.onclick = () => { open ? view.open.delete(key) : view.open.add(key); render(true); };
  const blocker = backupBlocker(d, ui.state);
  const now = iconButton("backup", blocker || t("Back up {name} now", {name: d.name}), () => backupOne(d, toTab));
  now.disabled = !!blocker; now.setAttribute("aria-label", t("Back up {name} now", {name: d.name}));
  const sub = [modelGen(d), d.id ? null : t("no longer listed")].filter(Boolean).join(" · ");
  const row = box("div", "bk-row" + (open ? " open" : ""),
    bkCell("", "bk-chev", toggle),
    bkCell("", "bk-name", box("div", "name", d.name, d.removed ? el("span", t("Removed"), "tag warn") : null), el("div", sub, "sub")),
    bkCell(t("Latest backup"), "bk-last", el("span", fmt(last.at), "nowrap"), reasonTag(last)),
    bkCell(t("Firmware"), "bk-fw", fwText(last.fw)),
    bkCell(t("Stored"), "bk-count", el("span", storedText(list, keep))),
    bkCell(t("Size"), "bk-size", el("span", fmtSize(total), "nowrap")),
    bkCell("", "bk-btns", now));
  row.dataset.key = key;
  return open ? [row, box("div", "bk-list", listHead(), ...list.map(b => backupRow(d, b, toTab)))] : [row];
}
/** Row of a device without a backup: the reason and "Back up now". */
function noneRow(d) {
  const now = el("button", t("Back up now"), "small");
  const blocker = backupBlocker(d, ui.state) || (d.none.reason === "password" ? t("Store the device password first (device menu)") : null);
  now.disabled = !!blocker; if (blocker) setTip(now, blocker);
  now.setAttribute("aria-label", t("Back up {name} now", {name: d.name}));
  now.onclick = () => backupOne(d, toTab);
  const row = box("div", "bk-row bk-none",
    bkCell("", "bk-name", el("div", d.name, "name"), el("div", modelGen(d), "sub")),
    bkCell("", "bk-why-none", box("span", "bk-warn", icon("warn")), el("span", noneText(d.none))),
    bkCell("", "bk-btns", now));
  row.dataset.key = keyOf(d);
  return row;
}
const rowHead = labels => box("div", "bk-row bk-head", ...labels.map(([text, c]) => el("div", text, "bk-c " + c)));
const bkFilter = filterControl([["all", t("All")], ["with", t("With backup")], ["none", t("No backup")], ["old", t("Older than 30 days")]],
  key => { view.filter = key; render(true); });
/** Summary of the toolbar: "143 backups of 22 devices · 2.1 MB" and the lock "Stored encrypted". */
function totalsText(totals) {
  if (!totals.count) return t("No backups stored");
  const counts = totals.count === 1 ? t("1 backup of 1 device")
    : totals.devices === 1 ? t("{n} backups of 1 device", {n: totals.count}) : t("{n} backups of {devices} devices", {n: totals.count, devices: totals.devices});
  return `${counts} · ${fmtSize(totals.size)}`;
}
/** Bar above the cards while a job runs or its result was not looked at yet (the
 *  dialog was closed or the page loaded anew): what it is and "Show". Keys of device
 *  backups that wait to be saved are named, so they are not left behind. */
function jobNotes(s) {
  const notes = [], job = s.backup_job, restore = s.restore;
  const note = (running, text, open) => {
    const show = el("button", running ? t("Show") : t("Show result")); show.onclick = open;
    notes.push(box("div", "notice bk-job", box("span", null, running ? el("span", null, "spinner") : null, " " + text), box("div", "notice-btns", show)));
  };
  const finished = job && (job.keys ? t("Backup run finished: {done} of {total} devices – the keys of the device backups are not saved yet.",
    {done: job.done, total: job.total}) : t("Backup run finished: {done} of {total} devices.", {done: job.done, total: job.total}));
  // A run of default configurations names its own progress and result
  const running = job && (job.kind === RUN_KIND ? runProgress(job) : t("Backing up … {done} of {total} devices", {done: job.done, total: job.total}));
  if (job) note(!job.finished, job.finished ? (job.kind === RUN_KIND ? runSummary(job) : finished) : running, () => openRun());
  if (restore) note(!restore.finished, restore.finished ? t("{name}: restoring the backup has finished.", {name: restore.name})
    : t("{name}: a backup is being restored …", {name: restore.name}), () => openRestoreProgress(toTab));
  return notes;
}
/** Tab "Backups & Config": every Shelly with its stored backups, then the Shellys without one. */
export function renderBackups() {
  const v = ui.backups, s = ui.state;
  if (!v) { $("bk-cards").replaceChildren(box("div", "card", box("div", "card-body", el("p", t("Loading …"), "hint")))); return; }
  const q = searchText($("bk-search"));
  const devs = v.devices.filter(d => matches(q, [d.name, d.shelly_name, d.model]));
  const withBackup = devs.filter(d => d.backups.length), none = devs.filter(d => !d.backups.length);
  const limit = Date.now() / 1000 - OLD_DAYS * 86400, old = withBackup.filter(d => d.backups[0].at < limit);
  bkFilter.set(view.filter, {all: devs.length, with: withBackup.length, none: none.length, old: old.length});
  const summary = [el("span", totalsText(v.totals))];
  if (v.totals.count) summary.push(box("span", "bk-enc", icon("lock"), el("span", t("Stored encrypted"))));
  $("bk-summary").replaceChildren(...summary);
  // No backup run during a restore, the full check or a schedule run (backup_blocker of the server);
  // while a backup run goes on, the button opens it
  const code = s.backup_blocker, blocked = !!code && code !== "backup_running";
  $("bk-now").disabled = blocked; setTip($("bk-now"), blocked ? blockerText(code, null, s) : "");
  // "Set default config" only while the option is on; the same blockers, and it opens an existing run the same way
  const config = $("bk-config");
  config.hidden = !s.default_config_manage; config.disabled = blocked;
  setTip(config, blocked ? blockerText(code, null, s) : "");
  const cards = jobNotes(s);
  if (v.warning) cards.push(el("div", v.warning, "warnbox"));
  if (!v.totals.count) {
    cards.push(card(null, t("Backups · {n}", {n: 0}),
      empty(t("No backups yet – “Back up now” stores the settings of your Shellys in this app. A backup is also stored automatically before every installation, and a schedule with the action “Backup” does it regularly (Schedules tab)."))));
  } else {
    const shown = view.filter === "old" ? old : view.filter === "none" ? [] : withBackup;
    const listed = ["all", "none"].includes(view.filter) ? none : [];
    if (view.filter !== "none") cards.push(card("backups", null, cardHead(t("Backups · {n}", {n: shown.length}),
      el("span", t("The newest {n} per device are kept", {n: v.keep}), "sub")),
      ...(shown.length ? [rowHead([["", "bk-chev"], [t("Device"), "bk-name"], [t("Latest backup"), "bk-last"], [t("Firmware"), "bk-fw"], [t("Stored"), "bk-count"],
        [t("Size"), "bk-size"], ["", "bk-btns"]]), ...shown.flatMap(d => deviceRow(d, v.keep))] : [empty(t("No device matches."))])));
    if (listed.length) cards.push(card("backups", t("No Backup · {n}", {n: listed.length}), ...listed.map(noneRow)));
    else if (view.filter === "none") cards.push(emptyCard(t("No device matches.")));
  }
  $("bk-cards").replaceChildren(...cards);
}

// ---------------------------------------------------------------- Dialog "Backups" of one device
/** The backups of one device (row menu and device details of the Devices tab): the
 *  same rows as in the tab, "Import backup" and "Back up now". */
export async function openDeviceBackups(deviceId) {
  const title = t("Backups");
  const v = await stepAnswer(title, "backup", () => api("api/backups"));
  if (!v) return;
  ui.backups = v;
  const d = v.devices.find(x => x.id === deviceId);
  if (!d) { message(title, t("The device is no longer listed."), "error", "backup"); return; }
  const back = () => openDeviceBackups(deviceId), list = d.backups;
  const body = list.length ? box("div", "bk-list in-dlg", ...list.map(b => backupRow(d, b, back)))
    : box("div", "warnbox", el("span", noneText(d.none || {})));
  const blocker = backupBlocker(d, ui.state);
  modal(title, [deviceHead(d, list.length ? t("{n} of {keep} stored", {n: counted(list), keep: v.keep}) : t("No backup")), body,
    el("p", t("The newest {n} backups are kept; a backup marked “Kept” is never removed automatically.", {n: v.keep}) +
      (ui.state && ui.state.backup_before_install ? " " + t("A backup is stored automatically before every installation.") : ""), "hint")],
  [{text: t("Import backup"), action: () => openImport(d, back)}, {text: t("Close")},
    {text: t("Back up now"), kind: "primary", action: () => backupOne(d, back)}], "backup");
  const now = gateButton(() => !blocker); if (blocker) setTip(now, blocker);
}

// ---------------------------------------------------------------- Download and import of one backup
// ---------------------------------------------------------------- Keys of device backups
// The key of a device backup reaches the page only on request ("Show key", once per click)
// or in the result of a run whose keys are not stored (the server keeps them until the
// result dialog confirms them as saved); it is never kept by the page.
const KEY_MASK = "•••• •••• •••• •••• •••• •••• ••••";
/** Read-only key field with a copy icon. Returns [field, copy icon]. */
function keyCopy(key, label) {
  const out = input("text", {readOnly: true, value: key, className: "bk-pw"});
  out.setAttribute("aria-label", label);
  return [out, iconButton("copy", t("Copy key"), async () => { if (!await copyText(key)) { out.focus(); out.select(); } })];
}
/** Hidden key of a stored device backup with "Show"/"Show key": a click asks the server
 *  for the key and shows it with a copy icon. */
function hiddenKey(b, buttonText) {
  const masked = input("text", {readOnly: true, value: KEY_MASK, className: "bk-pw"});
  masked.setAttribute("aria-label", t("Key of the backup (hidden)"));
  const show = el("button", buttonText, "small"); show.type = "button";
  const row = box("div", "bk-pwrow", masked, show);
  show.onclick = async () => {
    show.disabled = true;
    try { row.replaceChildren(...keyCopy((await api(`api/backups/${encodeURIComponent(b.id)}/key`, {})).key, t("Key of the backup"))); }
    catch (e) { show.disabled = false; toast(e.message, true); }
  };
  return row;
}
/** Keys of device backups as rows with a copy icon each; label(k) names a row ("Copy all"
 *  above the rows copies the lines "label: key"); without label one key without a name.
 *  Used by the result of a run and by the backup export (keys stored in this app). */
export function keyList(keys, label) {
  const rows = keys.map(k => box("div", "bk-key", label ? el("div", label(k), "bk-keyname") : null,
    box("div", "bk-pwrow", ...keyCopy(k.key, t("Key of {name}", {name: label ? label(k) : k.device})))));
  if (!label) return rows;
  const all = keys.map(k => `${label(k)}: ${k.key}`).join("\n");
  return [box("div", "bk-keys-head", el("span", t("Copy all"), "sub"), iconButton("copy", t("Copy all keys"), () => copyText(all))), ...rows];
}
/** Hint of every note about device backups while their keys are not stored. */
const KEYS_SETTING_HINT = () => t("Storing the keys can be switched on in Settings → Backups (“Store keys of device backups”).");
/** "Show key" of a device backup: its key after a click on "Show", the warning, "Close". */
function openKey(d, b, back) {
  modal(t("Key of the device backup"), [deviceHead(d),
    section(t("Backup"), valueList([[t("Backup"), backupText(b)], [t("Type"), t("Device backup (native)")], [t("Firmware"), b.fw]])),
    section(t("Key"), hiddenKey(b, t("Show"))),
    warnBox([
      t("Anyone with this key and the backup file can read the whole device backup, including the Wi-Fi password."),
      t("The key is not written to the log."),
    ])],
  [{text: t("Close"), cancel: true, action: back}], "key");
}

/** Download: the server generates the password of the file (shown only
 *  here) and a download link (see awaitDownload); "Download" is enabled after "I have saved the password".
 *  A device backup is the archive of the device (its own key, no password of this app):
 *  "Download" after "I understand"; with stored keys the key can be shown here too. */
async function openDownload(d, b, back) {
  const title = t("Download backup");
  const x = await stepAnswer(title, "download", () => api(`api/backups/${encodeURIComponent(b.id)}/download`, {}));
  if (!x) return;
  if (x.kind === "native") { nativeDownload(d, b, x, back); return; }
  const prepared = Date.now();
  const [out, copy] = passwordCopy(x.password, t("Password of the file"), "bk-pw");
  const [saved, savedLabel] = checkbox([el("span", t("I have saved the password"))], false, "bk-sure");
  modal(title, [
    section(t("Backup"), valueList([[t("Device"), `${d.name} · ${modelGen(d)}`], [t("Backup"), backupText(b)], [t("Contents"), partsText(b.parts)],
      [t("File"), `${x.filename} · ${fmtSize(x.size)}`]])),
    section(t("Password"), box("div", "bk-pwrow", out, copy),
      warnBox([t("The file is sealed with this password. It is shown only here and stored nowhere – without it the file cannot be imported again."),
        t("Scripts and webhook addresses in a backup can contain secrets (tokens, keys). Keep the file and the password apart.")])),
    savedLabel],
  [{text: t("Cancel"), cancel: true, action: back},
    {text: t("Download"), kind: "primary", action: () => fetchFile(title, x, prepared, back)}], "download");
  ackGate(saved);
}
/** The Download button of a prepared download x: the server refuses an expired download; a
 *  download through a link cannot show that answer, so the dialog checks the time itself. Then
 *  "Preparing the download …" and the sending text until the server has sent the file, or a refusal
 *  or a broken transfer from its status route as an error (awaitDownload; app and device backups). */
async function fetchFile(title, x, prepared, back) {
  if (Date.now() - prepared > x.expires_in * 1000) { message(title, t("Download expired – please start it again."), "error", "download"); return; }
  const href = `api/backups/download/${encodeURIComponent(x.token)}`, buttons = [{text: t("Close"), cancel: true, action: back}];
  if (!await awaitDownload(href, x.filename, {title, titleIcon: "download", waiting: t("Preparing the download …"), buttons})) return;
  modal(title, [messageBody(t("Your browser downloads {file} in a moment.", {file: x.filename}), "success")], buttons, "download");
}
/** Download of a device backup (see openDownload). */
function nativeDownload(d, b, x, back) {
  const title = t("Download backup"), prepared = Date.now();
  const [sure, sureLabel] = checkbox([el("span", t("I understand"))], false, "bk-sure");
  modal(title, [
    section(t("Backup"), valueList([[t("Device"), `${d.name} · ${modelGen(d)}`], [t("Backup"), backupText(b)], [t("Type"), t("Device backup (native)")],
      [t("File"), `${x.filename} · ${fmtSize(x.size)}`]])),
    x.key ? section(t("Key of the backup"), hiddenKey(b, t("Show key"))) : null,
    warnBox([t("This is the device's own backup file, encrypted with the device key – not with a password of this app."),
      x.key ? t("Without the key (“Show key”) the file cannot be restored on a device.") : t("Without its key the file cannot be restored on a device."),
      x.key ? "" : KEYS_SETTING_HINT()]),
    sureLabel].filter(Boolean),
  [{text: t("Cancel"), cancel: true, action: back}, {text: t("Download"), kind: "primary", action: () => fetchFile(title, x, prepared, back)}], "download");
  ackGate(sure);
}
/** Import step 1, for the device d: a backup file downloaded from this app and its
 *  password, or a device backup (ZIP file of a Shelly) without a password – the password
 *  field is hidden while a .zip file is chosen. The file is uploaded and checked before
 *  anything is stored; the server tells the two kinds apart by the content, so a .zip file
 *  it does not take as a device backup brings the password field back. */
function openImport(d, back) {
  const title = t("Import backup");
  const file = input("file", {accept: ".sfmb,.zip,application/octet-stream,application/zip"});
  const pw = filePassword(t("Password of the file")), error = formError();
  file.setAttribute("aria-label", t("Backup file")); pw.setAttribute("aria-label", t("Password of the file"));
  // Set when the server took the chosen .zip file for a backup file of this app (it needs the password)
  let sealed = false;
  const isZip = () => !sealed && file.files.length > 0 && /\.zip$/i.test(file.files[0].name);
  const sync = () => { pw.hidden = isZip(); };
  file.addEventListener("change", () => { sealed = false; sync(); }); sync();
  const content = [deviceHead(d), section(t("File"), box("div", "bk-form", file, pw)),
    el("p", t("A backup file (.sfmb) from this app must come from this device and needs the password shown at the download. A device backup (.zip) that a Shelly of the same model made itself needs no password: its key is asked for at the restore."), "hint"),
    error.line];
  const form = () => {
    modal(title, content, [{text: t("Cancel"), cancel: true, action: back}, {text: t("Check file"), kind: "primary", action: async () => {
      const f = file.files[0];
      modal(title, [el("p", t("Checking {name} …", {name: f.name}), "hint")], [], "upload");
      const open = dialogStep();
      let token = null;
      // The staged file is dropped after an error and when the dialog was closed meanwhile (nothing opens then)
      const drop = () => { if (token) api("api/backups/import/cancel", {token}).catch(() => {}); };
      try {
        const staged = await uploadFile(f, `${devUrl(d)}/backups/import`);
        token = staged.token; sealed = !staged.native; sync();
        const checked = open() ? await api("api/backups/import/check", {token, password: staged.native ? "" : pw.value}) : null;
        if (open()) importSummary(d, f.name, token, checked, back); else drop();
      } catch (e) {
        // Refused (wrong password, no backup file): back to this step with file, password and the error
        drop();
        if (open()) { form(); error.show(e.message); }
      }
    }}], "upload");
    // "Check file" needs a file and, unless it is a device backup (.zip), its password
    gateButton(() => file.files.length && (isZip() || pw.value.trim()), file, pw);
  };
  form();
}
/** Check line of import step 2: whether the backup is in the list already. */
const knownLine = known => known ? checkLine("err", t("Already stored"), t("This backup is in the list already – there is nothing to import."))
  : checkLine("ok", t("Not stored yet"), t("This backup is no longer in the app – it is added to the list with its original date."));
/** Check lines of a backup file of this app in import step 2: its seal, its device
 *  (r.other: another device) and whether it is stored already. */
function fileImportChecks(checks, r) {
  const o = r.other;
  checks.append(checkLine("ok", t("Seal intact"), t("The password fits and the file was not changed since the download.")));
  if (o) checks.append(checkLine("err", t("Another device"), t("This file was made on another device (MAC {mac}, model {model}); this device has MAC {own}. A backup can only be imported for the device it was made on.",
    {mac: o.backup_mac || "–", model: o.backup_model || "–", own: o.device_mac || "–"})));
  else {
    checks.append(checkLine("ok", t("Same device"), t("MAC address and model match this device.")));
    checks.append(knownLine(r.known));
  }
}
/** Check lines of a device backup (ZIP file) in import step 2: encrypted, its model
 *  (r.model: another or an unknown model, else the same), and whether it is stored already. */
function nativeImportChecks(checks, r) {
  const m = r.model;
  checks.append(checkLine("ok", t("Device backup (encrypted)"), t("The file is a device backup; its content stays sealed with the key of the device.")));
  if (m) {
    const name = (model, type) => model ? (type ? `${model} (${type})` : model) : "–";
    checks.append(m.unknown ? checkLine("err", t("Model not known"),
      t("The model of the device backup or of this device is not known. A device backup can only be imported for a device of the same model."))
      : checkLine("err", t("Other model"),
        t("This device backup was made on a {model}; this device is a {own}. A device backup can only be imported for a device of the same model.",
          {model: name(m.backup_model, m.backup_type), own: name(m.device_model, m.device_type)})));
    return;
  }
  checks.append(checkLine("ok", t("Same model"), t("The model matches this device.")));
  checks.append(r.known ? knownLine(true) : checkLine("ok", t("Not stored yet"), t("This device backup is not in the list yet – it is added to it.")));
}
/** Import step 2: result of the check; nothing is stored before "Import backup". A
 *  file of another device (a device backup: of another model) or a backup that is stored
 *  already cannot be imported. A device backup gets a warning (its origin cannot be checked)
 *  and, while keys are stored in this app, an optional field for its key (stored with it). */
function importSummary(d, name, token, r, back) {
  const title = t("Import backup"), b = r.backup, o = r.other;
  const withKey = r.native && !!(ui.state && ui.state.backup_keys_store);
  const key = input("text", {className: "mono", placeholder: "XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX", autocomplete: "off", spellcheck: false, maxLength: 128});
  key.setAttribute("aria-label", t("Key of the device backup"));
  const cancel = async () => { await api("api/backups/import/cancel", {token}).catch(() => {}); await back(); };
  const checks = el("ul", null, "prechk");
  if (r.native) nativeImportChecks(checks, r);
  else fileImportChecks(checks, r);
  const possible = !o && !r.model && !r.known;
  modal(title, [messageBody(possible ? t("{file} can be imported.", {file: name}) : t("{file} cannot be imported.", {file: name}), possible ? "success" : "error"),
    section(t("Backup"), valueList([[t("Device"), `${d.name} · ${modelGen(d)}`], [t("Backup"), backupText(b)], [t("Firmware"), b.fw],
      [t("Contents"), contentsText(b)], [t("Size"), fmtSize(b.size)]])),
    section(t("Check"), checks),
    possible && withKey ? section(t("Key"), field(t("Key of the device backup"), key),
      el("p", t("Optional: stored with the backup, so the restore uses it. Only the device can check it, at the restore – keep the key safe anyway."), "hint")) : null,
    possible && r.native ? warnBox([withKey
      ? t("The origin of this file cannot be checked. It is stored for this device. Without a key here, it is asked for at the restore – keep the key of the device backup.")
      : t("The origin of this file cannot be checked. It is stored for this device. Its key is not asked for now but at the restore – keep the key of the device backup."),
      t("A restore always shows “Another device of the same model”: cloud, Bluetooth pairings and Matter are set up again.")]) : null,
    possible ? el("p", r.native
      ? t("An uploaded device backup is marked “Uploaded” and “Kept”, so the limit of {n} does not remove it at once. Nothing is changed on the device – restore it from the list.",
        {n: (ui.backups && ui.backups.keep) || (ui.state && ui.state.backup_keep) || 10})
      : t("An imported backup is marked “Imported” and “Kept”, so the limit of {n} does not remove it at once. Nothing is changed on the device – restore it from the list.",
        {n: (ui.backups && ui.backups.keep) || (ui.state && ui.state.backup_keep) || 10}), "hint") : null].filter(Boolean),
  possible ? [{text: t("Cancel"), cancel: true, action: cancel}, {text: t("Import backup"), kind: "primary", action: () => guarded(title, "upload", async () => {
    await api("api/backups/import/confirm", withKey ? {token, key: key.value} : {token}); toast(t("Backup imported")); await back();
  })}] : [{text: t("Close"), cancel: true, action: cancel}], "upload");
}
/** Delete one backup after a confirmation. */
function deleteBackup(d, b, back) {
  confirmDialog({title: t("Delete backup?"), icon: "delete", button: t("Delete"), back,
    content: [el("p", t("The backup of {name} from {time} ({reason}, {size}) is deleted. It cannot be brought back.",
      {name: d.name, time: fmt(b.at), reason: reasonLabel(b.reason), size: fmtSize(b.size)}))],
    action: async () => { await api(`api/backups/${encodeURIComponent(b.id)}/delete`, {confirm: true}); await back(); }});
}

// ---------------------------------------------------------------- "Back up now"
/** Text of a stored backup in a result ("14 KB · settings, 2 scripts, …"). */
const storedLine = r => `${fmtSize(r.size)} · ${partsText(r.parts)}`;
/** Section "Backup type" (App backup preselected) and the yellow note of a device backup
 *  (restart, key, app backup instead; several: one after the other). off: why the device
 *  backup cannot be chosen (one device not detected for sure) – the option is greyed out
 *  with that reason and a hint announces the app backup. Returns {node, native() (the
 *  radio of the device backup is chosen)}. */
function typeChoice(name, several, off = null) {
  const s = ui.state || {}, keys = !!s.backup_keys_store, parallel = s.backup_native_parallel || 1;
  const option = (title, text, checked, why) => radio(name, [box("span", "bk-type" + (why ? " off" : ""), el("strong", title), el("span", text),
    why ? el("span", why, "bk-type-why") : null)], checked);
  const [app, appRow] = option(t("App backup"),
    t("Settings, scripts, schedules and webhooks, stored encrypted in this app. The device is not restarted. Works for every Shelly."), true);
  const [native, nativeRow] = option(t("Device backup (native)"),
    t("The device creates a complete backup itself (also cloud connection, Bluetooth pairings, Matter, energy counters). The device restarts once – relays and automations are interrupted for a moment. Needs firmware 2.2.0 or later (Gen 3, Gen 4 and current Gen 2)."),
    false, off);
  app.value = "app"; native.value = "native"; native.disabled = !!off;
  const note = warnBox([
    several ? t("Devices that cannot do a device backup (Gen 1, older firmware, battery devices) get an app backup without restart.")
      : t("If the device does not offer a device backup when it is asked, it gets an app backup without restart instead."),
    t("The device restarts once. The backup is encrypted with a key that only the device creates."),
    keys ? t("The key is stored encrypted in this app; “Show key” in the Backups & Config tab shows it again.")
      : t("The key is shown after the backup until you confirm that you saved it, and it is not stored. Without it the backup cannot be restored – keep it safe.")
        + " " + KEYS_SETTING_HINT(),
    several ? (parallel === 1 ? t("Devices are backed up one after the other (Settings → Backups: “Devices backed up at the same time”, now 1).")
      : t("{n} devices are backed up at the same time (Settings → Backups: “Devices backed up at the same time”).", {n: parallel})) : ""]);
  const sync = () => { note.hidden = !native.checked; };
  const instead = off ? el("p", t("This device gets an app backup – it is not restarted."), "hint") : null;
  const node = box("div", "modes", appRow, nativeRow, note, instead);
  node.addEventListener("change", sync); sync();
  return {node, native: () => native.checked};
}
// Why a device cannot make a device backup (keys: the fallbacks of a run)
const NATIVE_OFF = {gen1: t("Gen 1 devices cannot make a device backup."), battery: t("Battery devices cannot make a device backup."),
  unsupported: t("The device does not list device backups (firmware older than 2.2.0, or a model without them).")};
/** Why one device cannot make a device backup by what is known of it (d: gen, battery,
 *  native – true only when detected for sure), or null when it can. */
function nativeOff(d, native) {
  if (native === true) return null;
  if (d.gen === 1) return NATIVE_OFF.gen1;
  if (d.battery) return NATIVE_OFF.battery;
  if (native === false) return NATIVE_OFF.unsupported;
  return t("Not known yet whether this device can make a device backup – check it first.");
}
/** "Back up now" for one device: the small choice "Backup type" first (the device backup
 *  greyed out with its reason unless the device can surely make one); an app backup:
 *  progress line, then a success message (or the error); a device backup runs as a run of
 *  one device (steps, then the key). */
function backupOne(d, back) {
  const dev = ((ui.state && ui.state.devices) || []).find(x => x.id === d.id) || {};
  const off = nativeOff({gen: d.gen ?? dev.gen, battery: d.battery ?? dev.battery}, d.native ?? dev.native_backup);
  const title = t("Back up {name}", {name: d.name}), type = typeChoice("bk-type1", false, off);
  modal(title, [section(t("Backup type"), type.node)], [{text: t("Cancel"), cancel: true, action: back},
    {text: t("Back up"), kind: "primary", action: async () => {
    if (!type.native()) { appBackupOne(d, back); return; }
    await guarded(t("Back up now"), "backup", async () => {
      await api("api/backups/run", {devices: [d.id], type: "native", confirm: true}); openRun(back);
    });
  }}], "backup");
}
/** App backup of one device: progress line, then a success message (or the error). */
async function appBackupOne(d, back) {
  const title = t("Back up now");
  modal(title, [box("ul", "prechk", checkLine("run", d.name, t("Reading the settings …")))], [], "backup");
  try {
    const b = (await api(`${devUrl(d)}/backup`, {})).backup;
    const gap = b.parts && b.parts.partial;
    modal(title, [messageBody(t("Backup of {name} stored ({details}).", {name: d.name, details: storedLine(b)}) +
      (gap ? " " + t("The actions could not be read on this device.") : ""), gap ? "warning" : "success")], [{text: t("Close"), cancel: true, action: back}], "backup");
  } catch (e) { modal(title, [messageBody(`${d.name}: ${e.message}`, "error")], [{text: t("Close"), cancel: true, action: back}], "backup"); }
}
/** Dialog "Back up now" of the tab: backup type (app or device backup), then all Shellys or
 *  chosen ones. A running or finished run (its result was not looked at yet) is shown instead. */
function openBackupNow() {
  const s = ui.state;
  if (s && s.backup_job) { openRun(); return; }
  const title = t("Back up now"), type = typeChoice("bk-type", true);
  const devs = ((s && s.devices) || []).filter(d => !d.removed).sort((a, b) => collator.compare(String(a.name), String(b.name)));
  // With a device backup chosen: whether each device can make one (only when surely known)
  const support = d => !type.native() || d.native_backup == null ? null
    : d.native_backup ? el("span", t("Device backup possible"), "tag sev-success") : el("span", t("App backup only"), "tag");
  const pick = deviceChoice("bk-dev", devs, [el("span", t("All Shellys ({n})", {n: devs.length}))], "all",
    d => [d.ignored ? el("span", t("Ignored"), "tag warn") : null, d.battery ? el("span", t("Battery"), "tag") : null, support(d)].filter(Boolean));
  const areas = areaChoice("bk-dev", devs, t("Areas"), null);
  const modes = box("div", "modes", ...(areas ? [pick.nodes[0], ...areas.nodes, pick.nodes[1], pick.nodes[2]] : pick.nodes));
  const hint = el("p",
    t("Stores the settings, scripts, schedules and webhooks of each device (Gen 1: settings and actions) encrypted in this app. Passwords (Wi-Fi, device, MQTT) are not part of a backup – a Shelly never gives them out. Nothing is changed on the devices."), "hint");
  modal(title, [
    section(t("Backup type"), type.node),
    section(t("Devices"), modes),
    hint],
  [{text: t("Cancel")}, {text: "", kind: "primary", action: async () => {
    const ids = pick.all.checked ? "all" : (areas && areas.radio.checked ? areas.devices() : pick.ticked()).map(d => d.id);
    const native = type.native();
    if (!native && Array.isArray(ids) && ids.length === 1) { appBackupOne(devs.find(d => d.id === ids[0]), toTab); return; }
    // Device backups restart the devices: the chosen type (with its yellow note) and this button confirm it
    const body = native ? {devices: ids, type: "native", confirm: true} : {devices: ids, type: "app"};
    await guarded(title, "backup", async () => { await api("api/backups/run", body); openRun(); });
  }}], "backup");
  const count = () => pick.all.checked ? devs.length : areas && areas.radio.checked ? areas.devices().length : pick.ticked().length;
  const go = gateButton(() => count() > 0, type.node, modes);
  const sync = () => {
    pick.refresh(); if (areas) areas.refresh();
    go.textContent = tn(count(), "Back up 1 device", "Back up {n} devices");
  };
  modes.addEventListener("change", sync);
  type.node.addEventListener("change", sync);
  sync();
}
// Why a device of a run of device backups got an app backup instead
const FALLBACKS = {gen1: t("App backup stored (Gen 1: no device backup)"), battery: t("App backup stored (battery device: no device backup)"),
  unsupported: t("App backup stored (the device cannot do a device backup)")};
/** One device of a backup run as a line of the result. */
function runLine(r) {
  if (r.result === "stored" && r.kind === "native") return checkLine("ok", r.device, t("Device backup stored · {size}", {size: fmtSize(r.size)}));
  if (r.result === "stored" && r.fallback) return checkLine("warn", r.device, `${FALLBACKS[r.fallback] || FALLBACKS.unsupported} · ${fmtSize(r.size)}`);
  if (r.result === "stored") {
    return r.parts && r.parts.partial ? checkLine("warn", r.device, t("Stored · {details} – actions not readable on this device (Gen 1)", {details: storedLine(r)}))
      : checkLine("ok", r.device, t("Stored · {details}", {details: storedLine(r)}));
  }
  const last = r.last ? " " + t("The last backup ({time}) stays.", {time: fmt(r.last)}) : "";
  if (r.result === "asleep") return checkLine("warn", r.device, t("Not stored – battery device asleep.") + last);
  return checkLine("err", r.device, t("Not stored – {error}.", {error: serverText(r.detail || "–").replace(/\.$/, "")}) + last);
}
// Steps of a device backup as the progress of one device names them
const NATIVE_STEPS = [["create", t("Creating the backup on the device")], ["restart", t("Restarting the device (the backup is made while it starts)")],
  ["wait", t("Waiting for the device")], ["download", t("Downloading the backup")], ["store", t("Storing the backup")]];
/** Progress of the device backup of one device: one line per step. */
function nativeSteps(list, step) {
  const at = NATIVE_STEPS.findIndex(([key]) => key === step);
  list.replaceChildren(...NATIVE_STEPS.map(([, text], i) => checkLine(i < at ? "ok" : i === at ? "run" : "wait", text)));
}
/** Backup run of several devices (or the device backup of one device): progress (bar and
 *  the devices done so far; one device backup: its steps – none while the device is asked
 *  whether it can make one, and none once it gets an app backup instead), then the result
 *  per device.
 *  Closing the result forgets the run on the server. */
function openRun(back = toTab) {
  if (ui.state && ui.state.backup_job && ui.state.backup_job.kind === RUN_KIND) { openDefaultRun(back); return; }
  const title = t("Back up now");
  const status = el("span"), bar = el("progress"), list = el("ul", null, "prechk");
  const head = box("div", "progress bk-progress", el("span", null, "spinner"), status, bar);
  head.setAttribute("role", "status");
  modal(title, [head, section(t("Result"), list)], [{text: t("Close")}], "backup");
  let single = null;   // the step list of a device backup of one device
  follow(head, s => {
    const job = s.backup_job;
    if (!job) { closeModal(); return true; }
    if (job.kind === RUN_KIND) { openDefaultRun(back); return true; }
    const results = [...job.results].sort((a, b) => collator.compare(String(a.device), String(b.device)));
    if (!job.finished && job.kind === "native" && job.total === 1) {
      if (!single) {
        single = el("ul", null, "prechk");
        head.replaceChildren(el("p", t("{name}: device backup", {name: job.device || "…"}), "hint"), single);
      }
      const fallback = Object.values(job.fallbacks || {})[0], step = Object.values(job.steps || {})[0];
      if (fallback) single.replaceChildren(checkLine("run", t("Storing an app backup instead"), NATIVE_OFF[fallback] || NATIVE_OFF.unsupported));
      else if (step) nativeSteps(single, step);
      else single.replaceChildren(checkLine("run", t("Checking the device …")));
      list.parentNode.hidden = true;
      return false;
    }
    list.replaceChildren(...results.map(runLine));
    list.parentNode.hidden = !results.length;
    if (!job.finished) {
      status.textContent = t("Backing up … {done} of {total} devices", {done: job.done, total: job.total});
      bar.max = job.total; bar.value = job.done;
      return false;
    }
    runResult(job, results, list, back);
    return true;
  });
}
/** Result of a finished run. Device backups whose keys are not stored: the keys are fetched
 *  and shown with copy icons and "Copy all"; the dialog closes only after "I have saved the
 *  key(s)" (also Escape and the back gesture keep it open), and only that close lets the
 *  server forget them. A failed fetch is an error with "Try again" – the keys stay on the
 *  server and the bar of the tab leads back here; when no keys are waiting any more (409)
 *  only the server's message and "Close" remain. */
async function runResult(job, results, list, back) {
  const title = t("Back up now");
  const close = async saved => { await api("api/backups/run/clear", saved ? {keys_saved: true} : {}).catch(() => {}); await back(); };
  const stored = results.filter(r => r.result === "stored").length, native = results.filter(r => r.kind === "native");
  let keys = [];
  if (job.keys) {
    const open = dialogStep();
    try {
      keys = (await api("api/backups/run/keys", {})).keys;
      if (!open()) return;   // closed meanwhile: the keys stay on the server, the bar of the tab leads back here
    } catch (e) {
      if (!open()) return;
      // No keys waiting (confirmed elsewhere, or the app restarted): nothing to try again
      if (e.status === 409) { modal(title, [messageBody(e.message, "warning")], [{text: t("Close"), cancel: true, action: back}], "backup"); return; }
      modal(title, [messageBody(t("The keys of the device backups could not be fetched: {error}", {error: e.message}), "error"),
        el("p", t("The keys stay in this app until you confirm that you saved them – try again now or later from the Backups & Config tab."), "hint")],
      [{text: t("Close"), cancel: true, action: back}, {text: t("Try again"), kind: "primary", action: () => runResult(job, results, list, back)}], "backup");
      return;
    }
  }
  const one = job.total === 1 && job.kind === "native";
  let text = job.total === 1 ? t("{n} of 1 device backed up.", {n: stored}) : t("{n} of {total} devices backed up.", {n: stored, total: job.total});
  if (job.kind === "native" && job.total > 1) {
    text = t("{n} of {total} devices backed up ({native} device backups, {app} app backups).",
      {n: stored, total: job.total, native: native.length, app: stored - native.length});
  }
  if (one && native.length) text = t("Device backup of {name} stored ({size}, complete).", {name: native[0].device, size: fmtSize(native[0].size)});
  const kind = stored === job.total && !results.some(r => r.fallback) ? "success" : stored ? "warning" : "error";
  // One device backup: its message says it all; an app backup instead shows its result line
  const content = [messageBody(text, kind), one && native.length ? null : section(t("Result"), list)];
  if (!keys.length) {
    if (native.length && job.keys_stored) {
      content.push(el("p", tn(native.length, "The key of the device backup is stored encrypted in this app; “Show key” in the Backups & Config tab shows it.",
        "The keys of the {n} device backups are stored encrypted in this app; “Show key” in the Backups & Config tab shows them."), "hint"));
    }
    modal(title, content.filter(Boolean), [{text: t("Close"), cancel: true, action: () => close(false)}], "backup");
    return;
  }
  const [saved, savedLabel] = checkbox([el("span", tn(keys.length, "I have saved the key", "I have saved the keys"))], false, "bk-sure");
  content.push(section(one ? t("Key of the backup") : t("Keys of the device backups"), ...keyList(keys, one ? null : k => k.device)),
    warnBox([tn(keys.length,
      "This key stays in this app only until you confirm below that you saved it – it is not stored anywhere and is lost when the app restarts. Without it the device backup cannot be restored.",
      "These keys stay in this app only until you confirm below that you saved them – they are not stored anywhere and are lost when the app restarts. Without its key a device backup cannot be restored."),
    t("The backups also contain the Wi-Fi passwords of the devices. Keep the keys and the files apart."), KEYS_SETTING_HINT()]), savedLabel);
  // Close (also the X, Escape and the back gesture) only after the tick: the keys are gone afterwards
  modal(title, content.filter(Boolean), [{text: t("Close"), cancel: true, hold: true, action: async () => {
    if (!saved.checked) { go.disabled = true; saved.focus(); return; }
    await close(true);
  }}], "backup");
  const go = ackGate(saved);
}

// ---------------------------------------------------------------- Restore
// Parts of a backup as the dialogs name them (Gen1 calls its settings just "Settings")
const partName = (part, gen) => ({settings: gen === 1 ? t("Settings") : t("Device settings"), scripts: t("Scripts"), schedules: t("Schedules"),
  webhooks: t("Webhooks"), actions: t("Actions"), network: t("Wi-Fi and network settings")})[part] || part;
const linesText = n => tn(n ?? 0, "{n} line", "{n} lines");
/** What a row of the differences shows: [setting, on the device, in the backup]. The
 *  names of settings are Shelly's own keys in every language. */
function diffCells(part, row) {
  if (part === "scripts") {
    const wanted = linesText(row.backup_lines) + (row.autostart ? " · " + t("runs at start") : "");
    if (row.state === "extra") return [row.key, t("only on the device") + ` (${linesText(row.device_lines)})`, t("is removed")];
    if (row.state === "missing") return [row.key, t("missing"), wanted];
    return [row.key, t("changed ({lines})", {lines: linesText(row.device_lines)}), wanted];
  }
  if (row.state === "extra") return [row.key, row.device ? `${row.device} · ${t("only on the device")}` : t("only on the device"), t("is removed")];
  if (row.state === "missing") return [row.key, t("missing"), row.backup];
  return [row.key, row.device, row.backup];
}
// Why a setting of the backup is not restored (named below the differences)
const SKIPPED = {unknown: t("not known by the firmware of the device"), fixed: t("cannot be changed by a restore"), unreadable: t("cannot be read on the device now")};
/** Table of the differences of one part (a value missing on one side: "–"). */
const partDiff = (part, rows) => diffTable([t("Setting"), t("On the device"), t("In the backup")],
  rows.map(row => { const [key, device, backup] = diffCells(part, row); return [key, device ?? "–", backup ?? "–"]; }));
/** One part of the restore dialog: tick, name, number of differences; "Show
 *  differences" opens the table. Without differences it is greyed out. Returns
 *  {node, input, rows}. */
function partBlock(p, gen, checked) {
  const rows = p.rows || [], skipped = p.skipped || [];
  const tick = input("checkbox", {checked: checked && rows.length > 0, disabled: !rows.length});
  const count = rows.length ? el("span", tn(rows.length, "{n} difference", "{n} differences"), "tag primary") : el("span", t("identical"), "sub");
  const head = box("label", "check bk-part-head", tick, el("span", partName(p.part, gen), "bk-part-title"), count);
  const skippedList = skipped.length ? box("ul", "bk-skipped", ...skipped.map(x => el("li", `${x.key} – ${SKIPPED[x.reason] || x.reason}`))) : null;
  const node = box("div", "bk-part" + (rows.length ? "" : " same"), head);
  if (rows.length || skippedList) {
    const details = el("details"), summary = el("summary");
    const label = () => { summary.textContent = rows.length ? (details.open ? t("Hide differences") : t("Show differences")) : tn(skipped.length, "{n} setting is skipped", "{n} settings are skipped"); };
    details.ontoggle = label; label();
    details.append(...[summary, rows.length ? partDiff(p.part, rows) : null,
      rows.length && skippedList ? el("p", t("Skipped – not restored:"), "hint") : null, skippedList].filter(Boolean));
    node.append(details);
  }
  return {node, input: tick, part: p.part, rows};
}
/** Dialog "Restore backup?" – step 1: the device is read and compared with the backup;
 *  the parts to restore are chosen. Nothing is changed. */
/** Step 1 of a restore: the comparison or check list of the server (null after an error,
 *  which the dialog then shows, or when the dialog was closed or cancelled meanwhile). */
async function readPreview(title, b, back) {
  const open = dialogStep();
  try {
    const r = await api(`api/backups/${encodeURIComponent(b.id)}/preview`, {});
    return open() ? r : null;
  } catch (e) {
    if (open()) modal(title, [messageBody(e.message, "error")], [{text: t("Close"), cancel: true, action: back}], "backup");
    return null;
  }
}
async function openRestore(d, b, back) {
  if (isNative(b)) { openNativeRestore(d, b, back); return; }
  const title = t("Restore backup?");
  modal(title, [deviceHead(d), box("ul", "prechk", checkLine("run", t("Device reachable"), t("Reading the current settings for the comparison …")))], [{text: t("Cancel"), cancel: true, action: back}], "backup");
  const r = await readPreview(title, b, back);
  if (!r) return;
  const now = r.device.version, gen = r.device.gen;
  const info = section(t("Backup"), valueList([[t("Device"), `${d.name} · ${modelGen(d)}`], [t("Backup"), backupText(b)],
    [t("Firmware"), !b.fw ? null : !now || b.fw === now ? t("{version} (as now)", {version: b.fw}) : t("{version} at the backup · {now} now", {version: b.fw, now})]]));
  const checks = el("ul", null, "prechk");
  if (r.other) {
    const o = r.other;
    checks.append(checkLine("err", t("Another device"), t("This backup was made on another device (MAC {mac}, model {model}); the device now has MAC {own}. A backup can only be restored to the device it was made on.",
      {mac: o.backup_mac || "–", model: o.backup_model || "–", own: o.device_mac || "–"})));
    modal(title, [info, section(t("Check"), checks)], [{text: t("Close"), cancel: true, action: back}], "backup");
    return;
  }
  if (!r.reachable) {
    checks.append(checkLine("err", t("Device not reachable"), r.error || ""));
    modal(title, [info, section(t("Check"), checks), el("p", t("The current settings are needed for the comparison – nothing can be restored while the device does not answer."), "hint")],
      [{text: t("Close"), cancel: true, action: back}], "backup");
    return;
  }
  checks.append(checkLine("ok", t("Same device"), t("MAC address and model match the backup.")));
  if (r.fw_differs) checks.append(checkLine("warn", t("Firmware differs"), t("The backup was made with {version}, the device runs {now}. Settings this firmware does not know are skipped and named in the result.", {version: b.fw, now})));
  checks.append(checkLine("ok", t("Device reachable"), t("The current settings were read for the comparison.")));
  const blocks = r.parts.filter(p => p.part !== "network").map(p => partBlock(p, gen, true));
  const network = partBlock(r.parts.find(p => p.part === "network") || {part: "network", rows: [], skipped: []}, gen, false);
  // Opened from the start: the differences of the first part that has some
  const first = blocks.find(x => x.rows.length); if (first) first.node.querySelector("details").open = true;
  const protection = r.protection ? box("div", "bk-part same", box("label", "check bk-part-head", input("checkbox", {disabled: true}),
    el("span", t("Password protection"), "bk-part-title"), el("span", r.protection === "same" ? t("identical") : t("differs – not restored"), "sub"))) : null;
  // The backup names another Wi-Fi than the device uses now: its password cannot be restored
  const wifiNames = network.rows.filter(row => row.wifi_name).map(row => el("p", t("The backup names another Wi-Fi (SSID): “{backup}” instead of “{device}”. The Wi-Fi password is not part of the backup and stays as it is on the device – it can only connect to “{backup}” with the password it has stored now. If that does not fit, the device becomes unreachable.",
    {backup: row.backup, device: row.device}), "bk-wifi-name"));
  const danger = box("div", "warnbox danger", el("span", t("Wrong network settings can make the device unreachable – then only a reset at the device helps. Restore them only if the backup's network still exists.")), ...wifiNames);
  const content = [info, section(t("Check"), checks),
    section(t("What to restore"), box("div", "bk-parts-list", ...blocks.map(x => x.node))),
    section(t("Network and access"), box("div", "bk-parts-list", network.node, protection), danger,
      el("p", t("Left as they are unless ticked. Passwords (Wi-Fi, device, MQTT) are never part of a backup – a Shelly does not give them out; they stay unchanged on the device."), "hint"))];
  const all = [...blocks, network];
  const next = () => restoreConfirm(d, b, all.filter(x => x.input.checked), all, gen, back, () => { modal(title, content, buttons, "backup"); sync(); });
  const buttons = [{text: t("Cancel"), cancel: true, action: back}, {text: t("Continue"), kind: "primary", action: next}];
  const sync = () => {
    danger.hidden = !network.input.checked;
    gateButton(() => all.some(x => x.input.checked));
  };
  modal(title, content, buttons, "backup");
  for (const x of all) x.input.addEventListener("change", sync);
  sync();
}
/** Choice "Restore to" of a device backup: the listed devices the server offers (its own one first, marked), a
 *  placeholder while none is chosen; picking one calls pick(id). */
function targetChoice(targets, chosen, pick) {
  const options = targets.map(x => [x.id, x.own ? t("{name} (device of the backup)", {name: x.name}) : x.name]);
  const select = selectList(chosen ? options : [["", t("Choose a device")], ...options], chosen || "");
  select.setAttribute("aria-label", t("Restore to"));
  select.onchange = () => pick(select.value || null);
  return section(t("Restore to"), select,
    el("p", t("Its own device or another listed device of the same model that can restore device backups."), "hint"));
}
/** Dialog "Restore device backup?": the target device (its own one preselected while it is listed), the check list
 *  of the target (device – the same one or another of the same model –, firmware, reachable, key stored), the key
 *  unless it is stored, the red box (file system erased, everything replaced, restart at once) with its required
 *  tick. target: the chosen device ID (null: none yet; never a removed device); known: the choice of an earlier answer, kept while the check
 *  of another target fails (e.g. it is busy). A refusal of the preselected own device comes as r.refusal with the choice. */
async function openNativeRestore(d, b, back, target = d.id && !d.removed ? d.id : null, known = null) {
  const title = t("Restore device backup?"), closeOnly = [{text: t("Close"), cancel: true, action: back}];
  modal(title, [deviceHead(d), box("ul", "prechk", checkLine("run", t("Device reachable"), t("Checking the device …")))],
    [{text: t("Cancel"), cancel: true, action: back}], "backup");
  const open = dialogStep();
  let r = null, failed = null;
  try { r = await api(`api/backups/${encodeURIComponent(b.id)}/preview`, target ? {target} : {}); } catch (e) { failed = e.message; }
  if (!open()) return;   // closed or cancelled meanwhile
  // The own device refused (busy, certificate, another device at its address): the answer names why and still offers the choice
  if (r && r.refusal) failed = r.refusal;
  if (failed !== null && !r && !known) { modal(title, [messageBody(failed, "error")], closeOnly, "backup"); return; }
  const targets = r ? r.targets : known, now = r && r.device ? r.device.version : null;
  const choice = targetChoice(targets, target, id => openNativeRestore(d, b, back, id, targets));
  const info = section(t("Backup"), valueList([[t("Device"), `${d.name} · ${modelGen(d)}`], [t("Backup"), `${backupText(b)} · ${t("device backup")}`],
    [t("Firmware then / now"), `${b.fw || "–"} / ${now || "–"}`], [t("Contents"), contentsText(b)]]));
  const checks = el("ul", null, "prechk"), stop = () => modal(title, [info, choice, section(t("Check"), checks)], closeOnly, "backup");
  if (failed !== null) { checks.append(checkLine("err", t("Restore not possible on this device"), failed)); stop(); return; }
  if (!r.device) {
    checks.append(targets.length ? checkLine("warn", t("Choose the device to restore the device backup to"))
      : checkLine("err", t("No device to restore to"), t("No listed device of this model can restore device backups.")));
    stop();
    return;
  }
  if (r.other) {
    const o = r.other;
    checks.append(checkLine("err", t("Another model"),
      t("This device backup was made on a {model}; the device now is a {own}. A device backup can only be restored to a device of the same model.",
      {model: o.backup_model || "–", own: o.device_model || "–"})));
    stop();
    return;
  }
  if (!r.reachable) {
    checks.append(checkLine("err", t("Device not reachable"), r.error || ""));
    stop();
    return;
  }
  checks.append(r.same_device ? checkLine("ok", t("Same device"), t("MAC address and model match the backup."))
    : checkLine("warn", t("Another device of the same model"),
      t("Allowed. Cloud connection, Bluetooth pairings and Matter must be set up again on this device.")));
  checks.append(r.supported ? checkLine("ok", t("Firmware supports the restore"))
    : checkLine("err", t("Firmware does not support the restore"), t("A device backup needs firmware 2.2.0 or later with device backups on the device.")));
  checks.append(checkLine("ok", t("Device reachable")));
  if (r.key_stored) checks.append(checkLine("ok", t("Key stored in this app"), t("It is used automatically")));
  if (!r.supported) { stop(); return; }
  const key = input("text", {className: "mono", placeholder: "XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX", autocomplete: "off", spellcheck: false, maxLength: 128});
  key.setAttribute("aria-label", t("Key of the device backup"));
  const [sure, sureLabel] = checkbox([el("span", t("I know the device is erased and restarts at once"))], false, "bk-sure");
  const error = formError();
  const content = [info, choice, section(t("Check"), checks),
    // The key stored in this app needs no field; the section says that it is used
    r.key_stored ? section(t("Key"), el("p", t("The stored key is used."), "hint")) : section(t("Key"), field(t("Key of the device backup"), key),
      el("p", t("The key was shown after the backup. It is not stored in this app.") + " " + KEYS_SETTING_HINT(), "hint")),
    warnBox([
      t("Restoring erases the file system of the device and replaces ALL settings, scripts, schedules and the Wi-Fi with the content of the backup. The device restarts immediately."),
      t("Before that, an app backup “Before restore” is stored (no restart). It does not contain what only a device backup holds (cloud, Matter, counters)."),
    ], true),
    sureLabel, error.line].filter(Boolean);
  modal(title, content, [{text: t("Cancel"), cancel: true, action: back}, {text: t("Restore"), kind: "danger", action: async () => {
    try {
      const body = {confirm: true, erase_acknowledged: true, target: r.device.id, ...(r.key_stored ? {} : {key: key.value.trim()})};
      await api(`api/backups/${encodeURIComponent(b.id)}/restore`, body);
      key.value = "";
      openRestoreProgress(back, title);
    } catch (e) { error.show(e.message); }
  }}], "backup");
  gateButton(() => sure.checked && (r.key_stored || key.value.trim().length > 0), sure, key);
}
/** What restoring a chosen part does, in a few words ("4 changes", "2 written, 1 removed"). */
function changeText(block) {
  const rows = block.rows, n = state => rows.filter(row => row.state === state).length;
  if (["settings", "network"].includes(block.part)) return tn(rows.length, "{n} change", "{n} changes");
  const written = block.part === "scripts" ? n("changed") + n("missing") : 0;
  return [written ? t("{n} written", {n: written}) : null,
    block.part !== "scripts" && n("changed") ? t("{n} changed", {n: n("changed")}) : null,
    block.part !== "scripts" && n("missing") ? t("{n} added", {n: n("missing")}) : null,
    n("extra") ? t("{n} removed", {n: n("extra")}) : null].filter(Boolean).join(", ");
}
/** Step 2: what is restored, the hint about the backup stored first, and the
 *  confirmation; the network settings need their own tick. */
function restoreConfirm(d, b, chosen, all, gen, back, previous) {
  const title = t("Restore backup?");
  const [sure, sureLabel] = checkbox([el("span", t("I understand that the device can become unreachable if the network settings no longer fit."))], false, "bk-sure");
  const picked = new Set(chosen.map(x => x.part)), net = picked.has("network");
  const rows = [[t("Device"), d.name], [t("Backup"), backupText(b)],
    ...all.filter(x => x.rows.length).map(x => [partName(x.part, gen), picked.has(x.part) ? changeText(x) : t("not restored")])];
  modal(title, [section(t("Restore"), valueList(rows)),
    box("div", "warnbox", el("span", t("The current settings are stored as a backup first (“Before restore”), so this step can be taken back. The device may restart; running scripts are stopped and started again as in the backup."))),
    net ? sureLabel : null].filter(Boolean),
  [{text: t("Back"), action: previous}, {text: t("Restore"), kind: "danger", action: async () => {
    try {
      await api(`api/backups/${encodeURIComponent(b.id)}/restore`, {parts: [...picked], confirm: true, network_acknowledged: net && sure.checked});
      openRestoreProgress(back);
    } catch (e) { modal(title, [messageBody(e.message, "error")], [{text: t("Close"), cancel: true, action: back}], "backup"); }
  }}], "backup");
  gateButton(() => !net || sure.checked, sure);
}
// Steps of a running restore as the progress view names them
const stepName = (step, gen) => ({backup: t("Backup “Before restore”"), restart: t("Restart"), verify: t("Reading the settings again"),
  upload: t("Uploading the backup to the device"), restore: t("Restoring (the device erases its file system and restarts)"),
  wait: t("Waiting for the device")})[step] || partName(step, gen);
/** Title of the restore dialogs of a job (device backup or app backup). */
const restoreTitle = job => job && job.kind === "native" ? t("Restore device backup?") : t("Restore backup?");
/** Progress of the running restore (one line per step: done, running, waiting), then
 *  its result. Also shows the last result again while it was not closed. */
function openRestoreProgress(back, title = restoreTitle(ui.state && ui.state.restore)) {
  const list = el("ul", null, "prechk"), name = el("div", "", "name");
  const head = box("div", "bk-dhead", box("div", null, name, el("div", t("Restoring – do not switch the device off."), "sub")));
  modal(title, [head, section(t("Progress"), list)], [{text: t("Close")}], "backup");
  follow(head, s => {
    const job = s.restore;
    if (!job) { closeModal(); return true; }
    if (job.finished) { restoreResult(job, s, back); return true; }
    const gen = (s.devices.find(x => x.id === job.device) || {}).gen;
    name.textContent = `${job.name} · ${t("Backup of {time}", {time: fmt(job.backup_at)})}`;
    const at = job.steps.indexOf(job.step);
    list.replaceChildren(...job.steps.map((step, i) => checkLine(i < at ? "ok" : i === at ? "run" : "wait", stepName(step, gen),
      i < at ? t("Done") : i === at ? t("Running …") : t("Waiting"))));
    return false;
  });
}
/** Result of a restore: one line per part (applied and read back / not applied with the
 *  reason), the restart, and the backup stored before. Closing it forgets the job. */
function restoreResult(job, s, back) {
  const title = restoreTitle(job), when = fmt(job.backup_at);
  const done = async () => { await api("api/backups/restore/clear", {}).catch(() => {}); await back(); };
  const safety = job.safety ? el("p", t("The state before the restore is stored as backup “Before restore” ({time}).", {time: fmt(job.safety)}), "hint") : null;
  if (job.error || !job.result) {
    const error = serverText(job.error) || t("The restore ended without a result.");
    modal(title, [messageBody(`${job.name}: ${error}`, "error"), safety].filter(Boolean), [{text: t("Close"), cancel: true, action: done}], "backup");
    return;
  }
  const r = job.result, gen = (s.devices.find(x => x.id === job.device) || {}).gen;
  if (r.native) {
    // Three outcomes: restart seen (confirmed), command sent without a restart seen, command not sent
    const outcome = r.outcome || (r.confirmed ? "confirmed" : "unconfirmed"), vars = {name: job.name, time: when};
    const lines = [outcome === "confirmed" ? checkLine("ok", t("Restart"), t("The device restarted and answers again."))
      : outcome === "not_sent" ? checkLine("err", t("Restore"), t("The restore command did not reach the device."))
        : r.lost ? checkLine("err", t("Restart"), serverText(r.lost)) : checkLine("warn", t("Restart"), t("No restart of the device was detected."))];
    if (!r.same_device && outcome !== "not_sent") {
      lines.push(checkLine("warn", t("Another device of the same model"),
        t("Set up the cloud connection, Bluetooth pairings and Matter again on this device.")));
    }
    const text = outcome === "confirmed" ? t("{name}: device backup of {time} restored.", vars)
      : outcome === "not_sent" ? t("{name}: device backup of {time} not restored – the restore command did not reach the device.", vars)
        : r.lost ? t("{name}: device backup of {time} written, but the device did not answer again.", vars)
          : t("{name}: device backup of {time} sent, but no restart of the device was detected – check the device.", vars);
    const tone = outcome === "confirmed" ? (r.same_device ? "success" : "warning") : outcome === "unconfirmed" && !r.lost ? "warning" : "error";
    modal(title, [messageBody(text, tone), section(t("Result"), box("ul", "prechk", ...lines)), safety].filter(Boolean),
      [{text: t("Close"), cancel: true, action: done}], "backup");
    return;
  }
  const list = el("ul", null, "prechk");
  let attention = 0;
  for (const p of r.parts) {
    const open = p.open || [], applied = Math.max(0, p.total - open.length);
    const skipped = (p.skipped || []).length ? " " + tn(p.skipped.length, "{n} setting skipped: {keys}.", "{n} settings skipped: {keys}.", {keys: p.skipped.map(x => x.key).join(", ")}) : "";
    const running = p.part === "scripts" && typeof r.running === "number" ? " " + tn(r.running, "{n} script running.", "{n} scripts running.") : "";
    if (!r.confirmed) { attention++; list.append(checkLine("warn", partName(p.part, gen), t("Written, but the device could not be read again – not confirmed.") + skipped)); continue; }
    if (!open.length) { list.append(checkLine("ok", partName(p.part, gen), t("{n} of {total} applied and read back.", {n: p.total, total: p.total}) + running + skipped)); continue; }
    attention++;
    const failed = open.map(x => x.error ? `${x.key} (${x.error})` : x.key).join(", ");
    list.append(checkLine("warn", partName(p.part, gen), t("{n} of {total} applied – not applied: {keys}.", {n: applied, total: p.total, keys: failed}) + running + skipped));
  }
  if (r.restart === true) list.append(checkLine("ok", t("Restart"), t("The device restarted and answers again.")));
  if (r.restart === false) { attention++; list.append(checkLine("err", t("Restart"), t("The device did not answer again after the restart."))); }
  if (r.lost) { attention++; list.append(checkLine("err", t("Connection lost"), serverText(r.lost))); }
  const text = !r.confirmed ? t("{name}: backup of {time} written, but the result could not be read back.", {name: job.name, time: when})
    : attention ? tn(attention, "{name}: backup of {time} restored – {n} point needs attention.", "{name}: backup of {time} restored – {n} points need attention.", {name: job.name, time: when})
      : t("{name}: backup of {time} restored.", {name: job.name, time: when});
  modal(title, [messageBody(text, !r.confirmed ? "error" : attention ? "warning" : "success"), section(t("Result"), list), safety].filter(Boolean),
    [{text: t("Close"), cancel: true, action: done}], "backup");
}

searchTool($("bk-search"));
$("bk-search").addEventListener("input", () => render(true));
$("bk-filter").replaceWith(bkFilter.node);
$("bk-now").prepend(icon("backup"));
$("bk-now").onclick = openBackupNow;
$("bk-config").prepend(icon("fileCog"));
// While a run of any kind exists (running, or its result not looked at yet) the button opens it, like "Back up now"
$("bk-config").onclick = () => { if (ui.state && ui.state.backup_job) openRun(); else openSetDefaultConfig(toTab); };
