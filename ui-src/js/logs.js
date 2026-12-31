// Logs tab: activity log with filters, unread marks and deleting entries.
import {
  $, api, box, confirmDialog, closeModal, el, emptyCard, filterControl, fmt, fmtSize, icon, iconButton, isoDay, keptDetails, matches, mb, pad, searchText,
  searchTool, t, tn, ui, valueList,
} from "./core.js";
import {lang} from "./i18n.js";
import {OFFER_SOURCES} from "./install.js";
import {OPTION_FIELDS} from "./app-settings.js";
import {load, render} from "./main.js";

// ---------------------------------------------------------------- Logs
// The entries stay English in every language, including their type and outcome labels
// (a screenshot reads the same everywhere); controls, filters and the weekday are translated.
/** Count with an English word: "1 file", "3 files" (many: an irregular plural). */
const plural = (n, word, many = word + "s") => `${n} ${n === 1 ? word : many}`;
// Severity of an entry; entries written before 3.0 only have "ok"
const severity = e => ["success", "warning", "error"].includes(e.severity) ? e.severity : e.ok === false ? "error" : "success";
const SEVERITY_LABELS = {success: "Success", warning: "Warning", error: "Error"};
const LOG_FILTERS = {all: [t("All"), () => true], checks: [t("Checks"), e => e.kind === "check"],
  installs: [t("Installations"), e => e.kind === "install"], schedules: [t("Schedules"), e => e.kind === "schedule"],
  // Backups: their own entries and the runs of a schedule with the action "Backup"
  backups: [t("Backups"), e => e.kind === "backup" || (e.kind === "schedule" && e.action === "Backup")],
  configs: [t("Default configurations"), e => e.kind === "config"],
  settings: [t("Settings"), e => ["setting", "password", "options", "connection"].includes(e.kind)],
  warnings: [t("Warnings"), e => severity(e) === "warning"], errors: [t("Errors"), e => severity(e) === "error"]};
const logFilter = filterControl(Object.entries(LOG_FILTERS).map(([key, [label]]) => [key, label]),
  key => { ui.logFilter = key; render(true); });
$("log-filter").replaceWith(logFilter.node);
// What a Shelly shows after its certificate was removed (after of the entry; none: it did not answer after its restart)
const REMOVED_AFTER = {factory: "the Shelly presents its factory certificate", http: "HTTPS is switched off on the Shelly",
  none: "the Shelly did not answer after its restart"};
/** Device entry: removed from the list, a held-back update offered now, a provided beta
 *  version withdrawn at the start (beta firmware switched off), a device certificate
 *  trusted (fingerprint shortened; replaced: it took the place of a former one), a device
 *  that switched HTTPS off reached over HTTP again (the user's decision), a certificate created
 *  by this app and trusted (replaced: it took the place of a former one) or removed from the Shelly. */
const deviceAction = e => e.action === "offered_now" ? `${e.device}: held update ${e.version || ""} offered now`
  : e.action === "beta_withdrawn" ? `${e.device}: beta version ${e.version || ""} withdrawn – beta firmware is switched off`
  : e.action === "certificate_trusted" ? `${e.device}: ${e.replaced ? "changed certificate" : "certificate"} trusted (SHA-256 ${e.fingerprint || "?"})`
  : e.action === "back_to_http" ? `${e.device}: back to HTTP – HTTPS is switched off on the Shelly, its certificate is no longer trusted`
  : e.action === "certificate_created"
    ? `${e.device}: ${e.replaced ? "certificate replaced by a new one" : "certificate"} created by this app and trusted (SHA-256 ${e.fingerprint || "?"})`
  : e.action === "certificate_removed"
    ? `${e.device}: certificate${e.fingerprint ? ` (SHA-256 ${e.fingerprint})` : ""} removed, no longer trusted – ${
      REMOVED_AFTER[e.after] || REMOVED_AFTER.none}`
  : `${e.device}: removed from the list${e.reason ? ` – ${e.reason}` : ""}`;   // reason: a check removed it
/** Firmware files read back from the disk after the store lost its list (kind "store"). */
const adoptedCount = e => (e.adopted || []).length;
const adoptedLine = e => `${plural(adoptedCount(e), "file")} read from the disk – they could have been changed` +
  (e.unknown ? ` · ${plural(e.unknown, "unknown file")} (Firmware tab)` : "");
// Successful actions, failed actions are logged with the mode; older entries: set/removed/test_failed
const PASSWORD_ACTIONS = {stored: "password stored", enabled: "password protection enabled", changed: "password changed",
  removed: "password protection removed", forgotten: "stored password forgotten",
  store: "storing the password failed", enable: "enabling protection failed", change: "changing the password failed",
  remove: "removing protection failed", forget: "forgetting the password failed",
  set: "device password set", test_failed: "device password test failed"};
/** Password action of a log entry; a new password that was not stored is marked. */
const passwordAction = e => (PASSWORD_ACTIONS[e.action] || e.action) + (e.stored === false ? " – not stored in this app" : "");
/** Label of an app option for the log (key if unknown). */
const optionLabel = key => (OPTION_FIELDS.find(f => f[0] === key) || [key, key])[1];
const INSTALL_EVENTS = {started: "started", confirmed: "confirmed", unconfirmed: "not confirmed", failed: "failed",
  scheduled: "scheduled", plan_cancelled: "schedule cancelled", plan_lapsed: "scheduled, not started", plan_missed: "scheduled, missed"};
// Schedules tab: one entry per run (or missed run) and per change of a schedule
const SCHEDULE_EVENTS = {created: "created", changed: "changed", deleted: "deleted"};
const RUN_RESULTS = {ok: "okc", unreachable: "bad", refused: "bad"};
// Backups of the device settings: one entry per stored, failed, removed, restored,
// downloaded or imported backup, and one per run of "Back up now" over several devices
const BACKUP_REASONS = {manual: "manual", update: "before update", downgrade: "before downgrade", schedule: "schedule", restore: "before restore",
  uploaded: "uploaded"};
const BACKUP_EVENTS = {stored: "stored", failed: "failed", pruned: "removed", deleted: "deleted", restored: "restored",
  restore_failed: "restore failed", downloaded: "downloaded", imported: "imported", run: "run",
  compared: "compared after the update", key_shown: "key shown", keys_shown: "keys shown", keys_deleted: "keys deleted",
  store_exported: "exported", store_imported: "imported"};
// Why a device of a run of device backups got an app backup instead
const BACKUP_FALLBACKS = {gen1: "Gen 1", battery: "battery device", unsupported: "the device cannot do a device backup"};
/** "app backup stored instead (Gen 1)" of a device of a run of device backups. */
const fallbackText = f => `app backup stored instead (${BACKUP_FALLBACKS[f.fallback] || f.fallback})`;
/** Contents of a backup ("settings, 2 scripts, 3 schedules, 1 webhook"; Gen1: "settings, 1 action"). */
const backupParts = p => !p ? "" : p.actions != null ? `settings, ${plural(p.actions, "action")}${p.partial ? " (actions not readable)" : ""}`
  : `settings, ${plural(p.scripts ?? 0, "script")}, ${plural(p.schedules ?? 0, "schedule")}, ${plural(p.webhooks ?? 0, "webhook")}`;
/** Reason of a backup with its note ("before update 1.4.0 → 1.5.0", "schedule “Weekly backup”"). */
const backupReason = e => (BACKUP_REASONS[e.reason] || e.reason || "") + (e.note ? (e.reason === "schedule" ? ` “${e.note}”` : ` ${e.note}`) : "");
/** The device a backup was made on when it was restored to another device (" made on Hall"), else "". */
const fromDevice = e => e.backup_device ? ` made on ${e.backup_device}` : "";
// Restore of a device backup that is not confirmed (outcome of the entry; English like the whole log)
const NATIVE_OUTCOMES = {unconfirmed: "restored, not confirmed", not_sent: "not restored – the command did not reach the device"};
/** Main line of a backup entry. */
function backupLine(e) {
  const of = `backup of ${fmt(e.backup_at)}`;
  switch (e.event) {
    case "stored": return e.type === "native" ? `${e.device}: device backup stored · ${backupReason(e)} · ${fmtSize(e.size)}`
      : `${e.device}: backup stored · ${backupReason(e)} · ${fmtSize(e.size)} · ${backupParts(e.parts)}`;
    case "failed": return `${e.device}: backup failed · ${backupReason(e)}`;
    case "pruned": return `${e.device}: ${of} removed – more than ${e.keep} stored`;
    case "deleted": return `${e.device}: ${of} deleted`;
    case "restored": return e.type === "native"
      ? `${e.device}: device ${of}${fromDevice(e)} ${NATIVE_OUTCOMES[e.outcome] || "restored"}${e.other_device ? " · another device of the same model" : ""}`
      : `${e.device}: ${of} restored · ${(e.restored || []).join(", ")} · ${plural(e.changes ?? 0, "change")}` +
      (e.not_applied ? ` · ${e.not_applied} not applied` : "");
    case "key_shown": return `${e.device}: key of the device ${of} shown`;
    case "keys_deleted": return `Stored keys of device backups deleted (${e.count}) – key storage switched off`;
    case "keys_shown": return `Stored keys of device backups shown (${e.count}) – backup export`;
    // Export and import of all backups (Settings → Backups), no device
    case "store_exported": return `Backups exported · ${plural(e.backups ?? 0, "backup")}` +
      (e.native_backups ? ` (${plural(e.native_backups, "device backup")})` : "") + (e.damaged ? ` · ${e.damaged} damaged left out` : "");
    case "store_imported": return `Backups imported · ${e.backups ?? 0} new · ${e.same ?? 0} already stored` +
      (e.damaged ? ` · ${e.damaged} damaged left out` : "") + (e.files_skipped ? ` · ${plural(e.files_skipped, "firmware file")} left out` : "");
    case "restore_failed": return `${e.device}: restoring the ${of}${fromDevice(e)} failed`;
    case "downloaded": return `${e.device}: ${of} downloaded`;
    case "imported": return `${e.device}: ${of} imported · ${fmtSize(e.size)} · ${backupParts(e.parts)}`;
    // Comparison with the backup "Before update" once the update was confirmed
    case "compared": return e.error ? `${e.device}: comparison after the update failed`
      : `${e.device}: compared after the update · ${plural(e.changed ?? 0, "setting")} changed · ${plural(e.new_fields ?? 0, "new field")}` +
        (e.gone_fields ? ` · ${plural(e.gone_fields, "removed field")}` : "") + (e.scripts_before ? ` · ${plural(e.scripts_before, "script")} ran before` : "");
    default: return `${e.device}: backup ${e.event}`;
  }
}
/** Main line of a default configuration entry (kind "config": one per setting, replacing or
 *  removal and per deletion of the stored passwords; never a password). */
function configLine(e) {
  switch (e.event) {
    case "default_set": return `${e.device}: default configuration ${e.replaced ? "replaced" : "set"}`;
    case "default_failed": return `${e.device}: default configuration not ${e.replaced ? "replaced" : "set"}`;
    case "default_removed": return `${e.device}: default configuration removed`;
    case "default_remove_failed": return `${e.device}: default configuration not removed`;
    case "default_passwords_deleted": return `Stored passwords of default configurations deleted (${e.count}) – password storage switched off`;
    default: return `${e.device}: default configuration ${e.event}`;
  }
}
/** Main line of a run of "Back up now" over several devices. */
const backupRunLine = e => {
  const kind = e.type === "native" ? " · device backups" : "";
  return `Backup run · manual${kind} · ${plural(e.devices ?? 0, "device")} · ${e.duration ?? 0} s · ${e.result}`;
};
/** Devices of a backup run, each coloured by its own severity: what was stored, or why
 *  the device was not backed up. */
const backupRunFindings = e => box("ul", null, ...(e.findings || []).map(f => el("li",
  f.result === "stored" && f.kind === "native" ? `${f.device}: device backup stored · ${fmtSize(f.size)}`
    : f.result === "stored" && f.fallback ? `${f.device}: ${fallbackText(f)} · ${fmtSize(f.size)}`
    : f.result === "stored" ? `${f.device}: stored · ${fmtSize(f.size)} · ${backupParts(f.parts)}`
    : `${f.device}: not backed up – ${f.result === "asleep" ? "battery device asleep" : f.detail || f.result}`,
  SEVERITY_COLOURS[f.severity] || "okc")));
/** A comparison after an update opens with the changed settings or the stopped scripts. */
const comparedOpens = e => e.event === "compared" && (e.changed_keys?.length || e.scripts_stopped?.length);
/** Opened entry of a comparison after an update: the names of the changed settings (the
 *  first ones, without values – the dialog of the device shows them) and the scripts that stopped. */
const comparedDetails = e => box("ul", null,
  ...(e.changed_keys || []).map(key => el("li", `${key}: changed`, "warnc")),
  e.changed > (e.changed_keys || []).length ? el("li", `… ${e.changed - (e.changed_keys || []).length} more`, "neutral") : null,
  ...(e.scripts_stopped || []).map(name => el("li", `Script “${name}”: ran before the update, not running now`, "bad")));
/** Lines below a backup entry: the error, and for a restore what was not applied. */
const backupDetails = e => [
  e.event === "restored" && e.confirmed === false ? el("div", "The device could not be read again – nothing is confirmed", "bad") : null,
  e.event === "restored" && e.restart === false ? el("div", "The device did not answer again after the restart", "bad") : null,
  e.error ? el("div", e.error, "bad") : null,
  e.scripts_stopped?.length ? el("div", `Not running after the update: ${e.scripts_stopped.join(", ")}`, "bad") : null,
  e.findings?.length ? box("ul", null, ...e.findings.map(f => el("li", `${f.part} · ${f.key}${f.error ? `: ${f.error}` : ""}`, "warnc"))) : null].filter(Boolean);
/** Opened entry of a failed connection test: the error and the device's own answer. */
const connectionDetails = e => box("div", null, el("div", e.error, "bad"), e.detail ? el("div", `Device answer: ${e.detail}`, "sub") : null);
/** Main line of a connection test of the download server. */
const connectionLine = e => `Download server ${e.ok ? "reachable" : "not reachable"} · tested with ${e.device || "–"} · ${e.url || "–"}`;
/** Main line of a schedule entry. */
function scheduleLine(e) {
  if (e.event === "run") return `“${e.name}”: ${e.action} · ${e.trigger === "manual" ? "run now" : "scheduled"} · ${e.result} · ${e.duration ?? 0} s`;
  if (e.event === "missed") return `“${e.name}”: ${e.action} missed (${e.at || "–"})`;
  const parts = [`Schedule “${e.name}” ${SCHEDULE_EVENTS[e.event] || e.event}`];
  if (e.event === "created") parts.push(e.action, e.repeat, e.devices);
  return parts.filter(Boolean).join(" · ");
}
// Colour of a device line by its own severity (backup runs, checks)
const SEVERITY_COLOURS = {success: "okc", warning: "warnc", error: "bad"};
/** Text of one device of a schedule run. Backup: unchanged = its settings are the same
 *  as in its newest backup, so none is stored; not backed up with the reason, as in
 *  "Back up now". */
function runDetail(f) {
  if (!f.severity) return f.detail;   // restart, cloud, Bluetooth
  if (f.result === "unchanged") return "unchanged – same as the last backup";
  if (f.result === "asleep") return "not backed up – battery device asleep";
  if (f.result === "ok" && f.kind === "native") return "device backup stored";
  if (f.result === "ok" && f.fallback) return fallbackText(f);
  return f.result === "ok" ? "stored" : `not backed up – ${f.detail}`;
}
/** Devices of a schedule run, each coloured by its result (a backup by its severity, as
 *  in "Back up now"), then the devices left out (not tried). */
const runFindings = e => box("ul", null, ...(e.findings || []).map(f => el("li", `${f.device}: ${runDetail(f)}`,
  f.severity ? SEVERITY_COLOURS[f.severity] || "neutral" : RUN_RESULTS[f.result] || "neutral")),
  ...(e.left_out || []).map(x => el("li", `${x.device}: left out – ${x.reason}`, "neutral")));
// "install": check after installations, only in entries of 3.1.0-rc2 to 3.1.1-rc2
const TRIGGER_LABELS = {manual: "Manual", scheduled: "Scheduled", device: "Single-device", install: "After-installation",
  step: "After-intermediate-version", ha_event: "Home Assistant"};
/** Main text of a check that did not run (skipped): a check event of Home Assistant is
 *  ignored, a scheduled check is cancelled. */
const skippedCheck = e => e.trigger === "ha_event" ? "Home Assistant check event ignored" : "Scheduled check cancelled";
const INSTALL_EVENT_IGNORED = "Home Assistant install event ignored";
const arrow = (a, b) => `${a ?? "–"} → ${b ?? "–"}`;
/** Result of a check from its counts ("1 update · 1 warning · 1 error · 2 ignored"), the
 *  same form on every width; entries before 3.0 have only the server's text. */
function checkCounts(e) {
  if (typeof e.updates !== "number") return e.result;
  return [plural(e.updates, "update"), plural(e.warnings || 0, "warning"), plural(e.errors || 0, "error"),
    e.ignored?.length ? `${e.ignored.length} ignored` : null].filter(Boolean).join(" · ");
}

/** Main line of a setting changed on multiple devices in one step. */
const settingRunLine = e => `Multiple devices · ${e.setting}: ${e.value} · ${plural(e.devices ?? 0, "device")} · ${e.result}`;
/** Devices of a setting run, each coloured by its result: old → new value (and a required restart), the error, or why
 *  it was skipped. */
const settingFindings = e => box("ul", null, ...(e.findings || []).map(f => f.result === "ok"
  ? el("li", `${f.device}: ${f.old ?? "–"} → ${f.new}${f.restart_required ? " · restart required" : ""}`, "okc")
  : f.result === "skipped" ? el("li", `${f.device}: skipped – ${f.detail ?? "–"}`, "warnc")
  : el("li", `${f.device}: failed – ${f.detail ?? "–"}`, "bad")));
/** Short checksum of a firmware file ("SHA 0123456789ab…"). */
const sha = e => `SHA ${(e.sha256 || "").slice(0, 12)}…`;
/** Lines below an entry: an error in red, other texts as a small line. */
const errorLine = e => e.error ? el("div", e.error, "bad") : null;
const subLine = text => text ? el("div", text, "sub") : null;
/** Description of each entry kind: label (English, the type tag), content (desktop: main line and details), summary
 *  (phone summary lines and the "Entry" of the delete dialog) and tile (phone body where it differs from content:
 *  null = content, [] = nothing below the summary). Entries of an unknown kind show the kind itself (OTHER). */
const KINDS = {
  check: {label: "Check",
    content: e => {
      // A scheduled check or a check event of Home Assistant that could not start (other work running): not repeated
      if (e.skipped) return [el("div", `${skippedCheck(e)} · ${e.skipped}`)];
      const line = `${TRIGGER_LABELS[e.trigger] || "Scheduled"} check · ${plural(e.devices, "device")} · ${e.duration} s · ${checkCounts(e)}`;
      return e.findings?.length || e.ignored?.length ? [keptDetails(`log-${e.ts}-check`, line, checkFindings(e))] : [el("div", line)];
    },
    summary: e => e.skipped ? [skippedCheck(e), e.skipped]
      : [`${TRIGGER_LABELS[e.trigger] || "Scheduled"} · ${plural(e.devices, "device")} · ${e.duration} s`, checkCounts(e)],
    // A cancelled check or ignored event has nothing below its summary (its reason is the second summary line)
    tile: e => e.skipped ? [] : [e.findings?.length || e.ignored?.length ? checkFindings(e) : el("div", checkCounts(e), "sub")]},
  download: {label: "Download",
    content: e => [box("div", null, `Firmware downloaded: ${e.type} ${e.version} · ${mb(e.size || 0)} · ${sha(e)} `,
      e.https === false ? el("span", "HTTP only", "tag warn") : null, e.beta ? el("span", "Beta", "tag beta") : null)],
    summary: e => [`${e.type} ${e.version}`]},
  upload: {label: "Upload",
    content: e => [el("div", `Firmware uploaded: ${e.type} ${e.version} · ${mb(e.size || 0)} · ${sha(e)} · ` +
      (e.sha_checked ? "SHA-256 checked" : "SHA-256 not checked"))],
    summary: e => [`${e.type} ${e.version}`]},
  install: {label: "Installation",
    // skipped: an install event of Home Assistant that was ignored (no device)
    content: e => e.skipped ? [el("div", `${INSTALL_EVENT_IGNORED} · ${e.skipped}`)]
      : [box("div", null, `${e.device}: ${e.downgrade ? "downgrade" : "installation"} ${INSTALL_EVENTS[e.event] || e.event} · ` +
      `${arrow(e.old, e.new)} `,
      e.unverified ? el("span", "Not verified by the update server", "tag warn") : null, e.beta ? el("span", "Beta", "tag beta") : null),
    subLine(e.at && `Install at ${e.at}`), subLine(e.restarted && "Restarted by the app before the installation (Restart & install)"),
    subLine(e.restart_required && "Restarted by the app before the installation (the Shelly reported that a restart is required)"),
    subLine(e.not_committed && "Restarted by the app before the installation (the Shelly had not committed its firmware)"),
    subLine(e.two_step && "Installed in two steps (the Shelly reorganised its memory)"), subLine(e.detail)].filter(Boolean),
    summary: e => e.skipped ? [INSTALL_EVENT_IGNORED, e.skipped]
      : [`${e.device}: ${e.downgrade ? "downgrade " : ""}${INSTALL_EVENTS[e.event] || e.event}`],
    tile: e => e.skipped ? [] : null},
  delete: {label: "Deleted",
    content: e => e.unknown ? [el("div", `Unknown file deleted · ${mb(e.size || 0)} · ${sha(e)}`)]
      : [el("div", `Firmware deleted: ${e.type} ${e.version}${e.source === "upload" ? " (uploaded)" : e.source === "import" ? " (imported)" : ""}`),
        subLine(e.released?.length && `No longer provided for: ${e.released.join(", ")}`)].filter(Boolean),
    summary: e => [e.unknown ? "Unknown file" : `${e.type} ${e.version}`]},
  // A run over multiple devices (event "run") opens with its devices; a change of one device lists its changes
  setting: {label: "Setting",
    content: e => e.event === "run" ? [keptDetails(`log-${e.id}-set`, settingRunLine(e), settingFindings(e))]
      : [el("div", e.device), ...(e.changes || []).map(c => el("div", `${c.setting}: ${arrow(c.old, c.new)}`, "sub")), errorLine(e)].filter(Boolean),
    summary: e => e.event === "run" ? [`${e.setting}: ${e.value} · ${plural(e.devices ?? 0, "device")}`, e.result] : [e.device],
    tile: e => e.event === "run" ? [settingFindings(e)] : null},
  password: {label: "Password",
    content: e => [el("div", `${e.device}: ${passwordAction(e)}`), errorLine(e)].filter(Boolean),
    summary: e => [`${e.device}: ${passwordAction(e)}`]},
  options: {label: "App settings",
    // confirmed: entry of an earlier version (confirmation of the former example download address)
    content: e => e.confirmed ? [el("div", "Download base URL confirmed as the address of Home Assistant")]
      : [el("div", e.ok ? "App settings saved – app restarted" : "App settings could not be saved"),
        ...(e.changes || []).map(c => el("div", `${optionLabel(c.option)}: ${c.redacted ? "changed" : arrow(c.old, c.new)}`, "sub")),
        errorLine(e)].filter(Boolean),
    summary: e => [e.confirmed ? "Download base URL confirmed" : e.ok ? "App settings saved" : "App settings not saved"]},
  log: {label: "Log",
    content: e => [el("div", `Log cleared · ${plural(e.entries ?? 0, "entry", "entries")} deleted`)],
    summary: () => ["Log cleared"]},
  export: {label: "Firmware export",
    content: e => [el("div", `Firmware store exported · ${plural(e.files ?? 0, "file")} ` +
      `(${e.downloads ?? 0} downloaded, ${e.uploads ?? 0} uploaded, ${e.imports ?? 0} imported) · ${mb(e.size || 0)}`),
    subLine(e.backups && `${plural(e.backups, "backup")} of device settings included`),   // entries of earlier versions
    e.damaged ? el("div", `${plural(e.damaged, "damaged stored file")} left out (SHA-256 no longer matches)`, "warnc") : null].filter(Boolean),
    summary: e => [`${plural(e.files ?? 0, "file")} exported`]},
  import: {label: "Firmware import",
    content: e => [el("div", `Firmware store imported · ${e.stored ?? 0} new · ${e.same ?? 0} already stored ` +
      `(${e.updated ?? 0} with data added) · ${plural(e.conflicts ?? 0, "conflict")}`),
    subLine(e.backups && `${plural(e.backups, "backup")} of device settings imported`),   // entries of earlier versions
    subLine(e.backups_skipped && `${plural(e.backups_skipped, "backup")} of an earlier combined export left out`),
    subLine(e.conflicts_list?.length && `Conflicts – stored file kept: ${e.conflicts_list.join(", ")}`)].filter(Boolean),
    summary: e => [`${e.stored ?? 0} new · ${plural(e.conflicts ?? 0, "conflict")}`]},
  setup: {label: "First start", content: () => [el("div", "First start: import skipped")], summary: () => ["Import skipped"]},
  store: {label: "Firmware store",   // the list of the store was lost: files taken over from the disk
    content: e => [el("div", `Firmware store list was lost: ${adoptedLine(e)}`),
      ...(e.adopted || []).map(f => el("div", `${f.type} ${f.version} · ${sha(f)}`, "sub"))],
    summary: e => [`${adoptedCount(e)} read from the disk${e.unknown ? ` · ${e.unknown} unknown` : ""}`]},
  device: {label: "Device", content: e => [el("div", deviceAction(e))], summary: e => [deviceAction(e)]},
  schedule: {label: "Schedule",
    content: e => {
      if (e.event === "changed") return [el("div", scheduleLine(e)), ...(e.changes || []).map(c => el("div", c, "sub"))];
      if (e.event === "missed") return [el("div", scheduleLine(e)), subLine(e.detail)].filter(Boolean);
      if (e.event !== "run" || !(e.findings?.length || e.left_out?.length)) return [el("div", scheduleLine(e))];
      return [keptDetails(`log-${e.ts}-sch`, scheduleLine(e), runFindings(e))];
    },
    summary: e => e.event === "run" ? [`“${e.name}”: ${e.action}`, e.result] : e.event === "missed" ? [`“${e.name}”: ${e.action} missed`]
      : [`“${e.name}” ${SCHEDULE_EVENTS[e.event] || e.event}`],
    // A run opens with its devices; a run without devices has nothing below its summary (its result is the second line)
    tile: e => e.event !== "run" ? null : e.findings?.length || e.left_out?.length ? [runFindings(e)] : []},
  backup: {label: "Backup",
    content: e => {
      if (comparedOpens(e)) return [keptDetails(`log-${e.id}-cmp`, backupLine(e), comparedDetails(e))];
      if (e.event !== "run") return [el("div", backupLine(e)), ...backupDetails(e)];
      return e.findings?.length ? [keptDetails(`log-${e.ts}-bkrun`, backupRunLine(e), backupRunFindings(e))] : [el("div", backupRunLine(e))];
    },
    summary: e => e.event === "run" ? [`Backup run · ${plural(e.devices ?? 0, "device")}`, e.result]
      : e.event === "keys_deleted" ? ["Stored keys of device backups deleted", `${e.count}`]
        : e.event === "keys_shown" ? ["Stored keys of device backups shown", `${e.count}`]
        : e.event === "store_exported" ? [`${plural(e.backups ?? 0, "backup")} exported`]
        : e.event === "store_imported" ? [`Backups imported · ${e.backups ?? 0} new`]
        : [`${e.device}: backup ${BACKUP_EVENTS[e.event] || e.event}`],
    tile: e => e.event === "run" && e.findings?.length ? [backupRunFindings(e)] : comparedOpens(e) ? [el("div", backupLine(e)), comparedDetails(e)] : null},
  config: {label: "Default configuration",   // default configurations of devices: set, replaced, removed, stored passwords deleted
    content: e => [el("div", configLine(e)), errorLine(e)].filter(Boolean),
    summary: e => e.event === "default_passwords_deleted" ? ["Stored passwords of default configurations deleted", `${e.count}`]
      : [configLine(e)]},
  connection: {label: "Connection test",   // connection test of the download server: a failed one opens with its error
    content: e => e.error ? [keptDetails(`log-${e.id}-conn`, connectionLine(e), connectionDetails(e))] : [el("div", connectionLine(e))],
    summary: e => [e.ok ? "Download server reachable" : "Download server not reachable"],
    tile: e => e.error ? [el("div", connectionLine(e)), connectionDetails(e)] : null},
};
const OTHER = {label: null, content: e => [el("div", e.kind)], summary: e => [e.kind]};
/** Description of the kind of an entry (OTHER for an unknown kind); its label falls back to the kind. */
const kindOf = e => Object.prototype.hasOwnProperty.call(KINDS, e.kind) ? KINDS[e.kind] : OTHER;
const kindLabel = e => kindOf(e).label || e.kind;
/** Device results of a check, each colored by its own severity (an update is
 *  green and a warning yellow also inside an entry that is an error as a whole);
 *  then the ignored devices (not contacted) in the normal text colour. */
function checkFindings(e) {
  return box("ul", null, ...(e.findings || []).map(f => {
    const sev = f.severity || (f.error ? "error" : "success");
    // Updates from the firmware store are marked (the server was not asked)
    const from = f.source && f.source !== "manufacturer" && OFFER_SOURCES[f.source] ? ` · ${OFFER_SOURCES[f.source]}` : "";
    return el("li", f.error ? `${f.device}: ${f.error}` : `${f.device}: ${arrow(f.version, f.offer)}${f.beta ? " (beta)" : ""}${from}`, sev === "error" ? "bad" : sev === "warning" ? "warnc" : "okc");
  }), ...(e.ignored || []).map(name => el("li", `${name}: ignored – not checked`, "neutral")));
}
export const mobileQuery = matchMedia("(max-width:700px)");
mobileQuery.addEventListener("change", () => render(true));
/** Delete one log entry after a confirmation. */
function deleteLogEntry(e) {
  confirmDialog({title: t("Delete log entry?"), icon: "delete", button: t("Delete"),
    content: [valueList([[t("Time"), fmt(e.ts)], [t("Type"), kindLabel(e)], [t("Entry"), kindOf(e).summary(e).join(" · ")]]),
      el("p", t("The entry is removed from the activity log for good."), "hint")],
    action: async () => { await api(`api/logs/${encodeURIComponent(e.id)}/delete`, {confirm: true}); closeModal(); ui.logsLoaded = 0; load(true); }});
}
/** Delete icon of an entry (entries of versions before 3.1.1 get their ID at the start). */
function logDelete(e) {
  const b = iconButton("delete", t("Delete entry"), () => deleteLogEntry(e), "red log-del"); b.disabled = !e.id;
  return b;
}
/** Marks of the entries as the server counts them (EventLog.latest): the time × 1000
 *  plus the position among the entries of the same second. entries: newest first. */
function entryMarks(entries) {
  const marks = new Map();
  let ts = null, n = 0;
  for (let i = entries.length - 1; i >= 0; i--) {
    const e = entries[i];
    n = e.ts === ts ? n + 1 : 1; ts = e.ts;
    marks.set(e, e.ts * 1000 + Math.min(n, 999));
  }
  return marks;
}
/** Class of an entry: "unread" (bar on the left) if it is newer than what this browser had
 *  read when the tab was opened. */
const entryClass = unread => (unread ? " unread" : "");
/** Desktop entry: time, type, content, user, delete. */
function logRow(e, d, unread) {
  const sev = severity(e);
  const row = box("div", "log" + entryClass(unread), el("span", `${pad(d.getHours())}:${pad(d.getMinutes())}`, "num sub"),
    el("span", kindLabel(e), "tag"),   // neutral like on phones: the outcome has its own label
    box("div", "log-body" + (sev === "error" ? " bad" : ""), el("span", SEVERITY_LABELS[sev], `tag sev-${sev}`), box("div", null, ...kindOf(e).content(e))),
    el("span", e.user || "", "user"), logDelete(e));
  if (e.id) row.dataset.key = e.id;   // the keyboard focus stays in this entry when the list is redrawn
  return row;
}
/** Mobile entry: time/type/outcome, short summary, details collapsed. Details that are
 *  empty or only repeat the summary are left out: the summary is shown without expansion. */
function logTile(e, d, unread) {
  const sev = severity(e), kind = kindOf(e), summary = kind.summary(e);
  const head = box("div", "log-head", el("span", `${pad(d.getHours())}:${pad(d.getMinutes())}`, "num sub"),
    el("span", kindLabel(e), "tag"), el("span", SEVERITY_LABELS[sev], `tag sev-${sev}`), el("span", null, "spacer"), logDelete(e));
  const body = box("div", "log-details", ...(kind.tile?.(e) || kind.content(e)));
  // The user stands top right, beside the first summary line
  const lines = () => summary.map((x, i) => i === 0 && e.user ? box("div", "first", el("span", x), el("span", e.user, "user")) : el("div", x));
  const text = [...body.children].map(c => c.textContent.trim()).join("\n");
  const same = !text || text === summary.join("\n");
  const tile = box("div", "log-m" + entryClass(unread), head);
  if (e.id) tile.dataset.key = e.id;
  if (same) { tile.append(box("div", "log-sum", ...lines())); return tile; }
  // One chevron after the text of the last summary line (beside the user name it follows the
  // text, so the name keeps its place)
  const shown = lines(), last = shown[shown.length - 1];
  (last.classList.contains("first") ? last.firstChild : last).append(el("span", null, "chev"));
  tile.append(keptDetails(`logm-${e.ts}-${e.kind}`, shown, body));
  return tile;
}
/** Logs tab: grouped by day, filter, device search, "Hide successful entries" (every entry
 *  of severity success). */
export function renderLogs() {
  const q = searchText($("log-search")), quiet = $("log-quiet").checked;
  const devMatch = e => matches(q, [e.device, ...(e.findings || []).map(f => f.device), ...(e.ignored || [])]);
  const base = ui.logs.filter(e => devMatch(e) && !(quiet && severity(e) === "success"));
  logFilter.set(ui.logFilter, Object.fromEntries(Object.entries(LOG_FILTERS).map(([key, [, fn]]) => [key, base.filter(fn).length])));
  const out = [], shown = base.filter(LOG_FILTERS[ui.logFilter][1]);
  const marks = entryMarks(ui.logs), readUntil = ui.logsUnreadFrom;
  let day = null, card = null;
  shown.forEach(e => {
    const d = new Date(e.ts * 1000), key = isoDay(d);
    if (key !== day) {
      day = key; out.push(el("div", `${key} · ${d.toLocaleDateString(lang, {weekday: "long"})}`, "day"));
      card = el("div", null, "card"); out.push(card);
    }
    const unread = readUntil != null && marks.get(e) > readUntil;
    card.append(mobileQuery.matches ? logTile(e, d, unread) : logRow(e, d, unread));
  });
  $("log-clear").disabled = !ui.logs.length;
  if (!out.length) out.push(emptyCard(ui.logs.length ? t("No entries match.") : t("No log entries yet.")));
  $("log-list").replaceChildren(...out);
}
$("log-search").oninput = () => render(true);
searchTool($("log-search"));
$("log-quiet").onchange = () => render(true);
/** Delete the whole activity log after a confirmation (one entry naming the user stays). */
// Red trash icon before the text of "Delete all logs"
$("log-clear").classList.add("icon-text", "sm"); $("log-clear").prepend(icon("delete"));
$("log-clear").onclick = () => {
  confirmDialog({title: t("Delete all logs?"), icon: "delete", button: t("Delete all"),
    content: [el("p", tn(ui.logs.length, "The log entry is deleted for good – regardless of the filter. One entry stays that names who cleared the log.",
      "All {n} log entries are deleted for good – regardless of the filter. One entry stays that names who cleared the log."))],
    action: async () => { await api("api/logs/clear", {confirm: true}); closeModal(); ui.logsLoaded = 0; load(true); }});
};
