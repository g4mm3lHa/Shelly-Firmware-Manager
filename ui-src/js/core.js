// Core of the Ingress UI: shared state, HA theme, API calls, DOM helpers, tooltip and dialogs.
import {load} from "./main.js";
import {t} from "./i18n.js";
import {serverText} from "./server-texts.js";
export {t};

// Frontend of the Ingress UI.
// Security: all values are inserted via textContent (no innerHTML), so device
// names, changelogs or server responses cannot inject HTML/JS.
// Write calls send the CSRF token from the <meta> tag.
// Paths are relative so they work below the Ingress prefix.
const CSRF = document.querySelector("meta[name=csrf]").content;
// Inside the HA panel (Ingress iframe) HA shows the app name already: compact header on phones
if (window.parent !== window) document.documentElement.classList.add("embedded");
export const $ = id => document.getElementById(id);
export const ui = {state: null, firmware: [], firmwareTotal: 0, firmwareFree: null, logs: [], options: null, view: "devices",
  devFilter: "all", fwFilter: "all", logFilter: "all", rendered: "",
  backups: null,        // lists of the Backups tab (api/backups); null until fetched
  logsUnreadFrom: null, // Logs tab open: mark of the newest entry read before it was opened
  logsLoaded: 0,        // time of the last log fetch (0 = fetch at the next refresh)
  stateAt: 0};          // time the shown state body arrived (running seconds count on from it)
export const selected = new Set();       // device IDs ticked for a (multi) installation
export const openDetails = new Set();    // keys of expanded <details>, kept across re-renders

// ---------------------------------------------------------------- HA theme
// Via Ingress the page runs in an iframe on the same origin as HA, so the
// variables of the active theme are readable. ALL custom properties of the HA
// root element are copied; values that could load resources (url(), image(),
// @import, CSS escapes) are rejected, as are unusual names and huge values.
const UNSAFE_CSS = /url\s*\(|image(-set)?\s*\(|cross-fade\s*\(|element\s*\(|src\s*\(|@import|\\/i;
const VAR_NAME = /^--[A-Za-z0-9_-]{1,100}$/;
const MAX_VARS = 3000;
let themed = new Set();           // variables currently copied from HA

/** Mark the root element with the scheme of the theme in use (data-scheme light or dark):
 *  light when the card background is light. The tinted surfaces of style.css are weaker in
 *  light themes. The resolved colour is read from the page background (the card background). */
function markScheme() {
  const color = getComputedStyle(document.body || document.documentElement).backgroundColor;
  const parts = (color.match(/[\d.]+/g) || []).slice(0, 3).map(Number);
  if (parts.length < 3) return;
  const scale = color.startsWith("color(") ? 255 : 1;   // color(srgb r g b) of color-mix: 0..1
  const [r, g, b] = parts.map(v => v * scale);
  document.documentElement.dataset.scheme = 0.2126 * r + 0.7152 * g + 0.0722 * b > 128 ? "light" : "dark";
}

/** Copy the CSS variables of the active HA theme into this document, then mark its scheme. */
function applyTheme() {
  copyTheme();
  markScheme();
}

/** Copy the CSS variables of the active HA theme (only inside HA on the same origin). */
function copyTheme() {
  let src;
  try {
    if (window.parent === window) return;            // not embedded: keep the fallbacks
    src = window.parent.document.documentElement;
  } catch (e) { return; }                            // other origin: keep the fallbacks
  const cs = getComputedStyle(src), names = new Set();
  for (const list of [cs, src.style]) for (let i = 0; i < list.length; i++) if (list[i].startsWith("--")) names.add(list[i]);
  const root = document.documentElement.style, next = new Set();
  for (const name of names) {
    if (next.size >= MAX_VARS) break;
    const value = cs.getPropertyValue(name).trim();
    if (!VAR_NAME.test(name) || !value || value.length > 2000 || UNSAFE_CSS.test(value)) continue;
    root.setProperty(name, value); next.add(name);
  }
  for (const name of themed) if (!next.has(name)) root.removeProperty(name);
  themed = next;
}
applyTheme();
// Follow theme and light/dark changes in HA immediately
try {
  new MutationObserver(applyTheme).observe(window.parent.document.documentElement, {attributes: true, attributeFilter: ["style", "class"]});
} catch (e) { /* not embedded on the same origin */ }
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", applyTheme);

// ---------------------------------------------------------------- Helpers
/** Error of a refused request: the server text, the HTTP status in `status`. */
async function httpError(r) {
  const e = new Error(serverText(await r.text()) || r.status); e.status = r.status;
  return e;
}
/** GET without body, otherwise POST with JSON and CSRF token; errors throw with the server text. */
export async function api(path, body) {
  const opt = body === undefined ? {} : {method: "POST", headers: {"Content-Type": "application/json", "X-CSRF-Token": CSRF}, body: JSON.stringify(body)};
  const r = await fetch(path, opt);
  if (!r.ok) throw await httpError(r);
  return r.json();
}
// Home Assistant Ingress refuses request bodies above 16 MiB: files are sent in parts
// of at most this size (the server continues each part at the received size)
const UPLOAD_PART = 8 * 1048576;
/** Send a file as raw body in parts (firmware upload, store and backup imports – the only
 *  non-JSON writes); onProgress(sentBytes, totalBytes) after every part. Returns the
 *  answer to the last part; errors throw with the server text. */
export async function uploadFile(file, path = "api/firmware/upload", onProgress) {
  // Header values must be ASCII: other characters of the file name are replaced (display only)
  const name = file.name.replace(/[^\x20-\x7e]/g, "_").slice(0, 200);
  let transfer = null, answer = null;
  for (let offset = 0; offset < file.size || offset === 0; offset += UPLOAD_PART) {
    const headers = {"Content-Type": "application/octet-stream", "X-CSRF-Token": CSRF, "X-Filename": name,
      "X-Upload-Total": String(file.size), "X-Upload-Offset": String(offset)};
    if (transfer) headers["X-Upload-Transfer"] = transfer;
    const r = await fetch(path, {method: "POST", body: file.slice(offset, offset + UPLOAD_PART), headers});
    if (!r.ok) throw new Error(serverText(await r.text()) || r.status);
    answer = await r.json(); transfer = answer.transfer || null;
    if (onProgress) onProgress(Math.min(offset + UPLOAD_PART, file.size), file.size);
    if (!transfer) break;
  }
  return answer;
}
let stateTag = null, committed = null;   // ETag of the last 200 and the state it belongs to
const arrived = new WeakMap();   // state body -> time it arrived
/** Device state; conditional request: an unchanged state (304) reuses the last one (the
 *  running seconds of an installation step do not change its ETag: see stepSeconds). The
 *  status messages of the devices and the reason of the download base URL arrive in
 *  English and are translated here once, for every place that shows them. */
export async function getState() {
  stateTag = stateTag && ui.state === committed ? stateTag : null;   // the last 200 was not taken over: ask unconditionally
  const r = await fetch("api/state", stateTag && ui.state ? {headers: {"If-None-Match": stateTag}} : {});
  if (r.status === 304) return ui.state;
  if (!r.ok) throw await httpError(r);
  const s = await r.json();
  stateTag = r.headers.get("ETag"); committed = s;
  arrived.set(s, Date.now());
  for (const d of s.devices || []) d.message = serverText(d.message);
  if (s.download_base) s.download_base.message = serverText(s.download_base.message);
  return s;
}
/** Take over a state from getState: the running seconds count on from the arrival of
 *  that body (a body that was not taken over leaves the time of the shown one). */
export function takeState(s) {
  if (s !== ui.state) ui.stateAt = arrived.get(s) ?? Date.now();
  ui.state = s;
}
/** Create an element with optional text (always textContent) and class. */
export function el(tag, text, cls) { const e = document.createElement(tag); if (text != null) e.textContent = String(text); if (cls) e.className = cls; return e; }
/** Element with children. */
export function box(tag, cls, ...children) { const e = el(tag, null, cls); e.append(...children.filter(c => c != null)); return e; }
export const pad = n => String(n).padStart(2, "0");
/** YYYY-MM-DD of a date in local time. */
export const isoDay = d => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
/** YYYY-MM-DD HH:MM in local time. */
export function fmt(ts) {
  if (!ts) return t("never");   // every time without a value; other empty values show "–"
  const d = new Date(ts * 1000);
  return `${isoDay(d)} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
export const mb = n => (n / 1048576).toFixed(1) + " MB";
export const devUrl = d => `api/devices/${encodeURIComponent(d.id)}`;
// Link to the Shelly web UI (http, or https for a Shelly reached over HTTPS). The server
// only sends checked private IP addresses; the format is checked here once more.
const WEB_URL_RE = /^https?:\/\/(\d{1,3}(\.\d{1,3}){3}|\[[0-9a-fA-F:]+\])(:\d{1,5})?\/$/;
export const webUrl = d => WEB_URL_RE.test(d.web_url || "") ? d.web_url : null;
export const collator = new Intl.Collator("en", {numeric: true, sensitivity: "base"});

// Inline icons: Material Design Icons (Apache 2.0)
const ICONS = {
  // Area of Home Assistant (MDI "texture-box"): area filter of the Devices tab
  area: "M20 2H4C2.9 2 2 2.9 2 4V20C2 21.11 2.9 22 4 22H20C21.11 22 22 21.11 22 20V4C22 2.9 21.11 2 20 2M4 6L6 4H10.9L4 10.9V6M4 13.7L13.7 4H18.6L4 18.6V13.7M20 18L18 20H13.1L20 13.1V18M20 10.3L10.3 20H5.4L20 5.4V10.3Z",
  cloud: "M19.35,10.03C18.67,6.59 15.64,4 12,4C9.11,4 6.6,5.64 5.35,8.03C2.34,8.36 0,10.9 0,14A6,6 0 0,0 6,20H19A5,5 0 0,0 24,15C24,12.36 21.95,10.22 19.35,10.03Z",
  // Device health (status dialog): Wi-Fi signal, temperature and "Read again" (MDI "wifi", "thermometer", "refresh")
  wifi: "M12,21L15.6,16.2C14.6,15.45 13.35,15 12,15C10.65,15 9.4,15.45 8.4,16.2L12,21M12,3C7.95,3 4.21,4.34 1.2,6.6L3,9"
    + "C5.5,7.12 8.62,6 12,6C15.38,6 18.5,7.12 21,9L22.8,6.6C19.79,4.34 16.05,3 12,3M12,9C9.3,9 6.81,9.89 4.8,11.4L6.6,13.8"
    + "C8.1,12.67 9.97,12 12,12C14.03,12 15.9,12.67 17.4,13.8L19.2,11.4C17.19,9.89 14.7,9 12,9Z",
  thermometer: "M15,13V5A3,3 0 0,0 9,5V13A5,5 0 1,0 15,13M12,4A1,1 0 0,1 13,5V8H11V5A1,1 0 0,1 12,4Z",
  refresh: "M17.65,6.35C16.2,4.9 14.21,4 12,4A8,8 0 0,0 4,12A8,8 0 0,0 12,20C15.73,20 18.84,17.45 19.73,14H17.65"
    + "C16.83,16.33 14.61,18 12,18A6,6 0 0,1 6,12A6,6 0 0,1 12,6C13.66,6 15.14,6.69 16.22,7.78L13,11H20V4L17.65,6.35Z",
  clock: "M12,20A8,8 0 0,0 20,12A8,8 0 0,0 12,4A8,8 0 0,0 4,12A8,8 0 0,0 12,20M12,2A10,10 0 0,1 22,12A10,10 0 0,1 12,22C6.47,22 2,17.5 2,12A10,10 0 0,1 12,2M12.5,7V12.25L17,14.92L16.25,16.15L11,13V7H12.5Z",
  info: "M11,9H13V7H11M12,20C7.59,20 4,16.41 4,12C4,7.59 7.59,4 12,4C16.41,4 20,7.59 20,12C20,16.41 16.41,20 12,20M12,2A10,10 0 0,0 2,12A10,10 0 0,0 12,22A10,10 0 0,0 22,12A10,10 0 0,0 12,2M11,17H13V11H11V17Z",
  dots: "M12,16A2,2 0 0,1 14,18A2,2 0 0,1 12,20A2,2 0 0,1 10,18A2,2 0 0,1 12,16M12,10A2,2 0 0,1 14,12A2,2 0 0,1 12,14A2,2 0 0,1 10,12A2,2 0 0,1 12,10M12,4A2,2 0 0,1 14,6A2,2 0 0,1 12,8A2,2 0 0,1 10,6A2,2 0 0,1 12,4Z",
  restart: "M12,4C14.1,4 16.1,4.8 17.6,6.3C20.7,9.4 20.7,14.5 17.6,17.6C15.8,19.5 13.3,20.2 10.9,19.9L11.4,17.9C13.1,18.1 14.9,17.5 16.2,16.2C18.5,13.9 18.5,10.1 16.2,7.7C15.1,6.6 13.5,6 12,6V10.6L7,5.6L12,0.6V4M6.3,17.6C3.7,15 3.3,11 5.1,7.9L6.6,9.4C5.5,11.6 5.9,14.4 7.8,16.2C8.3,16.7 8.9,17.1 9.6,17.4L9,19.4C8,19 7.1,18.4 6.3,17.6Z",
  download: "M5,20H19V18H5M19,9H15V3H9V9H5L12,16L19,9Z",
  delete: "M19,4H15.5L14.5,3H9.5L8.5,4H5V6H19M6,19A2,2 0 0,0 8,21H16A2,2 0 0,0 18,19V7H6V19Z",
  copy: "M19,21H8V7H19M19,5H8A2,2 0 0,0 6,7V21A2,2 0 0,0 8,23H19A2,2 0 0,0 21,21V7A2,2 0 0,0 19,5M16,1H4A2,2 0 0,0 2,3V17H4V3H16V1Z",
  // Downgrade (Firmware tab, older versions)
  history: "M13.5,8H12V13L16.28,15.54L17,14.33L13.5,12.25V8M13,3A9,9 0 0,0 4,12H1L4.96,16.03L9,12H6A7,7 0 0,1 13,5A7,7 0 0,1 20,12A7,7 0 0,1 13,19C11.07,19 9.32,18.21 8.06,16.94L6.64,18.36C8.27,20 10.5,21 13,21A9,9 0 0,0 22,12A9,9 0 0,0 13,3Z",
  // Toolbar tools: search (magnify) and sort (lines of falling length); sort directions
  search: "M9.5,3A6.5,6.5 0 0,1 16,9.5C16,11.11 15.41,12.59 14.44,13.73L14.71,14H15.5L20.5,19L19,20.5L14,15.5V14.71L13.73,14.44C12.59,15.41 11.11,16 9.5,16A6.5,6.5 0 0,1 3,9.5A6.5,6.5 0 0,1 9.5,3M9.5,5C7,5 5,7 5,9.5C5,12 7,14 9.5,14C12,14 14,12 14,9.5C14,7 12,5 9.5,5Z",
  sort: "M3,13H15V11H3M3,6V8H21V6M3,18H9V16H3V18Z",
  // Filter tool of the toolbars (MDI "filter-variant")
  filter: "M6,13H18V11H6M3,6V8H21V6M10,18H14V16H10V18Z",
  // Device without usable address (MDI "alert", warning triangle)
  warn: "M13,14H11V10H13M13,18H11V16H13M1,21H23L12,2L1,21Z",
  up: "M13,20H11V8L5.5,13.5L4.08,12.08L12,4.16L19.92,12.08L18.5,13.5L13,8V20Z",
  down: "M11,4H13V16L18.5,10.5L19.92,11.92L12,19.84L4.08,11.92L5.5,10.5L11,16V4Z",
  // Message dialogs: success check and warning exclamation mark (errors use "close")
  check: "M21,7L9,19L3.5,13.5L4.91,12.09L9,16.17L19.59,5.59L21,7Z",
  alert: "M10,3H14V14H10V3M10,21V17H14V21H10Z",
  close: "M19,6.41L17.59,5L12,10.59L6.41,5L5,6.41L10.59,12L5,17.59L6.41,19L12,13.41L17.59,19L19,17.59L13.41,12L19,6.41Z",
  // Action column: flash (power-on action), leaf, lock, access point, bluetooth, link (actions),
  // calendar, bug (websocket debug log), pencil
  eco: "M17,8C8,10 5.9,16.17 3.82,21.34L5.71,22L6.66,19.7C7.14,19.87 7.64,20 8,20C19,20 22,3 22,3C21,5 14,5.25 9,6.25C4,7.25 2,11.5 2,13.5C2,15.5 3.75,17.25 3.75,17.25C7,8 17,8 17,8Z",
  // HTTPS of a Shelly: action icon, row menu and its popup (MDI "certificate")
  certificate: "M4,3C2.89,3 2,3.89 2,5V15A2,2 0 0,0 4,17H12V22L15,19L18,22V17H20A2,2 0 0,0 22,15V8L22,6V5A2,2 0 0,0 20,3H16V3H4" +
    "M12,5L15,7L18,5V8.5L21,10L18,11.5V15L15,13L12,15V11.5L9,10L12,8.5V5M4,5H9V7H4V5M4,9H7V11H4V9M4,13H9V15H4V13Z",
  lock: "M12,17A2,2 0 0,0 14,15C14,13.89 13.1,13 12,13A2,2 0 0,0 10,15A2,2 0 0,0 12,17M18,8A2,2 0 0,1 20,10V20A2,2 0 0,1 18,22H6A2,2 0 0,1 4,20V10C4,8.89 4.9,8 6,8H7V6A5,5 0 0,1 12,1A5,5 0 0,1 17,6V8H18M12,3A3,3 0 0,0 9,6V8H15V6A3,3 0 0,0 12,3Z",
  // Pin: a backup marked "Kept" (never removed automatically)
  pin: "M16,12V4H17V2H7V4H8V12L6,14V16H11.2V22H12.8V16H18V14L16,12Z",
  // Key (MDI "key"): keys of device backups
  key: "M7,14C5.9,14 5,13.1 5,12C5,10.9 5.9,10 7,10C8.1,10 9,10.9 9,12C9,13.1 8.1,14 7,14M12.6,10C11.8,7.7 9.6,6 7,6"
    + "C3.7,6 1,8.7 1,12C1,15.3 3.7,18 7,18C9.6,18 11.8,16.3 12.6,14H16V18H20V14H23V10H12.6Z",
  ap: "M4.93,4.93C3.12,6.74 2,9.24 2,12C2,14.76 3.12,17.26 4.93,19.07L6.34,17.66C4.89,16.22 4,14.22 4,12C4,9.79 4.89,7.78 6.34,6.34L4.93,4.93M19.07,4.93L17.66,6.34C19.11,7.78 20,9.79 20,12C20,14.22 19.11,16.22 17.66,17.66L19.07,19.07C20.88,17.26 22,14.76 22,12C22,9.24 20.88,6.74 19.07,4.93M7.76,7.76C6.67,8.85 6,10.35 6,12C6,13.65 6.67,15.15 7.76,16.24L9.17,14.83C8.45,14.11 8,13.11 8,12C8,10.89 8.45,9.89 9.17,9.17L7.76,7.76M16.24,7.76L14.83,9.17C15.55,9.89 16,10.89 16,12C16,13.11 15.55,14.11 14.83,14.83L16.24,16.24C17.33,15.15 18,13.65 18,12C18,10.35 17.33,8.85 16.24,7.76M12,10A2,2 0 0,0 10,12A2,2 0 0,0 12,14A2,2 0 0,0 14,12A2,2 0 0,0 12,10Z",
  bug: "M14,12H10V10H14M14,16H10V14H14M20,8H17.19C16.74,7.22 16.12,6.55 15.37,6.04L17,4.41L15.59,3L13.42,5.17C12.96,5.06 12.5,5 12,5C11.5,5 11.04,5.06 10.59,5.17L8.41,3L7,4.41L8.62,6.04C7.88,6.55 7.26,7.22 6.81,8H4V10H6.09C6.04,10.33 6,10.66 6,11V12H4V14H6V15C6,15.34 6.04,15.67 6.09,16H4V18H6.81C7.85,19.79 9.78,21 12,21C14.22,21 16.15,19.79 17.19,18H20V16H17.91C17.96,15.67 18,15.34 18,15V14H20V12H18V11C18,10.66 17.96,10.33 17.91,10H20V8Z",
  // Installation dialog title: firmware chip
  chip: "M6,4H18V5H21V7H18V9H21V11H18V13H21V15H18V17H21V19H18V20H6V19H3V17H6V15H3V13H6V11H3V9H6V7H3V5H6V4M11,15V18H12V15H11M13,15V18H14V15H13M15,15V18H16V15H15Z",
  upload: "M9,16V10H5L12,3L19,10H15V16H9M5,20V18H19V20H5Z",
  ble: "M14.88,16.29L13,18.17V14.41M13,5.83L14.88,7.71L13,9.58M17.71,7.71L12,2H11V9.58L6.41,5L5,6.41L10.59,12L5,17.58L6.41,19L11,14.41V22H12L17.71,16.29L13.41,12L17.71,7.71Z",
  aop: "M7,2V13H10V22L17,10H13L17,2H7Z",
  actions: "M10.59,13.41C11,13.8 11,14.44 10.59,14.83C10.2,15.22 9.56,15.22 9.17,14.83C7.22,12.88 7.22,9.71 9.17,7.76L12.71,4.22C14.66,2.27 17.83,2.27 19.78,4.22C21.73,6.17 21.73,9.34 19.78,11.29L18.29,12.78C18.3,11.96 18.17,11.14 17.89,10.36L18.36,9.88C19.54,8.71 19.54,6.81 18.36,5.64C17.19,4.46 15.29,4.46 14.12,5.64L10.59,9.17C9.41,10.34 9.41,12.24 10.59,13.41M13.41,9.17C13.8,8.78 14.44,8.78 14.83,9.17C16.78,11.12 16.78,14.29 14.83,16.24L11.29,19.78C9.34,21.73 6.17,21.73 4.22,19.78C2.27,17.83 2.27,14.66 4.22,12.71L5.71,11.22C5.7,12.04 5.83,12.86 6.11,13.65L5.64,14.12C4.46,15.29 4.46,17.19 5.64,18.36C6.81,19.54 8.71,19.54 9.88,18.36L13.41,14.83C14.59,13.66 14.59,11.76 13.41,10.59C13,10.2 13,9.56 13.41,9.17Z",
  schedules: "M19,19H5V8H19M16,1V3H8V1H6V3H5C3.89,3 3,3.89 3,5V19A2,2 0 0,0 5,21H19A2,2 0 0,0 21,19V5C21,3.89 20.1,3 19,3H18V1M17,12H12V17H17V12Z",
  // Changelog of a stored firmware (same document shape as the Logs tab icon)
  changelog: "M5,3C3.89,3 3,3.89 3,5V19A2,2 0 0,0 5,21H19A2,2 0 0,0 21,19V5C21,3.89 20.1,3 19,3H5M5,5H19V19H5V5M7,7V9H17V7H7M7,11V13H17V11H7M7,15V17H14V15H7Z",
  // Settings tab, Firmware store card: export / import
  exportIcon: "M23,12L19,8V11H10V13H19V16M1,18V6C1,4.89 1.9,4 3,4H15A2,2 0 0,1 17,6V9H15V6H3V18H15V15H17V18A2,2 0 0,1 15,20H3A2,2 0 0,1 1,18Z",
  importIcon: "M14,12L10,8V11H2V13H10V16M20,18V6C20,4.89 19.1,4 18,4H6A2,2 0 0,0 4,6V9H6V6H18V18H6V15H4V18A2,2 0 0,0 6,20H18A2,2 0 0,0 20,18Z",
  // Battery device marker after the device name (outline with a half-full bar)
  battery: "M16,20H8V6H16M16.67,4H15V2H9V4H7.33A1.33,1.33 0 0,0 6,5.33V20.67C6,21.4 6.6,22 7.33,22H16.67A1.33,1.33 0 0,0 18,20.67V5.33C18,4.6 17.4,4 16.67,4M15,13H9V18H15V13Z",
  // Column chooser of the Devices tab (MDI "view-column-outline")
  columns: "M4,5V18H21V5H4M14,7V16H11V7H14M6,7H9V16H6V7M19,16H16V7H19V16Z",
  plus: "M19,13H13V19H11V13H5V11H11V5H13V11H19V13Z",
  // Action icons of the Devices table: chooser in the column head (MDI "tune"), its order arrows
  // (MDI "chevron-up" / "chevron-down") and the icons of row menu entries: check for updates
  // (MDI "update"), reload device info (MDI "sync"), open web UI (MDI "open-in-new"), ignore (MDI "eye-off")
  tune: "M3,17V19H9V17H3M3,5V7H13V5H3M13,21V19H21V17H13V15H11V21H13M7,9V11H3V13H7V15H9V9H7M21,13V11H11V13H21M15,9H17V7H21V5H17V3H15V9Z",
  chevronUp: "M7.41,15.41L12,10.83L16.59,15.41L18,14L12,8L6,14L7.41,15.41Z",
  chevronDown: "M7.41,8.58L12,13.17L16.59,8.58L18,10L12,16L6,10L7.41,8.58Z",
  update: "M21,10.12H14.22L16.96,7.3C14.23,4.6 9.81,4.5 7.08,7.2C4.35,9.91 4.35,14.28 7.08,17C9.81,19.7 14.23,19.7 16.96,17C18.32,15.65 " +
    "19,14.08 19,12.1H21C21,14.08 20.12,16.65 18.36,18.39C14.85,21.87 9.15,21.87 5.64,18.39C2.14,14.92 2.11,9.28 5.62,5.81C9.13,2.34 " +
    "14.76,2.34 18.27,5.81L21,3V10.12M12.5,8V12.25L16,14.33L15.28,15.54L11,13V8H12.5Z",
  sync: "M12,18A6,6 0 0,1 6,12C6,11 6.25,10.03 6.7,9.2L5.24,7.74C4.46,8.97 4,10.43 4,12A8,8 0 0,0 " +
    "12,20V23L16,19L12,15M12,4V1L8,5L12,9V6A6,6 0 0,1 18,12C18,13 17.75,13.97 17.3,14.8L18.76,16.26C19.54,15.03 20,13.57 20,12A8,8 0 " +
    "0,0 12,4Z",
  openNew: "M14,3V5H17.59L7.76,14.83L9.17,16.24L19,6.41V10H21V3M19,19H5V5H12V3H5C3.89,3 3,3.9 3,5V19A2,2 0 0,0 5,21H19A2,2 0 0,0 21,19V12H19V19Z",
  eyeOff: "M11.83,9L15,12.16C15,12.11 15,12.05 15,12A3,3 0 0,0 12,9C11.94,9 11.89,9 11.83,9M7.53,9.8L9.08,11.35C9.03,11.56 9,11.77 9,12A3,3 0 " +
    "0,0 12,15C12.22,15 12.44,14.97 12.65,14.92L14.2,16.47C13.53,16.8 12.79,17 12,17A5,5 0 0,1 7,12C7,11.21 7.2,10.47 " +
    "7.53,9.8M2,4.27L4.28,6.55L4.73,7C3.08,8.3 1.78,10 1,12C2.73,16.39 7,19.5 12,19.5C13.55,19.5 15.03,19.2 " +
    "16.38,18.66L16.81,19.08L19.73,22L21,20.73L3.27,3M12,7A5,5 0 0,1 17,12C17,12.64 16.87,13.26 16.64,13.82L19.57,16.75C21.07,15.5 " +
    "22.27,13.86 23,12C21.27,7.61 17,4.5 12,4.5C10.6,4.5 9.26,4.75 8,5.2L10.17,7.35C10.74,7.13 11.35,7 12,7Z",
  // Backups: tab, "Back up now", restore dialogs (MDI "backup-restore")
  backup: "M12,3A9,9 0 0,0 3,12H0L4,16L8,12H5A7,7 0 0,1 12,5A7,7 0 0,1 19,12A7,7 0 0,1 12,19C10.5,19 9.09,18.5 7.94,17.7L6.5,19.14C8.04,20.3 9.94,21 12,21A9,9 0 0,0 21,12A9,9 0 0,0 12,3M14,12A2,2 0 0,0 12,10A2,2 0 0,0 10,12A2,2 0 0,0 12,14A2,2 0 0,0 14,12Z",
  // Default configuration: row menu, action icon and its dialogs (MDI "file-cog")
  fileCog: "M6,2C4.89,2 4,2.89 4,4V20C4,21.11 4.89,22 6,22H12.68A7,7 0 0,1 12,19A7,7 0 0,1 19,12A7,7 0 0,1 20,12.08V8L14,2H6M13,3.5L18.5,9H13V3.5" +
    "M18,14C17.87,14 17.76,14.09 17.74,14.21L17.55,15.53C17.25,15.66 16.96,15.82 16.7,16L15.46,15.5C15.35,15.5 15.22,15.5 15.15,15.63" +
    "L14.15,17.36C14.09,17.47 14.11,17.6 14.21,17.68L15.27,18.5C15.25,18.67 15.24,18.83 15.24,19C15.24,19.17 15.25,19.33 15.27,19.5" +
    "L14.21,20.32C14.12,20.4 14.09,20.53 14.15,20.64L15.15,22.37C15.21,22.5 15.34,22.5 15.46,22.5L16.7,22C16.96,22.18 17.24,22.35 17.55,22.47" +
    "L17.74,23.79C17.76,23.91 17.86,24 18,24H20C20.11,24 20.22,23.91 20.24,23.79L20.43,22.47C20.73,22.34 21,22.18 21.27,22L22.5,22.5" +
    "C22.63,22.5 22.76,22.5 22.83,22.37L23.83,20.64C23.89,20.53 23.86,20.4 23.77,20.32L22.7,19.5C22.72,19.33 22.74,19.17 22.74,19" +
    "C22.74,18.83 22.73,18.67 22.7,18.5L23.76,17.68C23.85,17.6 23.88,17.47 23.82,17.36L22.82,15.63C22.76,15.5 22.63,15.5 22.5,15.5L21.27,16" +
    "C21,15.82 20.73,15.65 20.42,15.53L20.23,14.21C20.22,14.09 20.11,14 20,14H18M19,17.5C19.83,17.5 20.5,18.17 20.5,19C20.5,19.83 19.83,20.5 19,20.5" +
    "C18.16,20.5 17.5,19.83 17.5,19C17.5,18.17 18.17,17.5 19,17.5Z",
  play: "M8,5.14V19.14L19,12.14L8,5.14Z",
  pencil: "M20.71,7.04C21.1,6.65 21.1,6 20.71,5.63L18.37,3.29C18,2.9 17.35,2.9 16.96,3.29L15.12,5.12L18.87,8.87M3,17.25V21H6.75L17.81,9.93L14.06,6.18L3,17.25Z",
};
/** Inline SVG icon from a path. */
export function icon(name) {
  const ns = "http://www.w3.org/2000/svg", svg = document.createElementNS(ns, "svg"), path = document.createElementNS(ns, "path");
  svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("aria-hidden", "true"); svg.classList.add("svg");
  path.setAttribute("d", ICONS[name]); svg.append(path); return svg;
}
/** Round icon button with accessible label; the label is its tooltip. */
export function iconButton(name, label, onclick, cls) {
  const b = el("button", null, "icon" + (cls ? " " + cls : "")); labelTip(b, label);
  b.append(icon(name)); if (onclick) b.onclick = onclick; return b;
}
/** Settings kept per end device (browser storage); null if missing or unreadable. */
export function loadLocal(key) {
  try { return JSON.parse(localStorage.getItem(`shelly-firmware-manager:${key}`) || "null"); }
  catch (e) { return null; }   // storage blocked or damaged: defaults
}
/** Store a setting per end device; without browser storage it lasts for this page only. */
export function saveLocal(key, value) {
  try { localStorage.setItem(`shelly-firmware-manager:${key}`, JSON.stringify(value)); } catch (e) { /* page only */ }
}
// ---- Toolbar tools
// Search, sort and filter are small round icons at the start of a toolbar; a click opens a
// popover below the icon (phones: full width below the first toolbar row). Only one
// popover is open at a time; a click outside it or Escape closes it.
/** Close every open toolbar popover. */
function closeTools() {
  for (const t of document.querySelectorAll(".tool.open")) {
    t.classList.remove("open"); t.querySelector(".tool-pop").hidden = true;
    t.querySelector(".tool-btn").setAttribute("aria-expanded", "false");
  }
}
/** Round toolbar icon with a popover holding content. Returns {node, button}. */
export function toolButton(name, label, ...content) {
  const b = iconButton(name, label, null, "tool-btn"); b.type = "button";
  b.setAttribute("aria-haspopup", "true"); b.setAttribute("aria-expanded", "false");
  const pop = box("div", "tool-pop", ...content); pop.hidden = true;
  const wrap = box("div", "tool", b, pop);
  b.onclick = () => {
    const opening = pop.hidden;
    closeTools(); hideTip();
    if (!opening) return;
    wrap.classList.add("open"); pop.hidden = false; b.setAttribute("aria-expanded", "true");
    const first = pop.querySelector("input,[aria-checked=true],button"); if (first) first.focus();
  };
  return {node: wrap, button: b};
}
document.addEventListener("click", e => { if (!e.target.closest(".tool")) closeTools(); });
document.addEventListener("keydown", e => {
  if (e.key !== "Escape") return;
  const open = document.querySelector(".tool.open .tool-btn");
  if (open) { closeTools(); open.focus(); }
});
/** Search tool: moves the given search input into the popover of a search icon (in
 *  place of the input); a dot on the icon marks a set search text. Enter closes it. */
export function searchTool(input) {
  const parent = input.parentNode, next = input.nextSibling;
  const tool = toolButton("search", input.getAttribute("aria-label") || t("Search"), input);
  parent.insertBefore(tool.node, next);
  const mark = () => tool.button.classList.toggle("has-value", !!input.value.trim());
  input.addEventListener("input", mark);
  // preventDefault: the key press would otherwise reach the focused icon and reopen it
  input.addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); closeTools(); tool.button.focus(); } });
  mark();
}
/** Sort tool of a toolbar: popover with the fields and the direction (Ascending /
 *  Descending). fields: [[key, label], …]; onChange([key, dir]) is called on every
 *  change. Returns the node and set([key, dir]) to show the current order. */
export function sortControl(fields, onChange) {
  let current = [fields[0][0], "asc"];
  const item = (text, value, pick) => {
    const b = el("button", text, "sort-item"); b.type = "button"; b.role = "menuitemradio"; b.dataset.value = value;
    b.onclick = () => onChange(pick()); return b;
  };
  const byField = fields.map(([key, label]) => item(label, key, () => [key, current[1]]));
  const byDir = [["asc", t("Ascending"), "up"], ["desc", t("Descending"), "down"]].map(([dir, label, arrow]) => {
    const b = item(label, dir, () => [current[0], dir]); b.prepend(icon(arrow)); return b;
  });
  const menu = box("div", "sort-menu", el("div", t("Sort by"), "pop-title"), ...byField, el("hr"), ...byDir);
  menu.role = "menu";
  const tool = toolButton("sort", t("Sort"), menu);
  const set = value => {
    current = value;
    for (const b of byField) b.setAttribute("aria-checked", String(b.dataset.value === value[0]));
    for (const b of byDir) b.setAttribute("aria-checked", String(b.dataset.value === value[1]));
    const field = (fields.find(f => f[0] === value[0]) || fields[0])[1];
    const text = t("Sort: {field} · {direction}", {field, direction: value[1] === "desc" ? t("Descending") : t("Ascending")});
    labelTip(tool.button, text);
  };
  set(current);
  return {node: tool.node, set};
}
/** Filter tool of a toolbar: popover "Filter" with one entry per filter (label, count
 *  right, check mark at the chosen one, optional tooltip on hover/focus) – look and
 *  behaviour of the sort tool; a dot on the icon while another filter than the first
 *  ("All") is chosen. items: [[key, label, tip?], …] (tip: function returning the
 *  text or null); onChange(key) is called on a choice. Returns the node and
 *  set(key, counts) to show the choice and the counts ({key: number}). */
export function filterControl(items, onChange) {
  const buttons = items.map(([key, label, tip]) => {
    const b = el("button", null, "sort-item filter-item"); b.type = "button"; b.role = "menuitemradio"; b.dataset.value = key;
    b.append(el("span", label), el("span", null, "count"));
    if (tip) attachTip(b, tip);
    b.onclick = () => onChange(key); return b;
  });
  const menu = box("div", "sort-menu", el("div", t("Filter"), "pop-title"), ...buttons);
  menu.role = "menu";
  const tool = toolButton("filter", t("Filter"), menu);
  const set = (current, counts) => {
    for (const b of buttons) {
      b.setAttribute("aria-checked", String(b.dataset.value === current));
      b.lastChild.textContent = String(counts[b.dataset.value] ?? "");
    }
    const label = (items.find(i => i[0] === current) || items[0])[1];
    tool.button.classList.toggle("has-value", current !== items[0][0]);
    const text = t("Filter: {label}", {label});
    labelTip(tool.button, text);
  };
  return {node: tool.node, set};
}
/** <details> whose open state survives re-rendering; summary: a text or a list of nodes. */
export function keptDetails(key, summary, content) {
  const d = el("details"); d.open = openDetails.has(key);
  d.ontoggle = () => { d.open ? openDetails.add(key) : openDetails.delete(key); };
  d.append(Array.isArray(summary) ? box("summary", null, ...summary) : el("summary", summary), content); return d;
}
/** Copy text to the clipboard. True if copied.
 *  The Clipboard API is missing or refused outside a secure context (e.g. Home
 *  Assistant over plain HTTP) and in frames without clipboard permission; then a
 *  selected helper field is copied. An open modal dialog makes everything outside it
 *  inert (no selection possible), so the helper field is placed inside the dialog. */
export async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch (e) { /* fallback below */ }
  const helper = el("textarea", null, "copy-helper"); helper.value = text; helper.readOnly = true;
  const focused = document.activeElement;
  (dlg.open ? dlg : document.body).append(helper);
  helper.focus(); helper.select(); helper.setSelectionRange(0, text.length);
  let ok;
  try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
  helper.remove(); if (focused instanceof HTMLElement) focused.focus();
  return ok;
}

// ---------------------------------------------------------------- Tooltip
const tip = $("tip");
let tipOwner = null;              // node whose tooltip is shown
let tipTapped = false;            // shown by a tap (a second tap hides it; hover does not count)
// Type of the last pointerdown ("mouse", "touch", "pen"): a following click is a tap
// if it was not the mouse (click.pointerType is not reported by every browser)
let lastPointer = "mouse";
const isTap = () => lastPointer !== "mouse";
/** Show text as tooltip below (or above) node; tapped = shown by a touch or pen tap. */
function showTip(node, t, tapped = false) {
  if (!t) return;
  tip.textContent = t; tip.hidden = false; tipOwner = node; tipTapped = tapped;
  const r = node.getBoundingClientRect(), w = tip.offsetWidth, h = tip.offsetHeight;
  tip.style.left = Math.max(4, Math.min(r.left, innerWidth - w - 4)) + "px";
  tip.style.top = (r.bottom + h + 8 > innerHeight ? r.top - h - 6 : r.bottom + 6) + "px";
}
/** Hide the tooltip. */
export function hideTip() { tip.hidden = true; tipOwner = null; }
/** Tooltip on mouse hover and keyboard focus; text() is evaluated when shown. Focus
 *  only shows it when focus came from the keyboard (:focus-visible).
 *  tap = the node has no action of its own: a touch or pen tap toggles the tooltip
 *  (and does nothing else – e.g. a label does not focus its control). Without tap a
 *  tap only runs the node's action (opens a popup, a link …) and shows no tooltip. */
export function attachTip(node, text, tap = false) {
  node.addEventListener("pointerenter", e => { if (e.pointerType === "mouse") showTip(node, text()); });
  node.addEventListener("focus", () => { if (node.matches(":focus-visible")) showTip(node, text()); });
  node.addEventListener("pointerleave", e => { if (e.pointerType === "mouse" && tipOwner === node) hideTip(); });
  node.addEventListener("blur", () => { if (tipOwner === node) hideTip(); });
  if (!tap) { node.addEventListener("pointerdown", e => { if (e.pointerType !== "mouse") hideTip(); }); return; }
  node.addEventListener("click", e => {
    // Controls inside the node (copy, pencil …) keep their own action
    const control = e.target.closest("button,a,input,select,textarea");
    if (!isTap() || (control && control !== node && node.contains(control))) return;
    e.preventDefault();
    if (tipOwner === node && tipTapped && !tip.hidden) hideTip(); else showTip(node, text(), true);
  });
}
// The app's own tooltip replaces the browser's (title attribute) everywhere: it looks the
// same on every element, shows at once and also works on touch devices.
const tipped = new WeakSet();     // nodes with an attached tooltip of setTip
/** Tooltip text of a node in place of a title (icon buttons, toolbar tools, "Install",
 *  links, column heads): shown on mouse hover and keyboard focus; a tap runs the node's
 *  action as before. "" removes the text. A disabled button shows it on a tap too. */
export function setTip(node, text) {
  node.dataset.tip = text || "";
  if (!tipped.has(node)) { tipped.add(node); attachTip(node, () => node.dataset.tip); }
}
/** Tooltip and accessible name of a control without a visible label (both the same text). */
export function labelTip(node, text) { setTip(node, text); node.setAttribute("aria-label", text); }
// Touch: a tap elsewhere and scrolling hide the tooltip. A tap on a disabled button
// shows its tooltip (the reason why it is disabled): it has no action and receives no
// click, but pointer events.
document.addEventListener("pointerdown", e => {
  lastPointer = e.pointerType || "mouse";
  if (isTap() && tipOwner && !tipOwner.contains(e.target)) hideTip();
}, true);
document.addEventListener("pointerup", e => {
  const b = e.pointerType !== "mouse" && e.target.closest && e.target.closest("button:disabled[data-tip]");
  if (b && b.dataset.tip) showTip(b, b.dataset.tip, true);
}, true);
addEventListener("scroll", () => { if (isTap()) hideTip(); }, true);
$("fw-info").append(icon("info"));
attachTip($("fw-info"), () => $("fw-info").dataset.tip);

// ---------------------------------------------------------------- Keyboard focus
// The lists are redrawn as a whole. The node that had the keyboard focus is replaced by
// a new one then, so the focus is put on the node that took its place: found by its row
// (data-key of the row), its tag and its label.
/** What a control is recognised by after a redraw: its accessible name, else its text. */
const focusLabel = node => node.getAttribute("aria-label") ?? node.textContent.trim().slice(0, 80);
/** Where a node stands below root: its row (nearest data-key), tag, label and place
 *  among the nodes of that tag and label in the row (without a row: in root). */
function focusMark(root, node) {
  const row = node.closest("[data-key]"), scope = row && root.contains(row) ? row : root, label = focusLabel(node);
  const same = [...scope.querySelectorAll(node.tagName)].filter(n => focusLabel(n) === label);
  return {key: scope === root ? null : row.dataset.key, tag: node.tagName, label, nth: same.indexOf(node)};
}
/** The node standing where the marked one stood (null: its row or the node is gone). */
function focusTarget(root, mark) {
  const scope = mark.key == null ? root : [...root.querySelectorAll("[data-key]")].find(n => n.dataset.key === mark.key);
  if (!scope) return null;
  const same = [...scope.querySelectorAll(mark.tag)].filter(n => focusLabel(n) === mark.label);
  return same[mark.nth] || same[0] || null;
}
/** Redraw something below root with draw() and keep the keyboard focus where it was.
 *  A tooltip that was not shown before does not appear by the returning focus. */
export function keepFocus(root, draw) {
  const active = document.activeElement;
  const mark = active && active !== root && root.contains(active) ? focusMark(root, active) : null, tipShown = tipOwner === active;
  draw();
  if (!mark || root.contains(document.activeElement)) return;   // nothing to keep, or the redraw set the focus itself
  const node = focusTarget(root, mark);
  if (!node) return;
  node.focus({preventScroll: true});
  if (!tipShown) hideTip();
}

// ---------------------------------------------------------------- Dialog
// One dialog for everything: title + close, content, buttons bottom right.
// buttons: [{text, kind: "primary"|"danger"|"", action, cancel, hold}] – a button without
// action closes the dialog; actions decide themselves (close or new content). The X and
// the Escape key run the action of the button marked cancel (e.g. discard a staged file,
// return to the list), otherwise they close the dialog. hold on the cancel button: the
// dialog closes only through closeModal – a close by the browser itself (Escape pressed
// again and again, the back gesture of a phone) opens it again and runs the cancel action.
// A closed dialog keeps nothing of its content: one-time passwords, keys and typed
// passwords leave the page with it.
// Keyboard and screen readers: the dialog is named by its title; a new dialog starts with
// the focus on its first control (the close icon; a dialog may then focus a field of its
// own), a step that removed the focused control puts it there too, so the focus never
// falls back to the page behind it. Closing returns the focus to where it was.
const dlg = $("dlg");
let opener = null;   // where the focus was when the dialog opened: {root, mark} (see keepFocus)
let dismiss = null;  // action of the cancel button of the shown step (X and Escape), null: close
let held = false;    // the shown step closes only through closeModal (hold of its cancel button)
let steps = 0;       // counts the steps: every modal(), every cancel and every request started for a step (stepAnswer)
/** Test for a request whose answer changes the dialog: true while the dialog is still at the step it shows now (no
 *  other step, not cancelled, not closed; without a dialog: none was opened meanwhile). */
export function dialogStep() {
  const at = steps, open = dlg.open;
  return () => at === steps && dlg.open === open;
}
/** Answer of request() for the next step of the dialog; of several started ones only the last counts. Resolves to
 *  undefined when it failed (the error is shown) or when the dialog was closed, cancelled or replaced meanwhile. */
export async function stepAnswer(title, titleIcon, request) {
  steps++;
  const open = dialogStep();
  try {
    const answer = await request();
    return open() ? answer : undefined;
  } catch (e) {
    if (open()) message(title, e.message, "error", titleIcon);
    return undefined;
  }
}
/** Open (or replace the content of) the dialog. titleIcon: optional icon name before
 *  the title; its colour comes from the class ti-<name> (style.css). */
export function modal(title, content, buttons = [{text: t("Close")}], titleIcon) {
  steps++;
  const head = $("dlg-title");
  head.replaceChildren(el("span", title));
  if (titleIcon) { const i = icon(titleIcon); i.classList.add("ti", "ti-" + titleIcon); head.prepend(i); }
  $("dlg-body").replaceChildren(...content);
  const cancel = buttons.find(b => b.cancel) || {};
  dismiss = cancel.action || null; held = !!cancel.hold;
  $("dlg-btns").replaceChildren(...buttons.map(({text, kind, action, cancel: leaves}) => {
    const b = el("button", text, kind || "");
    b.onclick = async () => {
      if (!action) { closeModal(); return; }
      for (const x of $("dlg-btns").children) x.disabled = true;
      if (leaves) steps++;   // cancelled: an answer still on its way no longer counts
      await action();
    };
    return b;
  }));
  const opening = !dlg.open;
  if (opening) {
    const active = document.activeElement, root = active && active.closest("section");
    opener = root ? {root, mark: focusMark(root, active)} : null;
    lockPage(true); dlg.showModal();
  }
  // Opening, or a step replaced the control that had the focus: the first control gets it
  if (opening || !dlg.contains(document.activeElement)) { const first = dlg.querySelector(CONTROLS); if (first) first.focus({preventScroll: true}); }
}
// Controls that can take the keyboard focus (the first one in the dialog gets it)
const CONTROLS = "button:not(:disabled),a[href],input:not(:disabled),select:not(:disabled),textarea:not(:disabled),summary";
/** Close the dialog and refresh. */
export function closeModal() { held = false; if (dlg.open) dlg.close(); load(); }
/** True while the dialog is open. */
export const modalOpen = () => dlg.open;
/** The page behind an open dialog does not scroll (the dialog's own content does). The
 *  width the hidden scrollbar took is kept as padding, so the page does not jump. */
function lockPage(on) {
  const root = document.documentElement;
  document.body.style.paddingRight = on ? `${Math.max(0, innerWidth - root.clientWidth)}px` : "";
  root.classList.toggle("dlg-open", on);
}
// Every way of closing ends the lock: a button, the X and the Escape key. The browser
// returns the focus to the node that had it; if the list was redrawn meanwhile, the node
// in its place gets it. A step that holds the dialog opens again instead; a dialog that
// stays closed is emptied (no password or key stays in the page).
dlg.addEventListener("close", () => {
  if (dlg.open) return;
  if (held) { dlg.showModal(); dismissDialog(); return; }
  $("dlg-body").replaceChildren(); $("dlg-btns").replaceChildren(); dismiss = null;
  lockPage(false);
  const from = opener; opener = null;
  if (!from || (document.activeElement && document.activeElement !== document.body)) return;
  const node = focusTarget(from.root, from.mark); if (node) node.focus({preventScroll: true});
});
$("dlg-x").append(icon("close"));
/** X and Escape: the action of the cancel button, else close. */
async function dismissDialog() {
  const run = dismiss;
  if (!run) { closeModal(); return; }
  for (const x of $("dlg-btns").children) x.disabled = true;
  steps++;
  await run();
}
$("dlg-x").onclick = dismissDialog;
dlg.addEventListener("cancel", e => { if (dismiss) { e.preventDefault(); dismissDialog(); } });
// Icon of a message kind; "info" (neutral notes such as "Nothing changed.") has none
const MESSAGE_ICONS = {success: "check", warning: "alert", error: "close"};
/** Message dialog. kind: "info" (default, no icon), "success", "warning" or "error" –
 *  the last three show a large round status icon left of the text. */
export function message(title, text, kind = "info", titleIcon) {
  modal(title, [messageBody(text, kind)], undefined, titleIcon);
}
/** Content of a message dialog (for dialogs that add more below it). Screen readers
 *  announce it: an error or warning at once (alert), a success when idle (status). */
export function messageBody(text, kind = "info") {
  const name = MESSAGE_ICONS[kind];
  if (!name) return el("p", text, "hint");
  const node = box("div", `msg msg-${kind}`, box("span", "msg-icon", icon(name)), el("p", text));
  node.setAttribute("role", kind === "success" ? "status" : "alert");
  return node;
}
// Short, non-blocking feedback (e.g. Reload Device Info – no popup)
let toastTimer = 0;
export function toast(text, warn) {
  const node = $("toast"); node.textContent = text; node.classList.toggle("warn", !!warn); node.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { node.hidden = true; }, warn ? 8000 : 4000);
}
/** Two-column value list: [label, value, optional value class]; rows without a
 *  value (null or "") are left out. cls: extra class of the list (e.g. the phone tile). */
export function valueList(pairs, cls) {
  const dl = el("dl", null, "kv" + (cls ? " " + cls : ""));
  for (const [k, v, vc] of pairs) if (v != null && v !== "") dl.append(el("dt", k), el("dd", v, vc || ""));
  return dl;
}
/** Titled block of a dialog (small uppercase heading). */
export const section = (title, ...nodes) => box("section", "dsec", el("h3", title), ...nodes);
/** Warning box of a dialog with one paragraph per text: warnings of one colour stand in one
 *  box, never in two boxes below each other. danger: the red box. Empty texts are left out. */
export const warnBox = (texts, danger = false) => box("div", "warnbox" + (danger ? " danger" : ""),
  ...texts.filter(Boolean).map((text, i) => el(i ? "p" : "span", text)));
/** SHA-256 row of a value list (small, monospace). */
export const shaRow = sha => ["SHA-256", sha, "mono sha"];

// ---------------------------------------------------------------- Building blocks
// The parts every tab and dialog builds from: form controls, confirmation dialogs, the
// action button that a tick enables, check lists and the small text helpers. New UI uses
// them instead of building its own.
/** Translated text in the singular (n = 1) or plural form; n is a placeholder of both. */
export const tn = (n, one, many, vars) => t(n === 1 ? one : many, {n, ...vars});
/** Size of a file: KB below 1 MB, MB below 1 GB, then GB. */
export const fmtSize = n => n >= 1073741824 ? (n / 1073741824).toFixed(1) + " GB" : n >= 1048576 ? mb(n) : `${Math.max(1, Math.round((n || 0) / 1024))} KB`;
/** "Model · Gen n" of a device (each part only if known). */
export const modelGen = d => [d.model, d.gen ? `Gen ${d.gen}` : null].filter(Boolean).join(" · ");
/** Lower-case text of a search field. */
export const searchText = input => input.value.trim().toLowerCase();
/** True if the search text q is empty or part of one of the values. */
export const matches = (q, values) => !q || values.some(v => String(v || "").toLowerCase().includes(q));
/** Link that opens in a new tab without access to this page (the Shelly web UI). */
export function externalLink(text, href, cls) {
  const a = el("a", text, cls); a.href = href; a.target = "_blank"; a.rel = "noopener noreferrer"; return a;
}
/** Drop-down list of the options [[value, text]]; the one with value is selected. */
export function selectList(options, value) {
  const select = el("select");
  for (const [v, text] of options) { const o = el("option", text); o.value = v; o.selected = v === value; select.append(o); }
  return select;
}
/** Table with a head row: the texts heads, then the rows (<tr> nodes); cls: class of the table. */
export const table = (cls, heads, rows) => box("table", cls, box("thead", null, box("tr", null, ...heads.map(h => el("th", h)))),
  box("tbody", null, ...rows));
/** Table of differences (backups, comparison after an update): rows of cells, the first one the setting, the last one
 *  in the class last (highlighted as a new value by default, "muted" for values that no longer apply). */
export const diffTable = (heads, rows, last = "bk-new") => table("bk-diff", heads,
  rows.map(row => box("tr", null, ...row.map((v, i) => el("td", v, i === 0 ? "bk-key" : i === row.length - 1 ? last : "")))));
/** Head line of a card: the title, then extras (tags, a hint, a spacer and buttons). */
export const cardHead = (title, ...extra) => box("div", "card-head", el("h2", title), ...extra);
/** Card with a head line of the title (null: none) and the children; cls: further classes. */
export const card = (cls, title, ...children) => box("div", cls ? "card " + cls : "card", title == null ? null : cardHead(title), ...children);
/** Line of a list without entries ("No … yet"); emptyCard: a card holding only that line. */
export const empty = text => el("div", text, "empty");
export const emptyCard = text => card(null, null, empty(text));
/** Reload the state once the request is done; its error is shown in a message with title. */
export const reloadAfter = (request, title) => request.then(() => load(true)).catch(e => message(title, e.message, "error"));
/** Show the reading dialog (text: what is read from the Shelly); returns a test whether it is still open (a dialog
 *  closed or replaced meanwhile must not reopen when the answer arrives). */
export function reading(title, text, titleIcon) {
  modal(title, [el("p", text, "hint")], [{text: t("Cancel")}], titleIcon);
  return dialogStep();
}
/** The reading dialog while request() runs. Resolves to the answer, or to undefined when the request failed (the
 *  error replaces the dialog) or the dialog was closed or replaced meanwhile. */
export async function readFirst(title, text, request, titleIcon) {
  reading(title, text, titleIcon);
  return stepAnswer(title, titleIcon, request);
}
// Result per device of a step over several devices: icon and tone
const RESULT_ICONS = {ok: ["check", "msg-success"], error: ["close", "msg-error"], skipped: ["alert", "msg-warning"]};
/** Result of a step over several devices (passwords, settings, certificates): the counts, then per device a green
 *  check, a red X or a yellow "!" (skipped) with its name and text(r) – a text, or a list of texts and nodes (null
 *  left out), e.g. a fingerprint below the text. */
export function bulkResults(results, text) {
  const count = k => results.filter(r => r.result === k).length;
  const sub = r => { const x = text(r); return Array.isArray(x) ? box("span", "sub", ...x) : el("span", x, "sub"); };
  return [el("p", t("{done} done · {failed} failed · {skipped} skipped", {done: count("ok"), failed: count("error"), skipped: count("skipped")}), "hint"),
    box("div", "bulk-res", ...results.map(r => box("div", "bulk-res-row " + RESULT_ICONS[r.result][1],
      box("span", "msg-icon sm", icon(RESULT_ICONS[r.result][0])), box("span", "bulk-dev", el("span", r.name, "name"), sub(r)))))];
}
/** Cell of a grid row; on phones a labelled line of the tile (data-label). */
export function cell(cls, label, ...nodes) { const c = box("div", cls, ...nodes); if (label) c.dataset.label = label; return c; }
/** Input element of a type with properties (value, checked, placeholder, maxLength …). */
export function input(type, props) { const i = el("input"); i.type = type; return Object.assign(i, props); }
/** Checkbox with its label (class "check" plus cls); content: a text or nodes after the
 *  box. Returns [input, label]. */
export function checkbox(content, checked = false, cls = "") {
  return choice(input("checkbox", {checked}), content, cls);
}
/** Radio button of the group name with its label; returns [input, label]. */
export function radio(name, content, checked = false, value) {
  return choice(input("radio", {name, checked, ...(value == null ? {} : {value})}), content, "");
}
/** Label "check" holding a checkbox or radio and its text (or nodes). */
const choice = (control, content, cls) => [control, box("label", "check" + (cls ? " " + cls : ""), control,
  ...(typeof content === "string" ? [" " + content] : [" ", ...[content].flat()]))];
/** Labelled field of a dialog: the label text above the control. */
export const field = (label, control) => box("label", "field", label, control);
/** Read-only password field with a copy icon (export and download passwords). A password
 *  the browser refuses to copy is selected for a manual copy. Returns [field, copy icon]. */
export function passwordCopy(password, label, cls) {
  const out = input("text", {readOnly: true, value: password, className: cls});
  out.setAttribute("aria-label", label);
  return [out, iconButton("copy", t("Copy password"), async () => { if (!await copyText(password)) { out.focus(); out.select(); } })];
}
/** Text field for the password of an exported file (not stored by the browser). */
export function filePassword(placeholder) {
  return input("text", {className: "mono", placeholder, autocomplete: "off", spellcheck: false, maxLength: 64});
}
/** Download through a link: the browser streams the file to disk, it is never held in memory. */
function startDownload(href, filename) {
  const a = el("a"); a.href = href; a.download = filename;
  document.body.append(a); a.click(); a.remove();
}
// Download followed by its dialog (awaitDownload): the status route is asked every second; a
// browser that has not asked for the file within the second time did not start the download;
// no answer of the status route for the third time ends the following (the app did not answer);
// a request broken off waits the fourth time for another request of the link (the Home Assistant
// app on Android hands the link to the download manager of the system, which asks for it again)
const DOWNLOAD_POLL_MS = 1000, DOWNLOAD_START_MS = 15000, DOWNLOAD_LOST_MS = 30000, DOWNLOAD_RETRY_MS = 10000;
/** Start a download through a link and follow it in the open dialog to its end: while the server
 *  prepares the file the dialog shows `waiting` with a spinner, while it sends the file "Your browser
 *  downloads the file …", and it asks the status route of the link (`${href}/status`). Resolves true
 *  once the server has sent the last byte (the caller shows its success text; whether the browser
 *  saves the file the page does not see). A request broken off while the link serves another one
 *  (interrupted) waits DOWNLOAD_RETRY_MS for that request before its message ("Transfer interrupted")
 *  counts as the end. A refusal or a transfer broken off for good (failed, e.g. "Transfer interrupted"),
 *  that end, a download the browser did not start within DOWNLOAD_START_MS or no answer of the
 *  status route for DOWNLOAD_LOST_MS (a failed request – network, 401/5xx of Ingress, no JSON – is asked
 *  again until then) replace it with the reason as an error; a transfer of any length is followed while
 *  the server answers. Closing the dialog or another step ends the polling. buttons: those of the
 *  dialog meanwhile. */
export async function awaitDownload(href, filename, {title, titleIcon, waiting, buttons}) {
  startDownload(href, filename);
  const text = el("span", waiting), note = box("div", "progress", el("span", null, "spinner"), text);
  note.setAttribute("role", "status");
  modal(title, [note], buttons, titleIcon);
  const open = dialogStep(), started = Date.now(), sending = t("Your browser downloads the file …");
  let answered = started, interrupted = 0;  // interrupted: since when the state "interrupted" is answered
  for (;;) {
    await new Promise(resolve => setTimeout(resolve, DOWNLOAD_POLL_MS));
    if (!open()) return false;
    let x = null;  // a failed request or an answer without a state is asked again (see DOWNLOAD_LOST_MS)
    try { const a = await api(`${href}/status`); if (a?.state) { x = a; answered = Date.now(); } } catch { /* asked again */ }
    if (!open()) return false;
    if (x?.state === "done") return true;
    if (x?.state === "sending" && text.textContent !== sending) text.textContent = sending;
    if (x?.state === "interrupted") interrupted ||= Date.now(); else if (x) interrupted = 0;
    const error = x?.state === "failed" ? serverText(x.message)
      : interrupted && Date.now() - interrupted >= DOWNLOAD_RETRY_MS ? serverText(x?.message || "Transfer interrupted")
      : x?.state === "waiting" && Date.now() - started >= DOWNLOAD_START_MS ? t("The browser did not start the download.")
      : !x && Date.now() - answered >= DOWNLOAD_LOST_MS ? t("The app did not answer – check the downloads of your browser.") : "";
    if (error) { modal(title, [messageBody(error, "error")], buttons, titleIcon); return false; }
  }
}
/** The action button of the open dialog (the last one); enabled only while ready() is
 *  true, checked again on every change of the inputs. */
export function gateButton(ready, ...inputs) {
  const go = $("dlg-btns").lastChild, sync = () => { go.disabled = !ready(); };
  for (const i of inputs) { i.addEventListener("change", sync); i.addEventListener("input", sync); }
  sync();
  return go;
}
/** The action button of the open dialog, enabled once the acknowledgment is ticked. */
export const ackGate = ack => gateButton(() => ack.checked, ack);
/** Run the action of a dialog; an error is shown keeping the dialog's title and icon. */
export async function guarded(title, titleIcon, action) {
  try { await action(); } catch (e) { message(title, e.message, "error", titleIcon); }
}
/** Error line of a form step: an error about the entries stays in the dialog with all
 *  entries kept (class "bad", announced). Put line at the end of the content; show(text)
 *  shows the error and enables the buttons again (the focus stays in the dialog). */
export function formError() {
  const line = el("p", null, "bad"); line.hidden = true; line.setAttribute("role", "alert");
  const show = text => {
    const buttons = [...$("dlg-btns").children];
    for (const b of buttons) b.disabled = false;
    if (!dlg.contains(document.activeElement) && buttons.length) buttons[buttons.length - 1].focus({preventScroll: true});
    line.textContent = text; line.hidden = false; line.scrollIntoView({block: "nearest"});
  };
  return {line, show};
}
/** Confirmation dialog: content, "Cancel" (back: its action, else it closes) and the
 *  button that runs action() – red unless kind says otherwise; an error keeps the title
 *  and the icon. ack: a checkbox that enables the button. */
export function confirmDialog({title, icon: titleIcon, content, button, kind = "danger", action, back, cancel = t("Cancel"), ack}) {
  modal(title, content, [{text: cancel, cancel: true, action: back}, {text: button, kind, action: () => guarded(title, titleIcon, action)}], titleIcon);
  if (ack) ackGate(ack);
}
// Lines of a check list: state class and icon (null: no icon)
const CHECK_ICONS = {ok: "check", warn: "alert", err: "close", wait: null};
/** One line of a check list: green check ("ok"), yellow exclamation mark ("warn"), red
 *  cross ("err"), a spinner ("run": the step that is running) or nothing yet ("wait"). */
export function checkLine(state, title, text) {
  const mark = state === "run" ? el("span", null, "spinner") : CHECK_ICONS[state] ? icon(CHECK_ICONS[state]) : null;
  return box("li", state, box("span", "pc-icon", mark), box("div", null, el("strong", title), text ? el("span", text) : null));
}
/** Choice "all devices" or a list of devices to tick (schedules, "Back up now"): radios
 *  of the group name, the list below them (shown for "selected" only) with the count
 *  "(n)" behind "Selected devices". selected: "all", a set of device IDs or null (another
 *  radio of the group is chosen, e.g. areas); tags(d): nodes after a name, read at every
 *  refresh(). Returns {nodes, all (its radio), some (the radio "Selected devices"), list,
 *  ticked() (the ticked devices), refresh()}. */
export function deviceChoice(name, devices, allText, selected, tags) {
  const ids = selected instanceof Set ? selected : new Set();
  const picks = devices.map(d => [d, input("checkbox", {checked: ids.has(d.id), value: d.id})]);
  const list = box("div", "sch-pick"), count = el("span", "", "sub");
  const [all, allRow] = radio(name, allText, selected === "all"), [some, someRow] = radio(name, [el("span", t("Selected devices"))], selected instanceof Set);
  someRow.append(" ", count);
  const ticked = () => picks.filter(([, c]) => c.checked).map(([d]) => d);
  const refresh = () => {
    list.hidden = !some.checked;
    list.replaceChildren(...picks.map(([d, c]) => box("label", "check", c, " ", el("span", d.name), ...tags(d))));
    count.textContent = some.checked ? `(${ticked().length})` : "";
  };
  refresh();
  return {nodes: [allRow, someRow, list], all, some, list, ticked, refresh};
}
