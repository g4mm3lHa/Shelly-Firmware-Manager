// Translation of texts the server sends in English: status messages of the devices (the
// pill tooltip and the device details), install errors, the reason of a comparison after an
// update that was not made, the reasons of the download base
// URL, the results of the connection test and the error texts of API answers. Each text of SERVER_TEXTS is the English
// original as the server builds it, a value of its own as a {placeholder}; a dictionary
// entry keyed by it translates every text of this form. A placeholder of NESTED holds a
// text of the server itself and is translated the same way. Any other text (e.g. an
// error of the network library) is shown as it came. The activity log stays English.
import {t} from "./i18n.js";

// Keep in sync with the server (tests/test_i18n.py checks the fixed texts).
// The first matching text is used: one that a more general text would match too stands before it.
const SERVER_TEXTS = [
  // Result of the connection test after a failed download, appended to the message of the installation
  "{message} Connection test with this Shelly passed ({seconds} s) – the download server is reachable from it now",
  "{message} Connection test with this Shelly failed: {error}",
  // Checks and status of a device
  "Battery device asleep – wake it up (e.g. press its button) and check it again. Last attempt: {error}",
  "Gen1 updates are disabled in the settings",
  "No stable offer",
  "Provided, not installed",
  "Provided from the firmware store, not installed",
  "Provided from the firmware store (uploaded file), not installed",
  "Provided from the firmware store (imported file), not installed",
  "{offer} – intermediate version on the way to {version}; the device is checked again after its installation",
  "{offer} – intermediate version; the device is checked again after its installation",
  "{offer} – beta version",
  "Known offer installed",
  "Stored Gen1 firmware is now treated as imported – check the device again",
  "Provided firmware deleted – check the device again",
  "Beta version withdrawn – beta firmware is switched off in the settings",
  "{error}. Stored version {version} (imported file, not confirmed by Shelly) is ready and can be installed manually – at your own risk: without the answer of the Shelly update server it cannot be verified whether an intermediate version is required first.",
  "{error}. Stored version {version} (imported file, not confirmed by Shelly) is ready and can be installed manually – at your own risk.",
  "{error}. Stored version {version} is ready and can be installed manually – at your own risk: without the answer of the Shelly update server it cannot be verified whether an intermediate version is required first.",
  "Unexpected error ({error}) – see the app log",
  "Shelly update server: {error}",
  "Invalid firmware ID reported by the device",
  "The device is no longer in the device registry of Home Assistant",
  "Approval does not match the provided update (anymore)",
  "Not before the first-start question is answered",
  "Not before the first-start question is answered: import a firmware store or backups, or skip it",
  "Not possible now – {error}",
  "Firmware cannot be deleted during a check",
  // Device backups (native)
  "Enter the key of the device backup",
  "Erasing the device is not confirmed",
  "No key is stored for this backup",
  "No keys are waiting – they were already confirmed as saved, or the app was restarted",
  "Device backups in a schedule need the setting “Store keys of device backups” (Settings → Backups)",
  "The keys of the last device backups are not saved yet – open the result of the run (Backups & Config tab) and save them",
  // Types and device lists of "Back up now"
  "devices: a list of device IDs expected",
  "type: \"app\", \"native\" or \"default_config\" expected",
  // Target device of a restore
  "Choose the device to restore the device backup to",
  "An app backup is restored only to the device it was made on",
  "Removed from Home Assistant – no backup is restored to it",
  "This device is of another model – a device backup is restored only to a device of its model",
  "This device cannot restore a device backup",
  "Another device answers at the address of this device – run “Check now”, then choose the device again",
  // Comparison of a restore
  "The backup cannot be compared: its content is nested too deeply",
  "The backup cannot be compared or restored: its content is damaged",
  // Refusals and ends of a restore
  "The backup file does not match its entry in the list – nothing was restored",
  "The model of the device backup or of the device is not known – nothing was restored",
  "The device backup belongs to another model ({model}) – nothing was restored",
  "The device did not take the device backup within 10 minutes – nothing was restored",
  "The app stopped during the restore – check the device",
  "The device could not be read within 10 minutes – nothing was restored",
  "The device did not take the settings within 10 minutes – the restore was stopped",
  "The device could not be read again within 10 minutes",
  "the device did not come back within 2 minutes",
  // Limits of reading a device for a backup
  "The device did not finish within 10 minutes – nothing was stored",
  "The device lists more scripts than a backup holds (at most {limit})",
  "The device lists more jobs than a backup holds (at most {limit})",
  "The device lists more hooks than a backup holds (at most {limit})",
  "A script on the device is larger than a backup holds ({size} KB)",
  "The scripts on the device are larger than a backup holds ({size} KB)",
  "The device delivered its backup in too many parts – nothing was stored",
  "The device backup is too large for this app",
  // Default configurations
  "Default configurations are not managed – switch on “Manage default configurations” (Settings → Backups)",
  "This Shelly cannot keep a default configuration",
  "Removed from Home Assistant – its default configuration cannot be changed here",
  "A default configuration is being changed – please try again afterwards",
  "No default configuration is set on this Shelly",
  "Enter the password of the default configuration",
  "Restart and factory reset not acknowledged",
  "Set – its password is not stored in this app; replace it in the dialog of the device",
  "Not enough space on the device – nothing was changed ({error})",
  "The device could not store the default configuration ({error})",
  "The device restarted but reported no new default configuration",
  "The status of the default configuration is not known yet – check first",
  "Not confirmed – the device did not come back within 2 minutes",
  // Installation
  "Backing up the settings before the installation",
  "Approved, waiting for a free installation slot",
  "Installation started",
  "Downgrade started",
  "Restarting the device before the installation",
  "The Shelly must restart before the next update – use Restart & install",
  "Update accepted, waiting for restart",
  "The Shelly started the update",
  "The Shelly is downloading the firmware: {progress} %",
  "Update applied, the Shelly restarts",
  "The Shelly restarts",
  "Firmware transferred, waiting for restart",
  "Waiting for the Shelly to download the firmware",
  "Updated",
  "Downgraded to {version} – a newer version is provided again at the next check",
  "Downgraded to {version}",
  "App was restarted during the installation",
  "Target version not confirmed. {diagnosis}",
  "The Shelly reports {version} instead of the target version {target}",
  "The Shelly downloaded the firmware but still reports {version} – check the device log or the Shelly's web interface and try again with enabled websocket debugging",
  "The Shelly still reports {version}. The update to {target} can run in two steps, but the second step did not finish – check the device, then install again",
  "Download rejected: request came from {ips}, not from the device IP {ip}. Disable the option restrict_downloads_to_devices",
  "The Shelly never requested the firmware – is {url} reachable from the Shelly (IP of Home Assistant, port from the Network section)?",
  "Device or firmware changed since the check – please check again",
  "The device did not answer within 2 minutes after its restart – nothing was installed",
  "Firmware file was modified",
  "The Shelly reports an update error: {error}. It downloaded the firmware but rejected it – the installed version may be too old for a direct update to {version}: install an intermediate version first (web interface of the Shelly or upload in the Firmware tab)",
  "The Shelly reports an update error: {error}. A Shelly also reports a failed connection to the download server like this. Check that {url} is reachable from the Shelly (LAN IP address of Home Assistant, port {port}).",
  "The Shelly reports an update error: {error}. A Shelly also reports a failed connection to the download server like this. Check that {url} is reachable from the Shelly (IP of Home Assistant, port from the Network section).",
  "The Shelly reports an update error: {error}. A Shelly also reports a failed connection to the download server like this. {diagnosis}.",
  "The update stopped at {progress} %: no progress from the Shelly for {seconds} s",
  "The update stopped: no progress from the Shelly for {seconds} s",
  "The Shelly applied the update but did not restart within {seconds} s",
  "After the restart the Shelly still reports {version} – the update was not applied",
  "After the restart the Shelly still reports {version}. The update to {target} can run in two steps, but the second step did not start within {seconds} s – start the update again",
  "After the restart the Shelly still reports {version}. The update to {target} can run in two steps, but the second step did not finish within {seconds} s – start the update again",
  "After the restart the Shelly reports {version} instead of {target}",
  "No answer from the Shelly within {seconds} s after the restart",
  "Connection to the Shelly lost before the update command – no answer in {attempts} attempts within {seconds} s. Nothing was installed.",
  "Connection to the Shelly lost before the update command – no answer in {attempts} attempts within {seconds} s. Nothing was installed. Wi-Fi signal: {rssi} dBm (weak).",
  "The Shelly restarted unexpectedly before the update command (running for {seconds} s). Nothing was installed.",
  "Connection to the Shelly lost before the update command – nothing was installed",
  "The Shelly refused or blocked the sign-in during the installation – settings not read again",
  // Refusals while other work runs (BLOCKER_TEXTS of the server; the UI greys the control out first)
  "Installation in progress – please try again afterwards",
  "Device is being checked – please try again afterwards",
  "Device info is being reloaded – please try again in a moment",
  "A backup is being restored – please try again afterwards",
  "The Shelly is restarting – please try again in a moment",
  "Settings are being changed – please try again in a moment",
  "Check in progress – please try again afterwards",
  "Import in progress – please try again in a moment",
  "A backup run is in progress – please wait",
  "Schedule “{name}” is running – please try again afterwards",
  "Device has not been checked successfully yet",
  "The certificate of the Shelly needs your review",
  // Scheduled installation ("Install at" of the installation dialog)
  "Install at: date and time expected",
  "Install at: choose a time in the future",
  "Install at: at most 7 days ahead",
  "“Install at” is not possible: the device was removed from Home Assistant",
  // Device passwords (answer of the server; the dialogs check the same before)
  "Gen1 devices accept 1–50 characters – choose a shorter password or leave the Gen1 devices out.",
  "The user name must have 1–50 characters: letters, digits and symbols without spaces or colons",
  "Password must have 1–{limit} characters",
  "Password must not contain control characters",
  "The Shelly reports the user name “{name}” instead of the one sent",
  // Access point form (answer of the server; the form checks the same before)
  "The password contains a character the Shelly cannot use: {char}",
  "Invalid access point password (8 to 63 characters)",
  // Access point form refused by the Shelly (the device's answer stays in brackets)
  "An open access point is no longer possible on this Shelly once a password was set – use a password instead (device answer: {error})",
  "The Shelly refused these access point settings as invalid (device answer: {error})",
  "A connection test is already running",
  "This device cannot run the test now (Gen 2 or newer, checked, not busy)",
  "No Shelly of Gen 2 or newer is known yet – run a check first",
  // Results of the connection test of the download server
  "No connection to {url}: timeout after {seconds} s (Shelly code {codes})",
  "No connection to {url}: connection error (Shelly code {codes})",
  "The device could not fetch {url} (Shelly code {codes})",
  "The request reached the download server from {ips}, not from the device address {ip} – switch off the option “Serve downloads only to known Shellys” or check the network (NAT)",
  "Another web server answered at {url} (HTTP {status}) – check the IP address and the port",
  "The device gave no answer code",
  "Device not reachable: {error}",
  // Download base URL
  "Installations are disabled: set the download base URL (LAN IP address of Home Assistant and port 8098) in the Settings tab.",
  "Installations are disabled: the IP address of the download base URL is not in a private network (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, fc00::/7). Correct it in the Settings tab.",
  "Installations are disabled: the download base URL is not a valid address (http(s)://host:port, letters, digits, dots and hyphens in the host). Correct it in the Settings tab.",
  // Store and backup imports: a file that holds only the part of the other import
  "This file holds the firmware store only – import it with “Import firmware” (Settings → Firmware & Storage)",
  "This file holds backups only – import it with “Import backups” (Settings → Backups)",
  // Uploads and imports: a file system error while storing (the reason without a path)
  "Could not be stored: {error} – details in the app log",
  // Downloads through a link: reasons of the status their dialog asks (refused, broken off)
  "Export expired – please start it again",
  "Download expired – please start it again",
  "Export failed – see the app log",
  "Transfer interrupted",
  "Not enough free disk space for the export",
  // Answers of a Shelly and its address
  "Device not reachable ({error})",
  "The Shelly rejected the password",
  "The Shelly rejected the user name or password",
  "The Shelly requires a password – store it in the device's password dialog",
  "The Shelly temporarily blocks sign-ins (too many attempts) – wait a few minutes and try again",
  "The Shelly rejected the stored current password – nothing was changed",
  "Password protection was not confirmed as removed",
  "Password protection was not confirmed as removed ({error})",
  "The password was not changed – the previous password still works",
  "The password was not changed – the previous password still works ({error})",
  "The new password could not be confirmed – the previously stored password was kept",
  "The new password could not be confirmed – the previously stored password was kept ({error})",
  "Stored device password belongs to another device ID – enter it again",
  "Authentication with the Shelly failed",
  "Unexpected authentication request from the Shelly",
  "Incomplete authentication request from the Shelly",
  "Shelly rejected the request (HTTP {status})",
  "Invalid response from the device",
  "Response from the device too large",
  "Invalid authentication request from the Shelly",
  "The Shelly answered the WebSocket request with a redirect",
  "The Shelly answered with a redirect (HTTP {status}) – redirects are not followed",
  "The Shelly requires HTTPS – check the device again so the app switches to HTTPS",
  "The Shelly only accepts HTTPS and its certificate is not trusted yet – review it in the device's status",
  "The Shelly presents a different certificate than the one you trusted – nothing is checked, installed or backed up until you decide",
  "The Shelly is reached over HTTP – it has no certificate to review",
  "The certificate of the Shelly could not be read ({error})",
  "The certificate changed while you reviewed it – open the dialog again",
  "A password action is running on this Shelly – please try again afterwards",
  "The certificate of this Shelly is being trusted – please try again in a moment",
  "The certificate changed – review it on its own in the device's status",
  "The certificate is trusted already",
  "HTTPS is switched off on the Shelly – decide on its own in the device's status",
  "The Shelly no longer answers over HTTPS – nothing is sent over HTTP until you decide",
  "HTTPS is not switched off on this Shelly",
  "The Shelly answers over HTTPS again – check it again",
  "The Shelly did not answer over HTTP as the same device – nothing was changed",
  "The Shelly was checked meanwhile – nothing was changed, look at its status again",
  // Certificates created by this app (set up, replace, remove)
  "Another certificate action is running – wait until it has ended",
  "This Shelly cannot take a certificate from the app (Gen2 or later with firmware 2.0 or later, no battery device)",
  "The certificate state of the Shelly changed meanwhile – open the dialog again",
  "The Shelly did not accept the certificate and key ({error}) – nothing was pinned",
  "The Shelly did not answer over HTTPS after its restart – nothing was pinned; check it again later",
  "The Shelly presents a different certificate than the one just created – nothing was pinned",
  "The Shelly did not accept the removal of the certificate ({error})",
  "The Shelly took the removal but did not restart ({error}) – the certificate changes at its next restart",
  "The Shelly did not answer after its restart – check it again later",
  "The Shelly is reached over HTTPS already",
  "Unknown device",
  // One setting on multiple devices
  "Unknown setting",
  "removed from Home Assistant",
  "The access point can only be turned off on multiple devices",
  "not supported by this device",
  "Bluetooth runs automatically – no switch",
  "not on Gen 1",
  "value unknown – reload device info",
  "battery device asleep – wake it up and check it first",
  "not reachable at the last check – check it first",
  "error at the last check – check it first",
  "The Shelly accepted the request but did not apply it (read back: {value}) – nothing changed",
  "{error} – nothing changed",
  "Sent, but the Shelly could not be read back – check it again",
  "The device reported no usable Wi-Fi signal",
  // Refusals of the device health read (status dialog)
  "The battery device is asleep – wake it up and check it first",
  "The device was not reachable at the last check – check it first",
  "Unknown version format: {value}",
  "Invalid value for {key} in the answer",
  "Device reports: {error}",
  "Not supported by this device ({method})",
  "Incomplete device information from the Shelly",
  "Another Shelly answers at this address",
  "Another Shelly answers at this address – no backup was stored",
  "No device information (HTTP {status})",
  "Invalid device address",
  "Device ID unknown – run a check first",
  "No usable local device address in the device registry",
  "Host name {host} could not be resolved ({error})",
  "Host name {host} could not be resolved",
  "Device address {address} is not in a private network",
  "Device address {address} belongs to Home Assistant itself or its internal network – check the IP address of the device in the Shelly integration",
];

// Placeholders that hold a text of the server (translated as well)
const NESTED = new Set(["message", "offer", "error", "diagnosis"]);
// Deepest nesting followed (e.g. a beta offer that is an intermediate version)
const MAX_DEPTH = 3;

/** [regular expression, English text, placeholder names] of every text with a placeholder. */
const PATTERNS = SERVER_TEXTS.filter(text => text.includes("{")).map(text => {
  const names = [...text.matchAll(/\{(\w+)\}/g)].map(m => m[1]);
  const source = text.split(/\{\w+\}/).map(part => part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("(.+?)");
  return [new RegExp(`^${source}$`, "s"), text, names];
});

/** The text in the page language if it is a known text of the server, else unchanged. */
export function serverText(text, depth = 0) {
  if (!text || typeof text !== "string") return text;
  const direct = t(text);
  if (direct !== text || depth >= MAX_DEPTH) return direct;
  for (const [pattern, english, names] of PATTERNS) {
    const m = pattern.exec(text);
    if (!m) continue;
    const vars = Object.fromEntries(names.map((name, i) => [name, NESTED.has(name) ? serverText(m[i + 1], depth + 1) : m[i + 1]]));
    return t(english, vars);
  }
  return text;
}
