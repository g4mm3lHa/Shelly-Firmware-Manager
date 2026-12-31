# Firmware Manager for Shelly – documentation

User documentation of the app (shown in the Documentation tab of the app page in Home
Assistant). Version history: `CHANGELOG.md` (Changelog tab).

## Contents

- [Quick start](#quick-start)
- [Requirements](#requirements)
- [Configuration](#configuration)
  - [Download base URL](#download-base-url)
- [Using the app](#using-the-app)
  - [Devices](#devices)
  - [How a check works](#how-a-check-works)
  - [Offer delay](#offer-delay)
  - [Keep installed versions](#keep-installed-versions)
  - [Installing updates](#installing-updates)
  - [Scheduled installation](#scheduled-installation)
  - [Beta firmware](#beta-firmware)
  - [Downgrade (Gen2+)](#downgrade-gen2)
  - [Firmware](#firmware)
  - [Schedules](#schedules)
  - [Backups](#backups)
  - [Logs](#logs)
  - [Settings](#settings)
  - [Device settings on multiple devices](#device-settings-on-multiple-devices)
  - [Sensors in Home Assistant](#sensors-in-home-assistant)
- [Device passwords](#device-passwords)
- [Moving the firmware store](#moving-the-firmware-store)
  - [Moving the backups](#moving-the-backups)
- [Gen1 firmware](#gen1-firmware)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)
- [Known limitations](#known-limitations)
- [Certificate pinning](#certificate-pinning)
  - [Shelly servers](#shelly-servers)
  - [Shellys reached over HTTPS](#shellys-reached-over-https)
- [Privacy and network connections](#privacy-and-network-connections)
- [Security](#security)
- [Upgrading from older versions](#upgrading-from-older-versions)
- [Support](#support)
- [Credits](#credits)

## Quick start

1. Install the app from the app store. Home Assistant downloads the ready-made image
   from `ghcr.io`, which takes a few seconds. Start the app and enable "Show in sidebar".
2. Open the app. On a fresh installation it asks once whether to import a firmware
   store or backups from another Home Assistant instance (see
   [Moving the firmware store](#moving-the-firmware-store) and
   [Moving the backups](#moving-the-backups)): **Import firmware**, **Import backups** or
   **Skip** (choose it if this is your first instance). No check runs before you import or
   skip; a notice above the tabs and a Home Assistant notification remind you. After one
   import the dialog offers the other one; checks start when you **Close** it. Updates of
   the app never ask.
3. Go to the **Settings** tab and set the **download base URL**: the LAN IP address of
   Home Assistant with port 8098, e.g. `http://192.168.1.20:8098` (see
   [Download base URL](#download-base-url)). Installations are disabled until it is set.
   While the field is empty, the tab fills in the address of the page you are using if
   it is a private IP address – check it, then save.
4. If you use a firewall: allow the Shellys to reach Home Assistant on TCP port 8098.
5. Turn on the **Watchdog** switch on the app page (if it is off): Home Assistant then
   restarts the app if it stops unexpectedly or hangs (see [Troubleshooting](#troubleshooting)).
6. Click **Check now** in the **Devices** tab. Devices with an update are listed on
   top: tick them, click **Review & install** and approve the installation (see
   [Installing updates](#installing-updates)).

## Requirements

- Home Assistant OS or Home Assistant Supervised, version 2026.10 or newer. Apps need
  the Supervisor; Home Assistant Container and Core cannot run them.
- A 64-bit system: `aarch64` or `amd64`.
- The Home Assistant Shelly integration. The app works with the devices it knows. "Gen2+"
  in this documentation means Plus, Pro, Gen3 and Gen4 devices.
  Supported are Shellys that connect over Wi-Fi/LAN and are set up in this integration.
  Not supported: Shelly BLU (Bluetooth, updated in the Shelly app), Zigbee (Zigbee OTA via
  ZHA or Zigbee2MQTT), Matter (Home Assistant Matter server) and devices connected only
  through MQTT. Gen4 devices with Zigbee or Matter firmware keep Wi-Fi and are supported
  when they are also set up in the Shelly integration. The app lists the unsupported
  Shellys it finds in Home Assistant under **Other Shellys**, for information only.
- The Shellys must reach Home Assistant on TCP port 8098.
- Home Assistant must reach the Shelly servers below `shelly.cloud` (see
  [Privacy and network connections](#privacy-and-network-connections)). The Shellys
  themselves need no internet access.

Only original Shelly firmware is supported; see [Known limitations](#known-limitations).

## Configuration

All options are in the app's **Settings** tab; the app stores them itself. Saving restarts
the app, except when only **Base colour**, **Store keys of device backups**, **Devices
backed up at the same time (device backups)**, **Manage default configurations**, **Store
passwords of default configurations**, **Sensors in Home Assistant**, **Device list in the update sensor** or **Start installations with an event** changed. The **Configuration** tab of the app page in Home Assistant only points to the
**Settings** tab: Home Assistant shows no links there, and the one field you see has no
effect. Its **Network** section shows the host port of the download server; you can
change it there or with **Host port** in the **Settings** tab.

| Option | Default | Allowed | Meaning |
|---|---|---|---|
| Check every (days) | 7 | 1–30 | Interval of the automatic check |
| Check time | 02:45 | HH:MM | Time of day of the automatic check (Home Assistant time zone) |
| Offer updates only after (days) | 0 | 0–60 | Holds a new firmware version back until it is this many days old, counted from its build date; 0 offers it at once (see [Offer delay](#offer-delay)) |
| Host port | 8098 | 1–65535 | Port of the download server on the Home Assistant host. The app sets it in Home Assistant and restarts; it refuses a port another program already uses on the host, because the app could not start then (checked only when the download base URL leads to an address in the local network). A download base URL with the old port follows the change |
| Download base URL for the Shellys | – | rules below | LAN IP of Home Assistant + the host port, e.g. `http://192.168.1.20:8098`. Required for installations |
| Serve downloads only to known Shellys | on | on / off | Firmware is only served to the device it is meant for. Switch off if downloads are rejected from a 172.30.x.x address |
| Enable Gen1 updates | on | on / off | Gen1 support: all Gen1 devices of the Shelly integration are checked (see [Gen1 firmware](#gen1-firmware)) |
| Allow downgrades | off | on / off | Installing an older stored firmware on Gen2+ devices (see [Downgrade](#downgrade-gen2)). Stays off until you switch it on, also after an update of the app |
| Offer beta firmware | off | on / off | Gen2+: also offers the beta versions of the Shelly update server; each needs an extra confirmation (see [Beta firmware](#beta-firmware)) |
| Keep installed versions | on | on / off | Gen2+: also stores the firmware a device already runs while Shelly still offers it, so a downgrade stays possible after a bad update (see [Keep installed versions](#keep-installed-versions)) |
| Max. import size (MB) | 100 | 1–2048 | Largest file accepted by **Import firmware** and **Import backups** |
| Back up before every installation | on | on / off | Stores the settings of a device before every update and downgrade; if the backup fails, nothing is installed (see [Backups](#backups)) |
| Keep backups per device | 10 | 1–50 | The newest backups of each device are kept, older ones are removed automatically; a backup marked “Kept” stays |
| Store keys of device backups | off | on / off | Stores the key of every device backup (native) encrypted in this app: device backups can then run in schedules, and **Show key** shows a key again. Off: the key is shown in the result of the backup run and stored nowhere. Switching it off deletes the stored keys and pauses the schedules of device backups (see [Device backups](#device-backups-native)) |
| Devices backed up at the same time (device backups) | 1 | 1–5 | Device backups that run at the same time; each device restarts once. App backups are not limited by it |
| Manage default configurations | off | on / off | Offers **Default configuration** in the Devices tab for every Shelly that can keep one (see [Default configuration](#default-configuration)). Off: a default configuration that is set is only shown. Switching it on asks for a confirmation; switching it off also switches off the next option |
| Store passwords of default configurations | off | on / off | Only with **Manage default configurations** (greyed out otherwise): stores the password of every default configuration you set encrypted in this app; replacing and removing then need no input. Switching it on asks for a confirmation (whoever can read the data of the app can decrypt them); switching it off deletes the stored passwords after a confirmation |
| Sensors in Home Assistant | off | on / off | Shows the number of available updates, the time of the last check and whether the app is working as three entities in Home Assistant (see [Sensors in Home Assistant](#sensors-in-home-assistant)). Applies without a restart; off removes them |
| Device list in the update sensor | off | on / off | Only with **Sensors in Home Assistant** (greyed out otherwise): adds name, installed and available version of each device with an update to the update sensor. The names then also appear in Home Assistant and its history |
| Start installations with an event | off | on / off | Only with **Sensors in Home Assistant** (greyed out otherwise): the event `shelly_firmware_manager_install` installs the stable updates that are ready, without asking again (see [Sensors in Home Assistant](#sensors-in-home-assistant)). Switching it on asks you to accept the risk. Applies without a restart |
| Max. log size (entries) | 1000 | 100–3000 | Size limit of the activity log |
| Log retention (days) | 90 | 1–365 | Age limit of the activity log |
| Max. parallel installations | 5 | 1–20 | How many installations (and password changes) run at the same time; further approvals wait |
| Resolve host names | off | on / off | Looks up each device's host name at every check and shows the **Host name** column (see [Devices](#devices)). Off: no lookup, no column |
| Pinned certificates | two Shelly hosts | host + SHA-256 | Certificate fingerprints for Shelly servers (see [Certificate pinning](#certificate-pinning)) |
| Base colour | Default | Default, Blue, Teal, Green, Violet, Orange | Colour of the surfaces, buttons and links of this app, for all browsers. **Default**: neutral grey surfaces, buttons and links in the colour of the Home Assistant theme. A colour replaces the theme colour in this app; card **Display** |

### Download base URL

The Shellys download the firmware from this address, so it must lead to the download
server of the app (port 8098) and be reachable from every Shelly.

- Form: `http://<address>:<port>` or `https://<address>:<port>`. A path may follow, e.g.
  for a reverse proxy; the file name is appended to it.
- The port is the **Host port** of the app (default 8098, same card). Changing it there
  changes the address too; after a change in the **Network** section of the app page,
  change the address yourself. A yellow line under the address warns while its port is
  not the host port.
- Use the IP address of Home Assistant, not a host name: Shellys often cannot resolve
  names, the update then fails with a connection error. A host name is accepted, but
  the Settings tab warns while you type.
- The address may contain only printable ASCII characters and no spaces. A host name
  consists of letters, digits, hyphens and dots; write international names in punycode
  (`xn--…`). IPv6 zone IDs (`%eth0`) are refused.
- An IP address must be in a private network (`10.0.0.0/8`, `172.16.0.0/12`,
  `192.168.0.0/16` or IPv6 `fc00::/7`); any other IP address is refused, also in an unusual form such as
  `2130706433` or `0x7f.1`.
- A port must be a number from 1 to 65535; a colon without a port is refused.
- User name, password and the characters `?` and `#` are refused, also an empty query or
  fragment: the address is shown in the app and in the log, and nothing may follow the path.

If the field is empty, the Settings tab suggests `http://<address>:8098` from the
address of the Home Assistant page you are using – only if that address is an IP address
in a private network, never for a host name. The suggestion is not saved until you click
**Save settings**; check the port if you changed the host port of the app.

If a saved address breaks one of these rules (saved with an older version of the app,
or changed in the settings file), installations stay disabled and a notice above the
tabs names the reason until you correct the address. A user name or password in such
an address is shown as `***`, also in the log and in **Details for a bug ticket**.

**Test connection** below the field checks the saved address before the first
installation: a Shelly of Gen 2 or newer fetches a test address from the download
server (choose a device or let the app take the first reachable one). The result stays
below the field until the address or the host port changes. On failure the dialog names the error and
the common causes: a wrong IP address, a changed or switched-off host port, or a
firewall or separate network (VLAN, guest Wi-Fi) between the Shellys and Home Assistant.
Save a changed address first; Gen1 devices cannot run the test.
The app also runs this test itself when a Gen2+ Shelly failed to fetch the firmware: with that
Shelly, before it reports the failed installation. The message then ends with the result.
A firmware file that a Shelly downloaded completely from the download server during an
installation counts as a passed test as well (no extra traffic; a partial download or a mere size query never
counts); like the test result it is forgotten when the address or the host port changes.
While neither succeeded, the installation dialog shows a yellow **Download server** line
with **Test now** (for one Shelly it preselects that Shelly, if it can run the test; you
can choose another). After a complete download it shows a green line with the date instead:
*This Shelly loaded from the server on …* for the device you install, else *Another
Shelly loaded from the server on …* (*A Shelly …* for several devices); **Test now** stays.
A connection test that failed after the last complete download shows the yellow line again.

## Using the app

The app has six tabs: **Devices**, **Firmware**, **Schedules**, **Backups & Config**, **Logs**
and **Settings**. It follows the Home Assistant theme (colours, light/dark; **Base colour** in
the Settings tab changes its colour) and works on phones; there the tab bar swipes sideways where the tabs do not fit, and the active tab is scrolled into view. The user interface is in English,
German, Dutch, French, Italian, Spanish, Polish or Portuguese (see [Settings](#settings)).

On a fresh installation the card **Getting started** above the device list leads
through three steps: set the download address, run the first check, test the
connection. Each step is ticked as soon as it is done; **Hide** removes the card for
good once all three are done.

### Devices

**Check now** checks all devices; the header shows the last check and the schedule.
Search, the **Filter** icon, sorting and a column chooser help with larger
installations; sort order and columns are kept per browser. In a narrow window (tablet,
open Home Assistant sidebar) the table scrolls sideways inside its card. The download icon left of
the column chooser (desktop) saves the list as shown – search and filters applied – as
a CSV file (semicolon, UTF-8): name, Shelly name, area, model, generation, IP, firmware,
available version, status and last check.

**Areas:** as soon as a device is in an area of Home Assistant, the **Area** column
(after **Device**; on a phone the first row of the details) and the area icon next to
**Filter** appear. The area filter takes several areas at once, also **Without area**;
search finds the area too. The app reads the areas at every check. A single check is
meant to use the areas read up to 60 seconds before (see [How a check works](#how-a-check-works)).

**Security:** a strip above the list counts the devices without password protection
and with the cloud, the access point or the websocket debug log switched on. A device
whose state is not known counts only under **Unknown**: never read, settings not
readable at the last check, not reachable, a certificate to review, asleep or ignored.

Only counts above 0 are shown; without any, the strip shows **No findings**. On a phone
a count shows its icon and number only, the name is in its tooltip. A click on a count
filters the list, a second click clears it.

The list is split into sections, each shown only when it has devices. A device appears
in the first section that fits, **Removed** and **Ignored** first:

| Section | What it holds |
|---|---|
| **Updates Available** | Devices with an offered, provided or running update. A device whose installation was not confirmed stays here as "Unconfirmed", or as "Error" with **Install** for another attempt, until you check it again |
| **Recently Updated** | Devices with a confirmed installation (beta versions too), shown with "Updated" and the comparison after the update until the next check of the device decides; the section has no tick boxes |
| **Beta Updates** | Devices with a beta version on offer (only while **Offer beta firmware** is on, see [Beta firmware](#beta-firmware)) |
| **Attention** | Devices whose last check ended in an error, whose installation was not confirmed, that could not be reached, whose certificate needs your review (see [Certificate pinning](#certificate-pinning)), or that have no usable address (see below) |
| **Not Checked** | Devices that were never checked, and Gen1 devices that are skipped while **Enable Gen1 updates** is off |
| **Up-To-Date** | Devices without a newer stable firmware (also while a new version is on hold, see [Offer delay](#offer-delay)) |
| **Asleep** | Battery devices that did not answer the last check |
| **Ignored** | Devices skipped by automatic checks; they cannot be updated until you resume them |
| **Removed** | Devices that were once listed but are no longer in the Shelly integration (see below) |
| **Other Shellys** | Shellys that Home Assistant knows but the app cannot update (see below) – display only |

The **Filter** icon next to **Sort** opens a popover with one filter per section plus
**All**, **Unprotected** (devices without password protection – set it per device from
that list), **Scheduled** (approved installations waiting for their time), **Cloud on**,
**Access point on**, **Debug log on**, **Unknown** (security state not known) and **On hold** (only while **Offer updates only after (days)**
is above 0), each with its count. A dot on the icon shows that a filter other than
**All** is active. The Firmware and Logs tabs have the same icon with their own filters.

| Status | Meaning |
|---|---|
| Up-To-Date | No newer stable firmware is offered (Gen2+: by the Shelly server; Gen1: neither stored nor by the Shelly server) |
| Available | An update exists, the firmware is provided at the next check |
| Ready | Firmware provided (from the firmware store or downloaded), waiting for your approval – "Install" next to the status opens the installation dialog |
| Scheduled | Installation approved for a later time; the time is shown under the version (see [Scheduled installation](#scheduled-installation)) |
| Updated | The installation was confirmed; shown until the next check of the device. If the backup before the update shows changed settings or a script that no longer runs, a line below the firmware says so (see [Comparison after an update](#backups)) |
| Queued / step of the installation | Installation waiting for a free slot / running: the label names the step – **Backup …**, **Restarting …**, **Waiting for device …**, **Installing** (with the percentage for Gen2+), **Installing again …** (second step of a two-step update), **Verifying …** – blue while it runs, yellow while a step takes longer than usual. The tooltip (phones: the device details) names the step, how long it has been running, when the app gives up and the Wi-Fi signal |
| Unconfirmed | The installation ran, but the target version was not confirmed (see the details); stays in **Updates Available** until the next check of the device |
| Error | Check, download or installation failed; after a failed installation – or with a stored version while the Shelly server could not be asked – the device stays in **Updates Available** and can be installed (again) |
| Trust certificate / Certificate changed | Shelly reached over HTTPS whose certificate is not trusted yet (yellow) or differs from the one you trusted (red). A click opens the review. Nothing is checked, installed or backed up until you decide (see [Certificate pinning](#certificate-pinning)) |
| HTTPS switched off | Shelly reached over HTTPS (certificate trusted or not yet) refuses HTTPS, while the same Shelly answers over plain HTTP (red). A click opens **Back to HTTP?**. Nothing is checked, installed or backed up until you decide (see [Shellys reached over HTTPS](#shellys-reached-over-https)) |
| Asleep | Battery device that did not answer the last check – it sleeps; the IP is dimmed. Wake it up and check it again |
| Not checked | The device was never checked, or it is a Gen1 device skipped while Gen1 updates are off |
| Removed | Device is no longer in the Home Assistant Shelly integration; see **Removed** above |

While a check runs, the status shows what it does: **Waiting**, **Checking …**,
**Downloading …** and **Shelly server …** while the app waits for the answer of the Shelly
update server. The last one turns yellow after 5 seconds: the server answers slowly or
not at all, and the check goes on until it answers or fails. **Restarting …** shows after
**Restart** until the device answers again (at most two minutes); a device that does not
answer in time shows the error.

**Removed devices** keep their data and stored password; both are matched by MAC
address, also when Home Assistant gives the device a new ID. If Home Assistant lists one
Shelly twice (same MAC address), the app shows it once and keeps the entry it already
listed; should that one be outdated in Home Assistant, delete it there and the stored data
moves to the other entry. Set the device up in Home
Assistant again and the mark disappears with the next check. A full check does not check
removed devices for updates: it only tests whether they still answer at their last
address and logs a warning if they do, an error if not. While one is still reachable,
its actions and a single check work as usual. **Remove from list** in the row menu
deletes the device and its stored password from the app after a confirmation; it also
leaves every schedule (a schedule without devices is switched off).

For a device that never answered the app nothing was read. Once it is no longer in Home Assistant
(also when it is disabled there), the next check removes it from the list and logs it. A password
stored for it is deleted, and it leaves every schedule (one without devices is switched off).
All other removed devices stay until **Remove from list**.

**Not reachable:** the device details of a device that did not answer its last check
explain the common causes (battery device asleep, another network than Home Assistant,
an outdated address in Home Assistant, a router that blocks pings or isolates Wi-Fi
clients, see [FAQ](#faq)). **Try again** asks Home Assistant for the
address and tests the port of the device (443 for a Shelly reached over HTTPS) and its
answer, with the times. It changes nothing on the device and reads Home Assistant
anew. If Home Assistant reports a new address and the same device answers there, the
app takes it over and starts a check of the device at once (not while other work runs
on it).

**Details for a bug ticket** (bottom left in the device details) shows a text for a bug
report or a forum question: app and Home Assistant version, model, firmware, status,
the options that matter and the last log lines of the device. Names are replaced by
"[Name 1]", a host name in the download base URL by "[Host name]", IPv4 addresses
shortened to their first two numbers, IPv6 addresses by "[IPv6]", MAC addresses and
device IDs to their last four characters; passwords are never part of it. **Copy text** only
fills the clipboard – nothing is sent.

**No usable address:** if the address of a device cannot be used – the host name does
not resolve, the IP address is outside the private networks or belongs to Home Assistant
itself, or the device has no address – the tile shows **No usable address** in the IP column (on a phone only this
text); on the desktop a line below the name and the tooltip give the reason. Fix the
address in the Shelly integration (see [Troubleshooting](#troubleshooting)).

**Other Shellys** lists Shelly devices that Home Assistant knows but this app cannot
update (BLU, Zigbee, Matter, MQTT): name, kind, model, firmware and **Where to
update**. The section has no actions and is shown only with the filter **All** or
**Other Shellys**. The app recognises these devices by the manufacturer text in Home
Assistant, so a device may be missing. A listed Shelly that Home Assistant also knows
over Bluetooth is not repeated here.

**Shellys not listed:** when Home Assistant knows Shellys of the Shelly integration that
the app does not list, a line above the list says "N of M Shellys listed · Why are K
missing?". It opens a list with the reason and what to do: the device or its entry is
**Disabled in Home Assistant**, Home Assistant **Found** it **but** it is **not set
up**, or the discovery was **Ignored in Home Assistant**. Each full check updates the
list. A Shelly that Home Assistant does not know cannot be listed.

**Host name:** the column exists only while **Resolve host names** is on (Settings tab,
Advanced). It shows the host name set in the Shelly integration, else the name the
device announces in your network (e.g. `shellyplus1pm-a0dd6c29c3e0.local`), and "–"
while the name does not resolve.

A name you give the Shelly does not change the announced name. It stays the device ID
followed by `.local` and shows only while it resolves. The column is for display only:
the app always reaches the device at its address in Home Assistant. The Columns chooser
can hide it; on a phone it is a row in the details.

**NTP server:** a click on the entry in the column (desktop) opens the dialog to change it.

**Action icons** show and change power-on action, eco mode, password protection,
access point, Bluetooth, cloud, actions and schedules, the websocket debug log and HTTPS,
and restart the device. The popup of an icon starts with the current state; "?" means the
value is unknown (also the power-on action while the outputs of a device have never been
read). The tooltip of an icon names when all values were last read together; a sleeping battery
device shows its last known value. Every change is read back from the device; a value the device
accepted but did not apply is reported as a warning and logged as failed. If the Shelly
reports that a change needs a restart, the success message offers **Restart now**. The
power-on action (lightning) is green while every output restores its last state or
follows its input (**Restore last state**, **Match input**; Gen1 **Restore last mode**,
**Switch**), yellow with any other value. The lock is
green if the device is protected and its password is stored in the app, yellow if the
password is not stored here. The **HTTPS** icon (certificate) is green while the app
reaches the Shelly over HTTPS with a trusted certificate, yellow while the certificate
is not trusted yet or changed or HTTPS is off on the Shelly, yellow **Not used** while HTTPS is on
at a Shelly that the app reaches over HTTP, white while no certificate
is set up, and dimmed where HTTPS is not available (Gen1, battery devices, firmware below
2.0). Its popup, like the row menu entry **HTTPS**, shows the section **HTTPS
certificate** of the device details with **Set up**, **Replace** and **Remove**.

Settings tab → **Display** → **Action icons** → **Choose icons** chooses which icons the
**Action** column shows and in which order – also entries of the device menu such as **Check for
updates** or **Backups**. On phones the details of a tile show the same icons in the same order as
labelled buttons. The choice is kept per browser.

- **Access point** (Gen2+): one form for the access point of the Shelly – on or off,
  the network name (empty = the default name, the device ID; up to 29 characters) and
  the protection: a password, or open after you accept the risk (anyone in Wi-Fi range
  could then change the device without a device password). A running protected access
  point keeps its password unless you set a new one, because the Shelly never reveals it.
  The password needs 8 to 63 characters, because the Shelly refuses any other length:
  letters without umlauts or accents, digits and common symbols (printable ASCII, as
  WPA2 demands), because some phones and computers cannot connect otherwise.
  The password goes to the Shelly only; the app does not store or log it. The Shelly
  decides whether it accepts a password or an open access point; its refusal is shown in
  the form. According to the Shelly API documentation, firmware 1.7.5 and newer keeps an
  access point password once one was set. If the Shelly refuses an open access point
  that had a password, the form names this reason. **Range extender** is offered if the
  device has it. Only the access point is changed; the Wi-Fi connection to your network
  stays as it is. Gen1 devices cannot change it here: turning on their access point
  turns off their Wi-Fi client mode.
- **Cloud** (cloud icon): yellow while the Shelly cloud is on, with the connection in
  the tooltip. With the cloud off, the Shelly app and other Shelly cloud services no
  longer reach the device from outside your network; Home Assistant and this app keep
  working locally. Only the cloud switch is changed.
- **Bluetooth:** a switch on Gen2+ firmware below 2.0.0 (this includes the Gen2 models
  that stay on 1.7.x). Firmware 2.0.0 and later has no Bluetooth switch: the Shelly turns
  Bluetooth on by itself when it is needed (Shelly BLU devices, BTHome, scripts) and for a
  few minutes after a restart for setup in the Shelly app. The icon then shows "on"
  (tooltip **on (automatic)**) when the Shelly reported Bluetooth in use when its settings
  were last read (check, **Reload device info**) or Home Assistant uses it as Bluetooth
  proxy, else "off"; its popup only explains this. The app recognises this from the
  settings the Shelly reports, not from the version. Gen1 devices have no Bluetooth.
- **Bluetooth proxy:** if Home Assistant uses the Shelly as Bluetooth proxy (its script
  `aioshelly_ble_integration` runs on the device), the Bluetooth popup says so. Home
  Assistant turns Bluetooth on again after you turn it off here. To switch it off for
  good, first set **Bluetooth scanner mode** to **Disabled** in the options of the
  device in the Shelly integration.
- **Websocket debug log** (Gen2+, bug icon): turns on the debug log that the Shelly
  streams over a websocket; the Diagnostics page of the Shelly web UI (linked in the
  popup) shows it live. Turn it off afterwards – the log may contain network and
  configuration details and streaming uses device resources. Below firmware 1.0.0 the
  stream is not protected by the device password. Gen1 devices have no such log.

**Row menu** ⋮ per device: Check for updates, Install update (for a scheduled
installation: **Install now** and **Cancel scheduled installation**), Offer update now (only
while an update is on hold), Downgrade, Device details (status, device health, firmware with build date
and previous version, model, generation, firmware ID, NTP server and history), Comparison after
update (until the next check of the device), Reload device info, Open web UI, the device settings, Ignore / Resume device and Restart. On touch
devices a tap on a disabled button shows the reason.

**Device health** at the top of Device details reads the Wi-Fi signal, the uptime with the time of the
last restart, the internal temperature of the device and the battery level, each only where the device
reports it. The values are read live when the dialog opens (and with **Read again**); they are not
stored or logged. The temperature turns red only when the device itself reports overtemperature.
Nothing is read from a sleeping battery device, a device that was not reachable at the last check,
or while an action runs on the device.

**Battery devices** (e.g. H&T, door/window sensors) sleep between wake-ups and answer
only while they are awake. The app recognises them from Home Assistant (the battery
sensor that the Shelly integration creates for the device) or from the device itself
when a check or **Reload device info** reaches them awake (Gen2+: wake-up period, Gen1:
sleep mode) and shows a battery icon after the name. What the device reports wins; the
tooltip says which source applied (**Detected from Home Assistant** or **Detected from
the device**). To check one, wake it up (e.g. press its button) and check it right away.

### How a check works

A check (all devices, a single device or the schedule) works in this order:

1. Every device is asked in your network for its firmware ID and installed version. A
   Shelly that reports another MAC address or generation than the known device is
   another device: the check ends with an error, nothing else is sent to it.
2. **Gen2+ devices: the Shelly update server decides.** It is asked with the firmware ID
   and the installed version – the way a Shelly asks itself; only these two values are
   sent. The server answers with the next allowed step for this version. Devices with
   the same firmware ID and version share one request.
   - If the firmware store already holds the file Shelly's download address names
     (same SHA-256), it is used; otherwise the file is downloaded once and stored. A
     download must match that SHA-256. An uploaded file of exactly the offered version
     is used instead, as your own choice (see Upload firmware below).
   - **Intermediate versions:** some old firmware versions must be updated to an
     intermediate version first (e.g. Plus1 1.0.7 → 1.3.3 → 1.7.x). Such an offer is
     marked as intermediate version. After its installation is confirmed, the device is
     checked again at once and the next step is provided – it is installed only after
     you approve it.
   - **Server not reachable:** the device shows the error ("Shelly update server: …",
     also for a full disk while the file is stored; never "not reachable", which means
     the device). If a newer version is stored (also an imported file), the error details
     say so: you can install it manually (checkbox and **Install** stay available), but
     at your own risk – without the server's answer it
     cannot be verified whether an intermediate version is needed first. The dialog asks
     you to accept this risk. The offer holds until the next check: a check that cannot
     reach the device withdraws it. While it is offered, **Downgrade** is blocked.
3. **Gen1 devices: the firmware store comes first.** If the store holds a newer stable
   version that a check downloaded from Shelly, the **next higher** one is provided
   (step by step through the stored versions); the Shelly list is only asked for
   devices without one – one request for all Gen1 types. Imported files are not
   provided this way: only while the Shelly list cannot be asked, for a manual
   installation at your own risk like on Gen2+.

Each check reads the device registry, the areas and the battery sensors from Home
Assistant. A full check also reads the Shelly config entries and discoveries. This is
meant to go over one connection per check.

A single check (**Check for updates**, **Offer update now**, after an intermediate
version) is meant to reuse Home Assistant answers up to 60 seconds old. A rename or
area move in that minute then shows with the next check. **Check now**, the schedule
and **Try again** are meant to always ask Home Assistant anew; so is a single check of
a device that did not answer its last check.

Every check that asks the Shelly update server also makes one reference request with
fixed values (Plus1 1.0.7, which must be offered 1.3.3 – no data of your devices). If
the server answers differently, the check reports a warning: the server no longer
evaluates the installed version, so required intermediate versions cannot be detected.

The status details, the installation dialog and the log name the source of an update:
Shelly update server, firmware store, an uploaded or an imported file.

The changelog of a provided version is requested once from the Shelly documentation
and kept with the stored firmware; it is not requested again afterwards.

### Offer delay

With **Offer updates only after (days)** above 0, a new version is offered only once it
is that many days old. The age counts from its build date: Gen2+ from the build ID that
the Shelly update server names, Gen1 from the version text.

Until then the device stays **Up-To-Date**, nothing is downloaded and no notification
counts it. Below the version a clock line shows the held version and the date it is
offered from; the filter **On hold** lists these devices.

The build date can lie a few days before Shelly starts to offer a version, so the
hold may end earlier than the days you set. Row menu ⋮ → **Offer update now** lifts the hold for this version on this device and
checks it at once; the update is installed only after your approval. Intermediate
versions are held back the same way. Uploaded files and versions without a build date
are offered at once.

### Keep installed versions

Shelly only offers the current version for download. With **Keep installed versions**
on (default), a check also stores the version a Gen2+ device runs while it is up to
date – only then does Shelly still offer that file. After the next update this file is
the device's previous version (see [Downgrade](#downgrade-gen2)).

A device with an open update has no source for its installed version any more; the
installation dialog then says that it cannot be downgraded to it after the update. The line below the option in
the Settings tab shows how many installed versions are stored, how many the next check
downloads, and the free disk space.

### Installing updates

1. Tick the devices under "Updates Available" and click **Review & install** (or use
   "Install update" in the row menu, or **Install** behind a device in the Firmware tab).
2. The dialog shows installed and target version, build date, size, SHA-256, source and
   the changelog, folded – the chevron opens it (security entries and entries for this
   model are highlighted). The
   section **Before installing** checks two points: **Previous version** (Gen2+: is the
   installed version stored, so a downgrade stays possible?) and **Wi-Fi signal** (read
   from the device when the dialog opens; −80 dBm and below is weak, the download may
   fail). Devices on the cable have no signal line; "unknown" means the device did not
   report a value. For several devices only the
   findings are listed, one line per check; a check that concerns more than one device
   shows their number and opens to list them.
3. **Approve installation.** The Shelly downloads the firmware from the app and restarts.

A Gen2+ Shelly that reports "restart required" (for example after a settings change) is
restarted by the app before the update command; the log notes it ("Restarted by the app
before the installation (the Shelly reported that a restart is required)"). If it does not answer
again within 2 minutes, nothing is installed. A Gen2+ Shelly that refuses the update or
downgrade command because it has not yet committed its running firmware (device answer
"Not committed", code -109, for example right after a downgrade) is restarted by the app
once; it checks that the same device still runs the checked firmware and sends the command
once more. The log notes it ("Restarted by the app before the installation (the Shelly had
not committed its firmware)"), on success and on failure. If the Shelly does not answer again
within 2 minutes, nothing is installed. After a confirmed installation the device
moves to **Recently Updated** until its next check.

Right before the update command the app checks again that the same device runs the
checked firmware. A Shelly on weak Wi-Fi may not answer for a moment: the app then tries
again, up to 5 times within 60 seconds, and sends the update command only once (again
only if it surely never reached the device). If the Shelly answers again, its running
time tells a lost connection (the installation goes on; the log entry of the result
names how often the connection was lost) from a restart of its own (the installation
stops, nothing was installed). A refusal of the device (password, another device,
another firmware) is never tried again. Another device at the address is recognised by its
identity before any password is sent, also while the app waits for the Shelly after the
update command.

Gen2+ devices report their progress over the device connection (the status label shows
the percentage). An error reported by the Shelly ends the installation at once. Without
a download request after 2 minutes, or without new progress for 60 seconds (120 seconds
when the Wi-Fi signal was weak at the start), the installation fails. After 100 % the
Shelly must restart within 30 seconds (the label shows "Restarting …") and report exactly
the target version within 90 seconds after the restart ("Verifying …"). Another version or
no answer is an error; so is the old version, unless a two-step update is expected.

Firmware 2.2.0 and later can install in two steps: it reorganises the memory of a Shelly
on an older version. The Shelly then restarts on its old version and is meant to install
the update a second time by itself. The app expects this when the update crosses 2.2.0,
or when the Shelly update server or the device names several steps.

The app then sends no second command. It keeps the file ready for the Shelly, shows
**Installing again …** and waits up to 3 minutes for the second step to start. Once the
Shelly downloads the file again, the second step has 5 minutes to finish. Do not switch
the Shelly off meanwhile.

If the second step does not start or finish in time, the installation fails: start it
again. A missed answer only counts as a restart when the running time of the Shelly shows
one. Without the device connection the same times apply, but the result is "Unconfirmed":
check the device, then install.

The app recognises the new download by the address of the Shelly. Behind network address
translation (NAT, e.g. Docker or a router between the networks) every download comes from
another address. Such a download is meant to count for the Shelly if no other device was
installing the same file when it arrived; else the app cannot tell them apart. The second
step then shows itself only by the restart of the Shelly within 3 minutes.

After the update command the app reads the running time only as a hint. If the Shelly
refuses or blocks the sign-in for it or for a version query, the installation goes on
without it. The app then sends no further signed request to the Shelly during this
installation. After an intermediate version the next step then shows at the next check.

Devices without this connection (Gen1, or when it is not available) are checked every
10 seconds until they report exactly the target version (at most 5 minutes). If that
does not happen, the status becomes "Unconfirmed" with a diagnosis – see
[Troubleshooting](#troubleshooting). A failed installation can be retried from
**Updates Available**. The dialog of a retry shows the reason of the last attempt and offers
**Restart the device first** (ticked): the app checks that the same device still runs
the checked firmware, restarts the Shelly, waits until it has gone down and answers again
(at most two minutes) and then starts the installation (**Restart & install**). Scheduled checks create a
Home Assistant notification when they find new updates.

While a device is installed or checked, other devices can be checked and installed.
The device itself cannot be checked during its installation, nor installed during its
check. **Check all** runs alone: it cannot start while single checks, installations or
**Reload device info** run, and it blocks all of them while it runs. A scheduled check that
is due while other work runs is cancelled and logged; the next date counts.

No check runs after an installation – except after an intermediate version, which is
followed by a check of that device at once (see [How a check works](#how-a-check-works)).
The next stored version – or the offer of the Shelly server – is provided when you check
the device again (row menu ⋮ → Check for updates) or at the next full check.

### Scheduled installation

In the installation dialog, the section **Start** offers **Now** or **Install at** with a
date and time – once, at most 7 days ahead, in the time zone of Home Assistant. **Approve
& schedule** stores your approval for exactly this file (SHA-256). The device shows
"Scheduled" with the time, and the tab **Schedules** lists it. A device removed from
Home Assistant cannot be scheduled: **Install at** is greyed out with the reason.

At that time the app installs without asking again, but only if the device still runs the
version shown in the dialog and the file is still provided. If a full check, a schedule
or work on the device itself (installation, check, reload, restore, restart) is running
then, the installation waits up to 30 minutes and stays "Scheduled". Otherwise nothing is installed and the scheduled installation lapses:

- a check found another version or file, or beta firmware was switched off;
- the device was ignored or removed from Home Assistant;
- the certificate of the Shelly needs your review (changed, not trusted yet, or HTTPS
  switched off) – **Install now** is refused then as well;
- another Shelly still answers at the device's address. A check that finds it keeps the
  scheduled installation; it runs if a later check or **Reload device info** reaches the
  device itself again in time;
- a check could not reach the Shelly update server, so the same file is now offered
  without its confirmation (unless you scheduled it with the risk tick for such a file);
- the running work took longer than 30 minutes;
- installations are disabled (download base URL);
- the app was not running at that time. It never installs later, also not right after a
  restart, so an installation does not start at an unexpected time.

The log names the reason. Home Assistant shows one notification for every scheduled
installation: installed, failed, lapsed or missed. Cancel it in the row menu or the tab
**Schedules**; **Install now** in the row menu opens the dialog again and replaces the
scheduled time. While an installation is scheduled, **Downgrade** is blocked for the
device; cancel the scheduled installation first.

### Beta firmware

With **Offer beta firmware** on, a check also takes the beta version the Shelly update
server names for a Gen2+ device. A device with a beta on offer is listed under **Beta
Updates**; the version has a violet "Beta" tag. The installation dialog warns that a beta
is a pre-release and needs the tick "I understand that beta firmware is a pre-release and
may contain bugs." – also for a scheduled installation. The offer delay does not apply to
betas. Shelly offers betas only now and then and not for every model; the app log names
for every checked device whether a beta was offered.

Returning to a stable version is a downgrade, so it needs that version in the firmware
store (see [Keep installed versions](#keep-installed-versions)). When you switch the
option off, offered betas are withdrawn at the next start of the app (saving the
settings restarts it); a device that already runs a beta is not changed. Gen1 devices get
no beta versions.

### Downgrade (Gen2+)

**Downgrade at your own risk.** Shelly does not officially support downgrades. A
downgrade can brick the Shelly; in the worst case the device is permanently broken and
cannot be repaired. Jumping back to a very old version will almost certainly brick it.

Downgrades are off until **Allow downgrades** is switched on in the Settings tab; ticking
it shows this warning, and you confirm it with **I understand the risk**. While the option
is off, the row menu has no **Downgrade** entry, the Firmware tab shows no downgrade icon
and the app refuses downgrades.

Row menu ⋮ → **Downgrade** lists all stored versions that are older than the installed
one (the entry is greyed out while no older version is stored). Choose a version, check
the installation dialog, then tick **I understand the risk** and choose **Downgrade**.
In the Firmware tab, the downgrade icon of an older version lists the devices of this
type with a newer version installed; choose one and confirm a second time. The
downgrade runs like a normal installation and is logged as such; meanwhile the device
stays in its group and shows the target version with the tag "Downgrade". It is
available for up-to-date and ignored devices too, but never for Gen1, and not while an
installation is scheduled for the device. It is also blocked while a stored version is
offered without the answer of the Shelly server: check the device again first.

Shelly only offers the current version for download, so older versions are available
only if the app downloaded them earlier or you uploaded them (see [Firmware](#firmware)).
A device may refuse a downgrade, and settings of newer firmware may be lost.

### Firmware

- All downloaded and uploaded firmware files, grouped by device type, with size, date,
  SHA-256 and the devices they are provided for. The top shows the number of files, their
  total size and the free disk space. Filters: Provided (to at least one device),
  Installed (a device runs this version now – its previous version after the next update),
  Uploaded, Imported (not confirmed by the Shelly update server yet), Intermediate, Gen1
  and Unused (no listed device has this firmware ID; no file
  counts as unused while the ID of a device is unknown, e.g. a sleeping battery device).
  Search and sort work as in the Devices tab; versions inside a card stay newest first.
- **Files on disk:** at start the app scans the firmware folder. A file that is on the
  disk but not listed (for example after a damaged state file) is added again if its
  SHA-256 equals its file name and a device or the manifest in the file names its
  firmware ID and version; the name alone is not enough. A Gen2+ file taken over this
  way is provided only when the Shelly update server offers exactly this SHA-256 – never
  as stored fallback or for a downgrade. The log then shows a warning that files were
  read from the disk, because they could have been changed. Files that cannot be
  matched are listed in the card **Unknown Files** (filter **All** only) with name and
  size; delete them there with the bin icon (one confirmation). Nothing is deleted
  automatically.
- **Install** behind a device name opens the usual installation dialog for this device
  and this firmware (same conditions as "Install update" in the Devices tab).
- The **changelog icon** of a version shows the changelog stored with this firmware.
  It is greyed out while none is stored: the changelog is stored when a check provides
  the file to a device (see [How a check works](#how-a-check-works)).
- Firmware is **never deleted automatically**. Delete files you no longer need with the
  bin icon (two confirmations). A file that is provided to devices can be deleted too:
  the dialog names them, they lose the provided update and show "Available" until they
  are checked again. For a version marked "Installed" the dialog warns that these
  devices cannot return to it after their next update without it. A file that is being installed cannot be deleted, nor any file
  during **Check all** and the files of the checked device's type during a single check. To skip a stored version (Gen1: the store comes first),
  delete it.
- **Upload firmware** adds a version you have from another source:
  1. Choose the file (`.zip`, `.bin` or `.gbl`, max. 64 MB).
  2. Device type and version are filled in from the file where possible – check them.
  3. Optionally enter the expected SHA-256; the upload is refused if it does not match.

  Uploaded files are marked "Uploaded". A file that a check provided as an
  intermediate version is marked "Intermediate". An uploaded version is used when the Shelly update server offers
  exactly this version, or for a manual installation while the server cannot be
  reached (see [How a check works](#how-a-check-works)); an older one allows a
  downgrade. The app cannot verify where an uploaded file comes
  from, and the version is the one you confirmed – only use files you trust.

### Schedules

A schedule does one action on several Shellys at a fixed time: **Restart**, **Cloud on**,
**Cloud off**, **Bluetooth on**, **Bluetooth off** or **Backup** (see [Backups](#backups)). **Add schedule** asks for a name, the
action, the time (time zone of Home Assistant) and the repeat: **Daily**, **On weekdays**
or **Every** n days. Devices are **All Shellys** (new ones are included automatically),
**Areas** of Home Assistant (the devices in these areas at the time of each run, new ones
included; also **Without area**; offered once a device is in an area) or a list you tick. A restart runs device by device with a pause (default 3 seconds, 0 = all
at once), so the network and Home Assistant are not hit at once.

A run leaves out ignored and removed devices, battery devices (they sleep) and devices
without the switch (Gen1 and firmware 2.0 and later have no Bluetooth switch); the dialog
and the log name them. While
a check, an installation or another schedule runs, a due run waits up to 30 minutes. A run
that waited longer, or whose time passed while the app was not running, is skipped and
logged as "missed"; it is not made up for after a restart. A run cut off by a stop of the
app is logged as interrupted. **Run now** (play icon) starts a schedule at once after a
confirmation. A device removed with **Remove from list** leaves every schedule; a schedule
left without devices is switched off and shows "No device" until you choose devices again.

The card lists each schedule with its next run and the last result ("2 of 3 restarted · 1
left out" counts all chosen devices); the checkbox switches
a schedule off and on. The card **Scheduled Installations** lists the approved installations
waiting for their time (see [Scheduled installation](#scheduled-installation)). Every run is
written to the log; Home Assistant shows a notification only when a device was not
reachable or refused the change. While a schedule runs, **Check now** and installations
are refused; an automatic check that is due then waits up to 30 minutes for the end of
the run, otherwise it is skipped and logged.

If Home Assistant uses a Shelly as Bluetooth proxy, it turns Bluetooth on again after
**Bluetooth off**; the dialog warns about it.

A schedule with the action **Backup** has a **Backup type**: **App backup** (default) or
**Device backup (native)**. A device backup restarts every device once per run and is
made at every run (no "unchanged"); devices that cannot make one (Gen1, older firmware,
battery devices) get an app backup without restart, counted apart ("3 stored (2 device
backups, 1 app backups)") and a warning. Device backups in a schedule need **Store keys of
device backups** (no one could see the keys of a run): without it the type is greyed out
with a hint. Switching that setting off pauses such schedules: they are switched off and
show "No device backup without stored keys" until you save them again. A schedule run that
is under way then restarts no further device; a device backup it already made is not stored
(its key could not be kept).

### Backups

A backup stores the settings of one Shelly in the app: Gen2+ the configuration of all
components, the scripts with their code, the schedules and the webhooks; Gen1 the
settings and the actions. An app backup never contains passwords – a Shelly does not give
out its Wi-Fi, device or MQTT password; a [device backup](#device-backups-native) holds the
Wi-Fi password, encrypted with the device key, and its restore writes it back. Scripts, webhooks and actions are saved as they
are: a token or password written into a script or a URL is part of the backup
(encrypted). Nothing is changed on a device while it is backed up.

A backup is made

- by hand: **Back up now** in the **Backups & Config** tab (all Shellys, areas or a selection), or for one
  device in its row there or in its **Backups** dialog (row menu and device details of the
  **Devices** tab). **Back up now** for multiple devices writes one log entry for the run;
  it opens to the result of each device;
- before every update and downgrade while **Back up before every installation** is on –
  if this backup fails, nothing is installed and the reason is shown;
- by a schedule with the action **Backup**. A run stores a backup only for devices whose
  settings changed since their newest backup ("3 stored · 17 unchanged · 1 asleep · 2 not
  backed up"). "Unchanged" means the settings are the same as in the newest backup, so no
  copy is stored again; battery devices are backed up when a run finds them awake;
- before a restore (reason **Before restore**), so a restore can be taken back.

A device that should answer and does not (or whose last check failed with an error) is an
error in the log, also within a run or a schedule; a battery device that sleeps is a
warning.

The tab lists every device with its newest backup; the chevron opens all its backups with
date, reason, firmware, contents and size. The card **No Backup** names the devices
without one and why (no backup yet, password not stored, asleep, not reachable). Per
device the newest **Keep backups per device** backups stay, older ones are removed
automatically. The backup you restore stays until the next backup of the device, even
if it is the oldest one. The pin marks a backup as **Kept**: it is never removed
automatically and does not count. The bin deletes a backup after a confirmation. A device removed from Home
Assistant keeps its backups but gets no new ones.

A backup also holds the call parameters of the Shelly's schedules and the bodies of its webhooks,
as they are on the device. They can contain tokens or other secrets.

**Restore** reads the device and compares it with the backup. You choose the parts
(device settings, scripts, schedules, webhooks; Gen1: settings, actions); **Show
differences** lists what would change, with the names the Shelly uses. A chosen part is
made equal to the backup: what exists only on the device (a newer script, schedule or
webhook) is removed. **Wi-Fi and network settings** are a part of their own, not ticked
by default, and need an extra confirmation – wrong network settings can make a device
unreachable. If the backup names another Wi-Fi (SSID) than the device uses now, the
warning says so: the Wi-Fi password is not part of a backup and stays as it is on the
device, so the device can only join the Wi-Fi of the backup with the password it has
stored now. A backup can only be restored to the device it was made on (MAC address and
model), and no backup is stored while another Shelly answers at the device's address; a different firmware version is allowed, settings it does not know are skipped
and named. Afterwards the app reads the device again and shows per part what was applied;
the device restarts if a setting needs it.

A restore of an app backup has 10 minutes for reading and writing, and another 10 minutes for
the restart and reading back. If writing runs out of time, the rest is left out and the device is
not restarted; the result shows what was applied. After such a stop, or a lost connection, the app
starts only scripts that were completely written or already equal. A script interrupted while it
was written stays stopped and is listed as not applied: its code on the device is incomplete, so
restore again before the device restarts (it may start at boot). The old code is in the backup
**Before restore**.

The download icon saves one backup as a file (`.sfmb`). The app generates a password,
shows it once and seals the file with it – without the password the file cannot be
imported. The dialog shows whether the file was sent or why not (see
[Troubleshooting](#troubleshooting)). **Import backup** in the **Backups** dialog of a device takes such a file and
its password; the file must come from this device. It also takes a device backup (`.zip`,
see [Device backups (native)](#device-backups-native)). An imported backup is marked
**Imported** and **Kept**; restoring it is a separate step. All backups together move to
another instance with **Export backups** (see [Moving the backups](#moving-the-backups)).

Stored backups are encrypted with a key of this app. Key and backups are part of every
Home Assistant backup of this app, which Home Assistant protects with its own encryption.

#### Device backups (native)

Gen2+ Shellys with firmware 2.2.0 or later (Gen3, Gen4 and current Gen2; no battery
devices) can also make a **device backup**: the Shelly writes a complete backup of itself
– also the cloud connection, Bluetooth pairings, Matter and energy counters – while it
restarts once, encrypted with a key only the device creates. The app always asks for an
encrypted backup and refuses one that is not encrypted (it would hold the Wi-Fi password
in clear). It downloads the file and stores it encrypted like the app backups, under the
same **Keep backups per device**. The list shows it with the green tag **Device backup
(native)** and the contents "Complete device backup".

The check asks each such device once per firmware whether it can make one (the Shelly
lists the method `Sys.CreateBackup`); the **Back up now** dialog marks devices with
**Device backup possible** or **App backup only**. **Back up now** has a **Backup type**:
**App backup** (default, no restart) or **Device backup (native)**. For one device (its
row, or **Backups** in its menu) a small dialog always shows both: unless the device is
known for sure to make device backups, **Device backup (native)** is greyed out with the
reason (Gen 1, battery device, firmware older than 2.2.0 or a model without them, or not
known yet – check the device first) and the dialog says that the device gets an app backup.
Devices that cannot make a device backup get an app backup instead (yellow line in the
result); the progress of one device then shows no steps of a device backup, only that an app
backup is stored instead. **Devices backed up at the same time (device backups)** (default 1)
limits how many devices restart at the same time. While its device
backup runs, a device counts as restarting: nothing else is sent to it. A device whose turn
comes while other work runs on it (an installation, a check, **Reload device info**, a restart
or a password change) is not restarted: its result says why, and nothing is stored. A Shelly reached over
HTTPS makes its device backup over HTTPS with its trusted certificate only; while its
certificate is not trusted or has changed, nothing is sent – no device backup, no restore
and no app backup instead (see [Devices](#devices)).

**Shortly after an installation:** from firmware 2.2.2 on, a device backup makes a firmware
that was just installed final: the Shelly can then no longer fall back to the previous one by
itself. Check the device first, and leave some time between a scheduled installation and a
schedule with device backups. Restoring a device backup may have the same effect. App backups
are not affected.

A schedule with device backups therefore leaves out a Shelly with firmware 2.2.2 or later whose
installation by this app was confirmed less than 30 minutes ago. The log names it, no app backup is
made instead, and the next run includes it. The 30 minutes are an assumption: Shelly names no time.
**Back up now** is not affected.

**The key:** without a key a device backup cannot be restored. With **Store keys of
device backups** off (default) the result dialog shows the key of each device, with a
copy button per row and **Copy all** (one line "Device: key" each); it closes only after
you tick **I have saved the key(s)** (Escape and the back gesture keep it open). Until then
the app keeps the keys in memory only – not on disk, not in the log, gone with a restart of
the app – and starts no new backup run. If the dialog was closed otherwise, the page was
reloaded or fetching the keys failed (**Try again**), **Show result** in the bar of the
**Backups & Config** tab and **Back up now** lead back to it. With
the setting on, the keys are stored encrypted in this app (`backup_keys.json`); **Show
key** in the backup's row shows a key again (logged without the key). Switching it on
covers only new backups. Switching it off deletes every stored key at once. The dialog of
**Export backups** lists every stored key on request (see [Moving the
backups](#moving-the-backups)).

**Download** of a device backup saves the device's own file (`device-backup-…zip`), still
encrypted with the device key – no password of this app. The dialog asks you to tick **I
understand** and, while keys are stored, shows the key of the backup on request.

**Import backup** in the **Backups** dialog of a device also takes a device backup
(`.zip`) that a Shelly of the same model made itself, for example in its own web interface
or with this app on another system. It needs no password: the file stays encrypted with the
key of the device that made it. The check reads only the list of files and the manifest:
the backup must be encrypted, and the manifest must name the model and app of the device.
The backup is stored for this device with the date and firmware of its manifest, listed as
**Uploaded** and **Kept**. While **Store keys of device backups** is on, you can enter its
key in the same step; it is stored with the backup and used at the restore. The app cannot
check where the file comes from or whether the key fits – only the device checks it, at the
restore (a wrong key is refused and nothing is changed) – so keep the key safe anyway. Its restore always shows **Another device of the same
model**: set up cloud, Bluetooth pairings and Matter again afterwards.

**Restore** of a device backup first asks where to restore it (**Restore to**): the device
of the backup is preselected while it is listed; you can also choose another listed device
of the same model that can make device backups and is not removed from Home Assistant (so a
device backup of a replaced or removed Shelly can go to its successor, once it is listed).
If the preselected device cannot take it now (busy, certificate to review), the dialog says
why and still lets you choose another one. The check list refers to the chosen device: the
device (the one of the backup, or another device of the same model – allowed, but cloud,
Bluetooth pairings and Matter must be set up again there), whether its firmware supports
the restore, whether it is reachable and whether the key is stored. Only the chosen device
itself is restored: if another Shelly answers at its address (e.g. after an address change
in the router), nothing is restored. A stored key is used (the dialog says so); without one
you enter it. The red box needs a
tick: the device erases its file system, replaces all settings, scripts, schedules and the
Wi-Fi with the backup and restarts at once. Before that, the app stores an app backup
**Before restore** of the chosen device (no restart); then it uploads the file, checks the model the device
reads from it, restores it and waits up to 2 minutes for the device. A device backup of
another model is never restored: before the upload, the manifest in the file must name the
model and app of the device. The result is one of three: restored (the device restarted and
answers again), not confirmed (the command was sent, but no restart was seen – check the
device) or not restored (the command did not reach the device). The log names the chosen device and, for another device,
the device the backup was made on.

**Comparison after an update:** once an update with a backup **Before update** is
confirmed, the app reads the device again (about 15 seconds later, so its scripts have
started) and compares it with that backup. While the device shows "Updated", a line
below its firmware names the changed settings or the scripts that ran before and do not
run now; **Comparison after update** in the row menu shows the details: changed values,
settings that are new with the firmware (they have Shelly's default value, collapsed)
and the scripts. **Seen** in that dialog removes the line; the comparison stays in the
row menu until the next check of the device (the check right after an intermediate
version keeps it). Counters that change with every update (`sys.cfg_rev`) are not
compared. Nothing is changed on the device; the result is logged with the names of the
first changed settings (without their values, which may hold e.g. a server address) and the
stopped scripts. Downgrades and
installations without a backup **Before update** get no comparison. If the Shelly refused
or blocked the sign-in during the installation, the app does not read it again: the
comparison shows that reason instead.

Settings the new firmware no longer has are meant to be listed apart under **Removed with the
firmware**, for example `ble.enable` (removed in Gen2+ firmware 2.0.0). They do not count as
changed, add no line below the firmware and are only counted in the log. A component the device
no longer reports at all still counts as changed. On Gen1 this is a channel; an object missing
from the settings counts as removed.

#### Default configuration

A Shelly with firmware 2.2.0 or later (the same devices as for device backups) can keep a
**default configuration**: a copy of its whole current setup – settings, Wi-Fi with its
password, scripts, schedules and actions – stored on the Shelly itself. A factory reset then
restores that setup instead of emptying the device. Single settings cannot be chosen.

The check asks each such device once per firmware whether it can keep one (the Shelly lists
`Sys.CreateDefaultConfig`) and reads its status at every check. A Shelly with a default
configuration shows the yellow marker **Default config** next to its status; its tooltip
names the date. The device details show the line **Default configuration**. Both are shown
whether or not the option is on.

With **Manage default configurations** on, the marker, the row menu entry **Default
configuration** and the selectable action icon open its dialog (only for Shellys that can
keep one):

- **Set as default** (none set yet): enter a new password twice. The first password protects
  the default configuration; replacing and removing it later need the same password. The same
  rules as for device passwords apply: 1 to 128 characters, no control characters.
- **Replace** (one is set): enter its password. The device stores the current setup instead.
- Both need the tick **I understand that the device restarts now and that a factory reset no
  longer empties it**. The device restarts at once (its outputs follow the power-on action);
  the dialog shows the steps and waits up to 2 minutes until the device confirms the new
  default configuration.
- **Remove …** (left in the dialog) asks for the password and removes it without a restart.
  After the next factory reset the device is empty again.
- If the dialog is closed while the device restarts, the setting goes on; its result opens by
  itself when it has finished – only in the browser that started it. Other browsers show
  no result; the device row updates as usual.
- If the device fails after its restart (it does not come back in time or reports no new
  default configuration), the device shows **waiting** for 10 seconds and is then checked, so
  that its status is read again. A scheduled check that falls due meanwhile waits for it.
- Until a check has read the status of the default configuration, the dialog only asks you to
  check first (**Check now** or the check of the device).

Firmware 2.2.2 no longer offers a default configuration on battery devices that sleep, nor your
own default configuration on devices whose reset button is not controlled by the firmware.
While the password of such a device is stored here, its menu entry stays, greyed out with "not
supported by this device"; the password is kept.

A default configuration also holds the Wi-Fi access data: remove it before you pass the device
on. If the password is lost, only a reset to the true factory settings on the device itself
removes the default configuration. How this reset works depends on the model – see its manual,
for example holding the button for 30 seconds.

While the device is installed, checked, backed up, restored or restarted, while a run of
**Back up now** or a schedule runs, or while its certificate needs your review, the dialog is
not available. One default configuration is set at a time.

**The password:** with **Store passwords of default configurations** off (default) you enter it
for every step; it is sent to the device only and stored nowhere. With the setting on, a
password you enter is stored encrypted in this app after the device accepted it
(`default_config_passwords.json`); replacing and removing then use it automatically ("Stored in
this app · used automatically"). **Enter the password instead** below that row lets you type
it, for example after the default configuration was set again outside this app with another
password; the typed password is stored after success. When a check finds that the device has
no default configuration any more, or when you remove the device from the list, its stored
password is deleted. When the Shelly comes back to Home Assistant with a new device ID, its
stored password moves with it. Switching the setting – or **Manage default configurations** –
off deletes every stored password. The confirmation when you switch **Manage default
configurations** on offers to store the passwords with a tick; switching **Store passwords of
default configurations** on by itself asks for a confirmation.

**Default configuration for multiple devices:** the button **Set default config** in the
**Backups & Config** tab (next to **Back up now**, only while **Manage default configurations**
is on) opens the dialog of the same name. Tick the devices; those without a default configuration are ticked at once, devices that
have one are listed with the date and replaced only if you tick them. Devices that cannot be
set are folded under **n not possible** with the reason: Gen1, firmware older than 2.2.0, not
supported by this device (battery device, or a model without it), a default configuration whose password is not stored in this app, status unknown, busy. The
section **Password** appears only while a ticked device has no default configuration: enter one
new password twice for all of them. A device that is replaced uses its stored password (see
**Store passwords of default configurations**). Tick that you understand the restarts and the
factory reset, then **Set on n devices**. The devices are set one after the other, each
restarts once, and a failed device does not stop the run. The result lists each device; a
log entry is written for each device (kind **Default configuration**), none for the run. No
app backup is made instead, and the password is never kept in the state or the log.

### Logs

The activity log records checks, downloads, uploads, installations and downgrades,
deleted firmware, setting and password changes on devices, exports and imports of the
firmware store and of the backups,
firmware files read back from the disk, devices removed from the list, held-back updates
offered now, scheduled installations, schedule runs (with the devices left out), backups
(stored, failed, restored, deleted, downloaded, imported, compared after an update, key of
a device backup shown, stored keys shown in the backup export dialog – only their number –, stored
keys deleted), default configurations (kind **Default configuration** with its own filter: set
or replaced, not set, removed, not removed, stored passwords of default configurations deleted),
connection tests of the download server and
changes of schedules and app settings, one setting set on multiple devices (see [Device settings on multiple devices](#device-settings-on-multiple-devices)) – each with time, user and result (success, warning, error). A download names
the user of the check that fetched it; scheduled checks and their downloads name
"Schedule". A full check also counts the ignored devices ("2 ignored") and names them
in its details in the normal text colour – they are not contacted and never make the
entry a warning or error. Removed devices are counted too ("1 removed"); each one is a
warning if it still answers at its last address and an error if not. A device that does not
answer is an error; a battery device that is asleep is a warning. Filters and a device search help to find entries; **Hide successful entries** leaves only warnings and errors. Passwords never appear in the log.

The tab updates itself when a new entry is written. A red dot on the tab icon marks error
entries written since you last opened it in this browser; when you open the tab, the
entries that are new since then are marked by a bar on the left.

The bin icon deletes a single entry, **Delete all logs** the whole log (each after a
confirmation). After clearing, one entry remains that names who cleared the log.

### Settings

First the cards **Device Passwords** and **Device Settings**, then all options from [Configuration](#configuration) in the cards **Checks**, **Download
Server** (with **Test connection**, see [Download base URL](#download-base-url)), **Firmware & Storage**, **Backups**, **Home Assistant**, **Logs**, **Advanced** and **Display** (**Base colour**, **Action icons**). **Save settings** stands above and below the
cards and saves all of them. If you leave the tab or choose another language with unsaved
changes, the app asks first: **Discard** drops them, **Save** saves them before it goes on. The
i-icon next to a setting shows its help (on touch devices with a tap). While you type, a
hint warns if the download base URL is a host name or not in your local network; while
installations are disabled because of it, a notice above the tabs explains why. The card
**Firmware & Storage** holds the export and import of the firmware store (see [Moving the
firmware store](#moving-the-firmware-store)), the card **Backups** those of the backups
(**Backup store**, see [Moving the backups](#moving-the-backups)), the card **Device Passwords** sets
passwords on multiple devices at once (see [Device passwords](#device-passwords)), the card **Device Settings** applies one setting to multiple devices (see [Device settings on multiple devices](#device-settings-on-multiple-devices)). The
card **Display** chooses the language of this page: **Same as Home Assistant** (default;
English where no translation exists), English, Deutsch, Nederlands, Français, Italiano,
Español, Polski or Português. The translations other than English are machine translated. It applies at once (the page
reloads on the Settings tab), only in this browser, and needs no save. **Base colour** below it shows the chosen colour at once and is
kept with **Save settings** for all browsers, without a restart of the app (see
[Configuration](#configuration)). The status messages of the devices and the errors the app
reports are translated as well; the activity log, texts the Shelly itself sends and this
documentation stay English.
The last line links to the app page in Home Assistant, where **Changelog** next to the
version lists what changed in each version.

### Device settings on multiple devices

Settings tab → **Device Settings** → **Device settings** applies one setting to multiple
devices in one step: **NTP server**, **Eco mode**, **Cloud**, **Bluetooth**, **Websocket debug
log**, **Access point** or **HTTPS certificate**. The access point can only be turned off:
turning it on needs its name and password, so use the dialog of the device. The popups of these
settings in the device row offer the same dialog with **Turn off on multiple devices** (setting
and value preset, still changeable).

1. Choose the setting under **Choose action**, then the new value (from the Settings tab
   nothing is preset; from a popup the setting and its value are). NTP asks for a host name or
   IP address. The devices are listed once the setting and its value are chosen; for NTP the
   list shows as soon as the setting is chosen, while the field is still empty.
2. Tick the devices ("All devices that fit"). A device that already has the value is listed
   without a tick, as "already off"; you can tick it to write the value again. Devices the
   setting does not fit are folded under **n not possible** with the reason (not supported,
   Bluetooth runs automatically, not on Gen1, battery device asleep, not reachable or an error of
   the device itself at the last check – check the device first –, value unknown, busy).
3. **Continue**, check the question and **Apply to n devices** (**Back** returns to the list
   with your ticks).

Each device is set and read back on its own, up to **Max. parallel installations** at the same
time; one device that fails or does not apply the value does not stop the others. No device is
restarted automatically. While its settings are written, a device takes no installation, restart or
other change; a due scheduled installation waits. The result names the devices that need a restart to apply the change
and offers **Restart now** for exactly these. If Home Assistant uses a Shelly as Bluetooth proxy,
it turns Bluetooth on again; the dialog warns about it. A run of one setting writes one log entry (kind
**Setting**) that opens to the result of each device; its colour follows the worst result.

Devices removed from Home Assistant are left out of **Device settings**.

**HTTPS certificate** sets up a certificate on each chosen Shelly (Gen2 or later, firmware 2.0 or
later, not battery devices, reached over HTTP; one that has HTTPS on but is reached over HTTP is listed
with "replaces its present certificate", one reached over HTTPS is folded as not possible). Every Shelly gets its own key and certificate, the key travels
once unencrypted (tick **I understand that each key is sent unencrypted once**), and the devices
restart one after the other, about a minute each. A device that fails stays on HTTP and the run
goes on. You can close the progress dialog; the result shows the SHA-256 of each certificate.
The log gets one entry for each device, none for the run.
A full check started meanwhile (**Check now**, the schedule or Home Assistant) waits until all
devices of the run are done, then it runs.
Replacing and removing stay in the dialog of the device (see
[Shellys reached over HTTPS](#shellys-reached-over-https)).

### Sensors in Home Assistant

With **Sensors in Home Assistant** on (Settings tab → card **Home Assistant**) the app writes
three entities to Home Assistant for dashboards and automations:

| Entity | State | Attributes |
|---|---|---|
| `sensor.shelly_firmware_manager_updates` | number of devices in **Updates Available** (stable, not ignored, not held back) | `beta_updates`, `errors` (devices in **Attention**); with **Device list in the update sensor**: `devices` (`name`, `installed`, `available` of each device with an update, cut to 16 KB) |
| `sensor.shelly_firmware_manager_last_check` | time of the last check that ran through | `last_attempt` (end of the last full check, also of a failed or cancelled one), `failed` |
| `binary_sensor.shelly_firmware_manager_busy` | on while a check or an installation (also a downgrade) runs | `activity`: `check`, `install` or `downgrade` |

The values are written after each check, at the start and the end of an installation, when the
state of **busy** changes, every 5 minutes and after Home Assistant starts. IP addresses, MAC
addresses, device IDs and messages are never part of them; the device names only with **Device
list in the update sensor**. Every Home Assistant user sees the entities, and Home Assistant
records their history (recorder). After a restart of Home Assistant they are briefly unavailable
until the app writes them again. Turning the option off removes them; if the app stops, the last
values stay until Home Assistant restarts. Applies without a restart of the app.

An automation can start a check with the event `shelly_firmware_manager_check`. The app checks
all devices (log user **Home Assistant**), at most every 15 minutes; an event during that time or
while the app works is discarded (one log entry per 15 minutes). The check event never installs.
Automations and scripts fire events without an administrator; firing it by hand over
`POST /api/events` needs one.

```yaml
automation:
  - alias: Check Shelly firmware every Monday
    triggers:
      - trigger: time
        at: "06:00:00"
    conditions:
      - condition: time
        weekday: [mon]
    actions:
      - event: shelly_firmware_manager_check
  - alias: Tell me about Shelly updates
    triggers:
      - trigger: numeric_state
        entity_id: sensor.shelly_firmware_manager_updates
        above: 0
    actions:
      - action: notify.notify
        data:
          message: "Shelly updates available: {{ states('sensor.shelly_firmware_manager_updates') }}"
```

**Installing with an event:** with **Start installations with an event** on (same card, only with
**Sensors in Home Assistant**), the event `shelly_firmware_manager_install` installs updates. Its
data is ignored.

**Risk:** any Home Assistant automation or script can then start installations without asking
again, and the devices restart. Switching the option on therefore asks you to accept this.

- **What is installed:** the devices counted by `sensor.shelly_firmware_manager_updates` whose file
  is ready, each bound to the SHA-256 of that file (log user **Home Assistant**).
- **Left out:** beta versions, downgrades, held-back versions, scheduled installations, battery
  devices, devices whose last installation failed (until their next check), stored versions offered
  without the server's answer, and devices whose installation is blocked.
- **Limits:** at most one start every 15 minutes, counted apart from the check event. The event is
  ignored while a check, schedule run, import, restore, reload or installation runs.
- **Result:** each installation is logged as usual, **Back up before every installation** applies, and
  Home Assistant shows one notification with the sum.

```yaml
automation:
  - alias: Install Shelly updates on Sunday night
    triggers:
      - trigger: time
        at: "03:00:00"
    conditions:
      - condition: time
        weekday: [sun]
      - condition: numeric_state
        entity_id: sensor.shelly_firmware_manager_updates
        above: 0
    actions:
      - event: shelly_firmware_manager_install
```

## Device passwords

Each password-protected Shelly needs its own password (row menu ⋮ → **Device
password**, or the lock icon). The dialog first reads the protection from the Shelly,
because the list may show the state of the last check. If the Shelly does not answer,
the dialog offers only **Forget stored password**. Otherwise it offers:

- **Store existing password** – tests the password and stores it in the app; the
  device is not changed.
- **Enable protection / Change password** – sets the password on the device (Gen2+:
  user `admin`; Gen1: see below). Requires a second confirmation; keep the password safe – losing it may
  require a factory reset. **Store in this app** (on by default) keeps the new password
  for the app; without it the password is only verified, any stored password is deleted
  once the device confirms the new one, and the app cannot reach the device (checks,
  installations, settings) until you store the password.
- **Remove protection** and **Forget stored password**.

A Gen1 Shelly accepts passwords of 1 to 50 characters, a Gen2+ Shelly up to 128. After
enabling, changing or removing the protection, change the password in the Home
Assistant Shelly integration as well.

**User name:** a Gen2+ Shelly always uses the user name `admin`. A Gen1 Shelly can use
another one:

- **Where:** for **Store existing password** and **Enable protection** the dialog shows
  the field **Username**, filled with the stored name or `admin`.
- **Stored:** the app stores the name with the password (only when it is not `admin`)
  and signs in with it. **Change password** keeps the stored name. Passwords stored by
  older versions sign in as `admin`.
- **Allowed:** 1 to 50 characters: letters, digits and symbols, no spaces, no colons, no
  umlauts or accents. The 50-character limit is the app's own; the Gen1 API documents
  none.
- **Not readable:** reading the name from a protected Shelly needs a working sign-in.
  Enter the name you set in the Shelly's web interface. A Gen1 Shelly refuses a wrong
  name and a wrong password alike, so the app cannot tell which one was wrong.
- **Another name saved:** when the protection is enabled, the Shelly answers with the
  name it saved. If it differs from the one sent (e.g. shortened), the app is meant to
  report it and keep its stored password. Then sign in to the Shelly's web interface
  with the reported name and store the password with that name.

**1PM Mini Gen3/Gen4 and firmware 2.2.0:** 2.2.0 changed the device ID of these models,
2.2.1 restores it. A password set or changed under 2.2.0 stays bound to the 2.2.0 ID.
According to Shelly, its web UI then refuses the password. You can see this in
`http://<IP>/shelly`: `auth_domain` differs from `id`.

In that case **Store existing password** is meant to accept the correct password anyway.
Then use **Change password** once; the same password is fine. The app sets it with the
restored ID. The Shelly is then meant to bind the password to that ID again.

**Failed sign-ins:** the app sends a stored password once per request. Once the Shelly
refused it, a check, a backup or an installation sends nothing more with it. A Gen2+
Shelly that refuses the change or removal of its protection is expected to have changed
nothing, so the app stops there too. Each of these actions counts one failed attempt at
most.

Firmware 2.0 and newer delays sign-ins after repeated failed attempts. In that case the
app is meant to show "The Shelly temporarily blocks sign-ins" as an error. It is meant to
wait only for the short block of about 2 seconds that many sign-ins at once can cause,
without sending a password.

**Multiple devices at once:** Settings tab → **Device Passwords** → **Device passwords**. Choose the action –
**Store the existing device password in this app** or **Set password** (enables the
protection of unprotected devices, changes it on protected devices whose password is
stored) – tick the devices ("All devices that fit") and enter one password for all of
them. While a Gen1 device is ticked, the field **Username (Gen1)** (default `admin`)
sets the user name of the Gen1 devices that get protection or whose password is stored;
Gen1 devices whose password is changed keep their stored name, Gen2+ devices always use
`admin`. Devices the action does not fit are folded at the end under **n not possible**,
each with the reason (e.g. protected
without stored password: store the current password first; state unknown: reload the
device info). Each device is still set, verified, stored and logged on its own, as in
the single-device dialog; up to **Max. parallel installations** devices at the same time. A
failure on one device does not stop the others; busy devices are skipped. A password
over 50 characters is refused as a whole while a Gen1 device is ticked. The result
lists every device (done, failed, skipped). Removing the protection and forgetting a
password stay in the single-device dialog.

Passwords are stored only in the app's private storage (`credentials.json`). For Gen2+
only a hash bound to the device is stored. Gen1 devices need the password itself (Basic
Auth), and Basic Auth sends it almost unprotected through your network.

Each stored password (Gen1) or hash (Gen2+) is sealed: encrypted with the key of the app
and bound to its device. The key lies in the same app data. So the seal protects a copy
of the password file alone (shared by mistake, an excerpt for support). It does not protect
against someone who reads all of the app data or an unencrypted Home Assistant backup.

If the key or the password file cannot be read, no stored password is available until
the app is restarted, and nothing is changed: storing, changing or removing a password
is refused before the device is contacted. If a device confirmed a new password but the
password file cannot be written (e.g. a full disk), the app uses the new password until it
is restarted. A damaged password file is kept as
`credentials.damaged-<time>`; enter the passwords again (see [Troubleshooting](#troubleshooting)).

## Moving the firmware store

To move to another Home Assistant instance (or keep a copy), export the whole firmware
store in the Settings tab → **Firmware & Storage** → **Export firmware**. The export holds
the firmware only; the [backups](#backups) of your device settings have their own export
(see [Moving the backups](#moving-the-backups)):

- The app generates an **export password** and shows it once (copy icon; if the browser
  does not allow copying, the password is selected for copying by hand). Save it –
  it is stored nowhere, and the file cannot be imported without it. **Export** is
  enabled after "I have saved the password"; the browser downloads one ZIP file. The
  dialog shows "Preparing the export …" until the app sends the file, then whether it was
  sent or why not (see [Troubleshooting](#troubleshooting)). Whether the browser saves the
  file is up to the browser: check its downloads.
- The password **seals** the file: the list of all files with their SHA-256 and data
  (source, date, changelog) is protected by an HMAC-SHA256 whose key is derived from
  the password (scrypt). The file is **not encrypted**: unpacked, it shows the folders
  `Gen2+/<firmware ID>/` and `Gen1/<firmware ID>/` with readable file names (uploads
  end in `-upload`), plus `manifest.json` and `SHA256SUMS.txt`. An archive that was
  unpacked and packed again is accepted as long as no file changed.
- Stored files whose SHA-256 no longer matches are left out (warning in the log).
  Device passwords are never exported.

On the other instance: **Import firmware**, choose the file and enter the export
password. The file is checked completely – seal, every file – before anything is
stored; then the result shows how many files are new, already stored or in conflict
(each group can be expanded; conflicts are expanded). Tick "I created this export
myself or I trust its source" – only then **Import** stores the new files:

- Each file is stored as "imported", whatever the export says about its source: the
  password only proves that the file was not changed since its export, not who made
  it. It keeps its original date, changelog and intermediate marker. Gen1 files are
  imported even if Gen1 updates are off.
- An imported Gen2+ file counts as downloaded from Shelly once the Shelly update server
  offers exactly this file (same SHA-256); until then it is never provided instead of
  Shelly's file. Only import exports you made yourself or got from someone you trust.
- Already stored (same SHA-256): not stored twice; if firmware ID and version match,
  missing data is added. The source of the stored file stays.
- A changelog that came with an import is replaced by the one from the Shelly
  documentation once Shelly confirms the file.
- Conflict (same firmware ID and version, different file): the stored file is kept.
- A file of **Export store** (now **Export firmware**) of an older version also holds backups.
  This import takes only the firmware; the check and the result name the backups it leaves
  out – import them with **Import backups**. A file of **Export backups** is refused (no firmware).

The largest accepted file is set by **Max. import size (MB)**. Large files are sent in
parts of 8 MB (Home Assistant refuses single requests above 16 MB); the dialog shows
the progress. The import also needs
about twice the file size of free disk space. Not possible during a check. The import is
logged with user and counts. Uninstalling the app in Home Assistant removes its private
storage including the firmware store and the backups – export both first (**Export firmware**
and **Export backups**) if you want to keep them.

### Moving the backups

**Export backups** in the Settings tab → **Backups** → **Backup store** writes all stored
backups of your device settings into one ZIP file: app backups and device backups, with
their marks. It works like the export of the firmware store, with its own password:

- The app generates an **export password** for this export and shows it once. **Export**
  is enabled after "I have saved the password"; the browser downloads one ZIP file. The
  dialog shows whether the file was sent or why not (see [Troubleshooting](#troubleshooting));
  whether the browser saves it is up to the browser.
- The password seals the file like a store export, and each backup in it
  (`Backups/<id>.sfmb`) is encrypted with it. Without the password the file cannot
  be imported. Backups that cannot be read are left out (warning in the log).
- File names and the file list name no device: the MAC address of a backup is only inside
  its encrypted file. Files of older versions, with a folder per device
  (`Backups/<MAC>/<id>.sfmb`), are imported as well.
- Device passwords are never exported, nor are the stored keys of device backups and the
  stored passwords of default configurations: an imported device backup needs the key you
  saved yourself.
- While **Store keys of device backups** is on and the export holds device backups, **Show
  stored keys** in the export dialog lists the stored key of every device backup (device
  and date, a copy button per row and **Copy all**). Note them before the move – no file is
  written, and the log records only how many keys were shown.

On the other instance: **Import backups**, choose the file and enter its export password.
The file is checked completely – seal, every backup – before anything is stored; then the
result shows how many backups the file holds and how many are new. Tick "I created this
export myself or I trust its source" – only then **Import** stores the new backups:

- Each new backup is stored encrypted with the key of this app and marked **Imported**; a
  backup marked **Kept** in the export stays kept. Backups already stored are left as they
  are, and nothing is changed on the devices.
- A backup that cannot be read (e.g. its time lies in the future) is left out; the result
  counts it and the app log names it.
- A file of **Export store** (now **Export firmware**) of an older version holds firmware and
  backups. This import takes only the backups and names the firmware files it leaves out. A
  file of the current **Export firmware** is refused (no backups).

The largest accepted file is set by **Max. import size (MB)**, since an older combined file
can be large. The file is sent in parts of 8 MB and needs about its size of free disk space.
Not possible during a check or while another import runs; no check or schedule run starts
while the backups are stored. Export and import are logged with user and counts (filter
**Backups** in the Logs tab).

## Gen1 firmware

Shelly offers Gen1 firmware only over plain HTTP and without a checksum, so the app
cannot verify where a Gen1 file comes from. Gen1 installations show a warning, and
Gen1 files are marked "HTTP only". Turn off "Enable Gen1 updates" to skip Gen1 devices.
Gen2+ firmware is downloaded over HTTPS only.

## Troubleshooting

| Message | What to do |
|---|---|
| Installations are disabled: set the download base URL | Enter the LAN IP of Home Assistant with port 8098 in the Settings tab |
| The Shelly never requested the firmware / Connection error -14 | The download base URL is wrong or blocked: it must be the IP of Home Assistant, port 8098 must be reachable from the Shelly |
| The Shelly reports an update error: … A Shelly also reports a failed connection to the download server like this | The Shelly did not fetch the file. Check that the download base URL is reachable from it, on the host port of the app. If the message names rejected addresses, see "Download rejected" below |
| … Connection test with this Shelly passed (… s) – the download server is reachable from it now | After the failed download the app tested the connection, and it works now. Try the installation again; if it fails again, check the Shelly's Wi-Fi |
| … Connection test with this Shelly failed: … | The Shelly still cannot reach the download server. Follow the connection test message after the colon (rows "Not reachable (connection test)" and below) |
| Home Assistant install event ignored (Logs tab) | The entry names the reason: less than 15 minutes since the last start, other work runs, no device has an update that can be installed now, or installations are disabled or blocked. Send the event again later |
| download_base_url: http(s)://host:port expected, without user name, query or fragment | The address contains a user name, a password, a `?` or a `#` – remove them (see [Download base URL](#download-base-url)) |
| download_base_url: http(s)://host:port expected | The address has a wrong form, a space, a character that is not allowed in a host name, or a port that is empty, 0 or above 65535 – see [Download base URL](#download-base-url) |
| download_base_url: the IP address is not in a private network | Enter the LAN IP of Home Assistant; other addresses are refused (see [Download base URL](#download-base-url)) |
| Installations are disabled: the download base URL is not a valid address | The saved address contains characters or a host name that are not allowed – correct it in the Settings tab (see [Download base URL](#download-base-url)) |
| Installations are disabled: the IP address of the download base URL is not in a private network | The saved address was accepted by an older version of the app – correct it in the Settings tab; installations stay disabled until then |
| Download rejected: request came from 172.30.x.x | Docker hides the device address – turn off "Serve downloads only to known Shellys" |
| Not reachable (connection test) – No connection to …: timeout after 8 s (Shelly code -104) | The Shelly gets no answer from the download base URL: check the IP address, the **Host port** of the app (Settings tab) and firewalls or separate networks (VLAN, guest Wi-Fi) between the Shelly and Home Assistant |
| Not reachable (connection test) – No connection to …: connection error (Shelly code -114 / …) | The Shelly could not open a connection, usually because nothing listens on that port: check that the port of the address is the **Host port** of the app (Settings tab) and the IP address. The log entry shows the device's own answer when you open it |
| host_port: port … is already in use on … – choose another port | Another program on the Home Assistant host listens on that port; the app would not start with it. Choose another port |
| The app does not come back after a new host port | Set the port back in the **Network** section of the app page (tab **Configuration**) and start the app |
| Another web server answered at … (connection test) | The address and port lead to another server, not to the download server of this app – check the IP address and the port |
| The request reached the download server from …, not from the device address (connection test) | Network address translation (NAT, e.g. Docker or a router between networks) hides the device address – turn off **Serve downloads only to known Shellys** or route without NAT |
| No Shelly of Gen 2 or newer is known yet – run a check first (connection test) | Only Gen2+ Shellys can run the test. Run **Check now** first; Gen1 devices cannot test the connection |
| Device not reachable (connection test) | The chosen test device did not answer Home Assistant. Choose another device or **Automatic** |
| Not reachable (device details) | The device did not answer its last check. **Try again** shows whether Home Assistant still knows its address, whether the port is open and whether the device answers; check the device, its network and its address in the Shelly integration |
| Back up now: "App backup stored (the device cannot do a device backup)" | The device does not list device backups (firmware older than 2.2.0, or a model without them); or it stopped offering them during the run; it got an app backup instead. Update the firmware and try again |
| The device did not come back within 2 minutes (device backup) | The device restarted for its device backup and did not answer again in time; nothing was stored. Check that it is powered and in the Wi-Fi, then try again |
| The device backup is not encrypted – it was discarded | The device delivered a backup without encryption, which would hold the Wi-Fi password in clear; the app never keeps one. **Import backup** says the same for a `.zip` file that is no encrypted device backup (no manifest, not encrypted, damaged); nothing is stored. A backup counts as encrypted when its manifest says so and every other file in it is encrypted. Try again; if it repeats, report the firmware version and the warning in the app log (it names the files of the backup and whether each one was encrypted, never their content) |
| No device backup without stored keys (schedule) | **Store keys of device backups** was switched off, so schedules of device backups were paused. Switch it on again, or change the schedule to **App backup**, and save the schedule |
| No device backup without stored keys (schedule run) | **Store keys of device backups** was switched off while the schedule ran: the devices still waiting were not restarted, and a device backup made just then was not stored. Switch it on again and run the schedule again, or change it to **App backup** |
| The device could not create the backup (…) | The Shelly refused or failed to write its device backup; nothing was stored. Check that the device has enough free space and runs current firmware, then try again |
| The device returned no key for the backup – nothing was stored | The Shelly did not answer the backup command with a key, so the backup could never be restored. Nothing was stored. Try again; if it repeats, make an app backup and report the firmware version |
| The device restarted but reported no new backup – nothing was stored | The Shelly restarted, but its status did not report a new device backup. Try again; if it repeats, make an app backup and report the firmware version |
| The key of the device backup could not be stored – the backup was discarded | The key could not be written to the app data (for example a full disk), so the backup – which could never be restored without it – was not kept. Check the free space of Home Assistant, then try again |
| The device backup belongs to another model (…) – nothing was restored | The Shelly at the address reads the backup as made on another model. A device backup is restored only to its own model; restore an app backup instead or use the device it was made on |
| The device reads the backup as not encrypted – nothing was restored | The Shelly did not find the encryption the app expects in the file; nothing was changed. Download the backup to keep it and report the firmware version |
| This Shelly cannot keep a default configuration | The Shelly does not offer this function: Gen1, battery device, firmware older than 2.2.0, or a firmware that dropped it for this model (2.2.2). Nothing was changed and a stored password is kept |
| Not enough space on the device: the setup needs …, the default configuration may take up to … (default configuration) | The current setup is larger than the space the Shelly reserves for its default configuration. Nothing was changed and the device was not restarted. Remove scripts or other parts you do not need, then try again |
| Device reports: … (default configuration, wrong password) | The Shelly refused the password of its default configuration; nothing was changed. Enter the password chosen when it was set (with a stored password: **Enter the password instead**). If it is lost, only a reset to the true factory settings on the device itself removes it; how depends on the model – see its manual, for example holding the button for 30 seconds |
| The device could not store the default configuration (…) | The Shelly restarted but reported an error for its default configuration. Run **Check now** and look at the line **Default configuration** in the device details, then try again |
| The device restarted but reported no new default configuration | The Shelly restarted, but its status did not confirm a new default configuration. Run **Check now**: the device details show whether one is set and when; then try again if needed |
| The status of the default configuration is not known yet – check first | The app has not read the status yet, or the last restart did not end in time (the device is then checked again after 10 seconds). Wait for that check or run **Check now**, then open the dialog again |
| The device did not come back within 2 minutes (default configuration) | The device restarted to store its default configuration and did not answer again in time. Check that it is powered and in the Wi-Fi, then run **Check now**: the device details show whether it was stored |
| The password could not be stored in this app – keep it in a safe place. (default configuration) | The default configuration is set, but the app could not save its password. Keep the password yourself and enter it when you replace or remove the default configuration |
| Default configurations are not managed – switch on “Manage default configurations” | Switch on **Manage default configurations** in the Settings tab (card **Backups**) |
| This device is of another model – a device backup is restored only to a device of its model | The chosen device is not of the backup's model. Choose a device of the same model under **Restore to** |
| This device cannot restore a device backup | The chosen device has not shown for sure that it supports device backups (firmware 2.2.0 or later, checked with its current firmware). Update it if needed, run **Check now**, then try again |
| Removed from Home Assistant – no backup is restored to it | The chosen device was removed from Home Assistant. Choose another device under **Restore to** |
| Another device answers at the address of this device – run “Check now”, then choose the device again (Restore device backup?; at the restore: … – nothing was restored) | Another Shelly answers at the address the app knows for the chosen device (e.g. after an address change in the router). Nothing was changed on either device. Run **Check now** so the app reads the current addresses from Home Assistant, then open **Restore** again |
| Choose the device to restore the device backup to | The device of the backup is no longer listed. Choose a listed device of the same model under **Restore to** |
| An app backup is restored only to the device it was made on | Only device backups can go to another device. Restore the app backup on its own device |
| Restore of a device backup: wrong key | Enter the key shown after the backup (copy it exactly). Without the right key the device cannot read the backup; nothing was changed |
| The comparison could not be made (Comparison after update) | The device could not be read again after the update or its backup **Before update** is gone. The update itself is not affected; check the device's settings in its web interface if in doubt |
| The comparison could not be made: The Shelly refused or blocked the sign-in during the installation – settings not read again | The app sends no further signed request after a refused sign-in. Check the device password (row menu ⋮ → **Device password**), then compare the settings in the web interface of the Shelly |
| The Shelly downloaded the firmware but still reports … | The device did not install it – check the log in the Shelly web UI |
| After the restart the Shelly still reports … – the update was not applied | The Shelly restarted but kept its old version. Check the log in the Shelly web UI, then try the installation again from **Updates Available** |
| After the restart the Shelly still reports … The update to … can run in two steps, but the second step did not start within 180 s | The Shelly came back on its old version and did not start the second step of a [two-step update](#installing-updates). Start the installation again from **Updates Available**; do not switch the Shelly off while it installs |
| After the restart the Shelly still reports … The update to … can run in two steps, but the second step did not finish within 300 s | The Shelly downloaded the file again but did not reach the target version within 5 minutes. Start the installation again from **Updates Available**; do not switch the Shelly off while it installs |
| Target version not confirmed. The Shelly still reports … The update to … can run in two steps, but the second step did not finish | The second step of a two-step update did not come. Check the device (row menu ⋮ → **Check for updates**), then install it again |
| The Shelly reports an update error … It downloaded the firmware but rejected it | The installed firmware may be too old for a direct update to this version: check the device again – the Shelly update server names the required intermediate version (or install one via the web interface of the Shelly or an upload) |
| Check warning: the Shelly update server no longer answers with the next step | Shelly changed its update server: required intermediate versions cannot be detected. Prefer the web interface of the Shelly for devices on very old firmware |
| Shelly update server: … (device status) | The device answered, but the app could not ask the Shelly update server or store the file it names (no answer, a connection error, a full disk). Check the internet connection and the free disk space of Home Assistant, then check again |
| Error … Stored version X is ready and can be installed manually | The Shelly server could not be asked. Check again later, or install the stored version at your own risk |
| Download does not match the SHA-256 named by the manufacturer's URL | The download was damaged or altered and was not stored – check again |
| not supported by this device / Bluetooth runs automatically – no switch / not on Gen 1 / value unknown – reload device info (Device settings) | The device is skipped in a run of **Device settings** for that reason. Reload the device info with **Check now** if the value is unknown; otherwise use the dialog of the device |
| Settings are being changed – please try again in a moment | The app is writing settings to this Shelly. Wait a moment, then repeat the action |
| battery device asleep – wake it up and check it first / not reachable at the last check – check it first / error at the last check – check it first (Device settings, HTTPS certificate) | The last check did not reach the device or ended with an error of the device itself (an error of the Shelly update server, e.g. no internet, does not count), so a run of **Device settings** or of HTTPS certificates skips it. Wake a battery device up (e.g. press its button), make sure the device is powered and in the Wi-Fi, run **Check now**, then start the run again |
| … – nothing changed / The Shelly accepted the request but did not apply it (read back: …) – nothing changed (Device settings) | The device refused the setting, could not be reached or kept its old value (read back if only its answer was missing); nothing was changed there. Check the device, then repeat the run for it |
| Sent, but the Shelly could not be read back – check it again | The setting was sent, but the device did not answer the read-back, so the app does not know whether it was changed. Reload the device info and check the value |
| The access point can only be turned off on multiple devices | Turning the access point on needs its name and password: use the access point form in the dialog of the device |
| The Shelly is reached over HTTPS already | The device is skipped in a certificate run because it already uses HTTPS |
| Set – its password is not stored in this app; replace it in the dialog of the device | **Set default config** skips the device: its password is unknown to the app. Replace the default configuration in the dialog of the device |
| Many "Download rejected" lines in the app log | Only the first rejected request per address and 10 minutes is logged; the others are counted in one line |
| Connection refused: limit of … open connections … reached from … | A program on that address held more connections to the download server than allowed (40 per address, 128 in all), e.g. a network scanner. The extra connections were closed; Shellys keep downloading. Only the first one per address and 10 minutes is logged |
| Invalid firmware ID reported by the device (device status) | The device reported a firmware ID with characters other than letters, digits, `_` and `-`, so the Shelly update server was not asked. Reload the device information or restart the Shelly, then check again |
| Invalid HTTP request rejected: … from … | A program on that address sent something that is no valid HTTP request to the download server or the app page, e.g. a network scanner. It was refused; nothing to do unless the address is a Shelly. Only the first one per address and 10 minutes is logged; the others are counted in one line |
| Connection to the Shelly lost before the update command – no answer in n attempts within n s. Nothing was installed. | The Shelly did not answer the check right before the update command, usually because of weak Wi-Fi. Improve the reception (access point, antenna position) and try the installation again |
| Connection to the Shelly lost before the update command – nothing was installed | The Shelly asked for its password, or briefly blocked sign-ins, over the WebSocket. The connection then ended before the app could send the update command again. Nothing reached the device as a command. Try the installation again |
| The Shelly restarted unexpectedly before the update command (running for n s). Nothing was installed. | The Shelly restarted on its own while the app was waiting for it (power supply, firmware fault, Wi-Fi loss). Check the device and try the installation again |
| The Shelly must restart before the next update – use Restart & install | The Shelly refused the update command again with "Not committed" (code -109: it has not yet committed its running firmware) although the app had restarted it once, or the installation had already restarted it. Nothing was installed. Click **Install** again: the Install dialog offers **Restart the device first** (ticked) and **Restart & install**. A downgrade refused this way shows the device's answer instead (**Device reports: Not committed (code -109)**): restart the Shelly (**Restart**) and start the downgrade again |
| The password contains a character the Shelly cannot use: … (access point form) | Use only letters without umlauts or accents, digits and common symbols (printable ASCII) |
| The device did not answer within 2 minutes after its restart – nothing was installed | The Shelly was restarted (**Restart the device first**, or during a downgrade) but did not come back in time. Check that it is online, then try again |
| No update is held back for this device | **Offer update now** found no held version any more (e.g. the device was checked meanwhile). Reload the page |
| Weak Wi-Fi signal (−80 dBm or below) in the installation dialog | The Shelly downloads the firmware over Wi-Fi and the download may fail. Improve the reception (access point, antenna position) or install anyway and retry if it fails |
| The battery device is asleep – wake it up and check it first (Device health) | The device sleeps between wake-ups and cannot be read. Wake it up (e.g. press its button), check it, then open Device details again |
| The device was not reachable at the last check – check it first (Device health) | The app does not contact a device that did not answer at its last check. Check it again; once it answers, Device health can be read |
| The Shelly reports X instead of the target version Y | Check the device; run "Check for updates" again |
| Certificate of … is not publicly trusted | See [Certificate pinning](#shelly-servers) |
| The Shelly requires a password | Store the device password (see [Device passwords](#device-passwords)) |
| The Shelly rejected the password | The password entered or stored in this app is not the current one of the device, e.g. it was changed elsewhere. Store the current password with **Store existing password**. For a 1PM Mini Gen3/Gen4 whose password was set under firmware 2.2.0, see [Device passwords](#device-passwords) |
| The Shelly rejected the user name or password | A Gen1 Shelly refused the user name and password you entered. Check both: the user name is the one set in the Shelly's web interface, often `admin` (see [Device passwords](#device-passwords)). In the dialog for multiple devices, one user name applies to all chosen Gen1 Shellys; store a Shelly with another name on its own |
| Stored device password belongs to another device ID – enter it again | The Shelly asks for its password under another device ID than the one the stored password was tested with. Either another Shelly answers at the address, or the password was set again under another ID. That can happen on a 1PM Mini Gen3/Gen4 with firmware 2.2.0 and 2.2.1. Check the address, then use **Store existing password** again; for a 1PM Mini Gen3/Gen4, then follow [Device passwords](#device-passwords) |
| The protection could not be read (…): only the password stored in this app can be deleted (Device password) | The Shelly did not answer when the dialog opened; the reason is in brackets. Check that the device is reachable and open the dialog again. A stored password can still be forgotten |
| Another Shelly answers at this address (check, **Reload device info**, Device password, settings, Restart, schedules, connection test; also "Target version not confirmed. Another Shelly answers at this address", and "Not available – Another Shelly answers at this address" on settings, Restart and backups) | The Shelly at the address the app knows for this device reports another MAC address or generation, e.g. after an address change in the router. Nothing is sent to it, no password either, and the device keeps its data, provided update and scheduled installation. After a check found it (an action that meets it ends only that action), settings, Restart, the Wi-Fi signal, backups and setting the device password stay unavailable until a check or **Reload device info** finds the device itself again – also while a later check shows another error, e.g. not reachable; a stored password can still be forgotten. **Reload device info** stays available: it reads only the device's identity first and, if the device itself answers, shows its state from before again (where that state is not known, e.g. saved by an older version, the device shows no check result until the next check). Correct the address in the Shelly integration of Home Assistant (a fixed address in the router avoids this), then run **Check now** or **Reload device info** |
| Gen1 devices accept 1–50 characters – choose a shorter password or leave the Gen1 devices out. (Device passwords) | Use a password of at most 50 characters, or untick the Gen1 devices and set their password separately |
| The user name must have 1–50 characters: letters, digits and symbols without spaces or colons (Device password) | Enter a Gen1 user name of at most 50 characters without spaces, colons, umlauts or accents (see [Device passwords](#device-passwords)) |
| The new password could not be confirmed – the previously stored password was kept (The Shelly reports the user name “…” instead of the one sent) | The Gen1 Shelly saved another user name than the one entered, e.g. a shortened one. Sign in to the Shelly's web interface with the reported name and the new password, then use **Store existing password** with that name |
| The Shelly temporarily blocks sign-ins (too many attempts) – wait a few minutes and try again | Firmware 2.0 and newer counts failed password attempts over 10 minutes. After more than 10 it answers sign-ins only with a delay between attempts (10 s, rising to 5 minutes). Every client counts: this app, the Shelly integration of Home Assistant, a browser or a script. Make sure each one uses the current device password, wait a few minutes and check again. A restart of the Shelly or the next accepted sign-in resets the count |
| The Shelly rejected the stored current password – nothing was changed | The password stored in this app no longer works, e.g. because it was changed elsewhere. The device is meant to keep its password. Store the current password with **Store existing password**, then change it again (see [Device passwords](#device-passwords)) |
| The Shelly requires HTTPS – check the device again so the app switches to HTTPS | The Shelly answers plain HTTP only with a redirect to HTTPS. According to Shelly, devices shipped with firmware 2.0 or later always do this; older ones after Enhanced Security was switched on. A check switches the device to HTTPS: run **Check for updates** in its row menu ⋮, then trust its certificate (see [Certificate pinning](#certificate-pinning)) |
| The Shelly only accepts HTTPS and its certificate is not trusted yet – review it in the device's status | The app reaches this Shelly over HTTPS and sends it nothing until you have confirmed its certificate. Click **Trust certificate** in its status (or **Review** in the line above the list), compare the fingerprint and trust it (see [Certificate pinning](#certificate-pinning)) |
| The Shelly presents a different certificate than the one you trusted – nothing is checked, installed or backed up until you decide | Expected after a factory reset or after a new certificate was installed on the Shelly. If you know why, click **Certificate changed** in its status and trust the new certificate. If not, first find out which device answers at its address |
| The certificate of the Shelly needs your review (Install) | The installation is blocked while the certificate of the Shelly is not trusted yet or has changed. Review it in the device's status first |
| The certificate changed while you reviewed it – open the dialog again | When you confirmed, the Shelly presented another certificate than the one the dialog showed. Nothing was stored. Open the dialog again and compare the new fingerprint |
| The certificate of the Shelly could not be read (…) | The app could not open an encrypted connection to the Shelly; the reason is in brackets. Check that the device is reachable, then open the dialog again |
| The certificate changed – review it on its own in the device's status (Trust n certificates) | **Trust all n** skips a Shelly whose certificate changed since you trusted it. Review it on its own with **Certificate changed** in its status |
| The certificate of this Shelly is being trusted – please try again in a moment / A password action is running on this Shelly – please try again afterwards | The certificate dialog cannot read or trust the certificate while this Shelly is being trusted or its password is being set. **Remove from list** waits for the trust as well. Try again when that has finished |
| The certificate is trusted already (Trust n certificates) | **Trust all n** skips a Shelly whose certificate was trusted meanwhile, e.g. on its own or in another browser. Nothing more to do |
| The Shelly no longer answers over HTTPS – nothing is sent over HTTP until you decide | The Shelly whose certificate you trusted refuses the encrypted connection. With **HTTPS switched off** in its status the same Shelly answers over plain HTTP at its address – expected after a factory reset or when HTTPS was switched off on it: if you know why, choose **Back to HTTP** there. Otherwise its address changed in Home Assistant and nothing answers over HTTPS there: check which device has that address (see [Certificate pinning](#shellys-reached-over-https)) |
| HTTPS is switched off on the Shelly – decide on its own in the device's status (Trust n certificates, Trust certificate) | A Shelly that switched HTTPS off has no certificate to trust. Decide in its status whether it goes **Back to HTTP** |
| The Shelly was checked meanwhile – nothing was changed, look at its status again (Back to HTTP) | A check of this Shelly ended while **Back to HTTP** took the evidence and changed its address or its state. Look at its status and decide again if it still shows **HTTPS switched off** |
| HTTPS is not switched off on this Shelly (Back to HTTP) | The Shelly is no longer in the state **HTTPS switched off**, e.g. a check found it answering over HTTPS again. Reload the page |
| The Shelly answers over HTTPS again – check it again (Back to HTTP) | When you confirmed, the Shelly accepted the encrypted connection again. Nothing was changed. Run **Check for updates** in its row menu ⋮ |
| The Shelly did not answer over HTTP as the same device – nothing was changed (Back to HTTP) | When you confirmed, no Shelly with the same MAC address answered over plain HTTP at its address (or port 443 did not answer at all). Check that the device is on and has not changed its address, then try again |
| Another certificate action is running – wait until it has ended | Only one certificate action runs at a time in the app. |
| This Shelly cannot take a certificate from the app (Gen2 or later with firmware 2.0 or later, no battery device) | The buttons of the section **HTTPS certificate** need Gen2 or later with firmware 2.0 or later; update the Shelly first. |
| The certificate state of the Shelly changed meanwhile – open the dialog again | A check or another browser changed the state (e.g. the certificate was trusted or removed). Open the dialog again. |
| The Shelly did not accept the certificate and key (…) – nothing was pinned | The Shelly refused the upload (the device text is in the brackets) and was not restarted. If it took the certificate but refused the key, the app removes the certificate again, and at its next restart the Shelly presents its factory certificate or none. Check the password and try again. |
| The Shelly did not answer over HTTPS after its restart – nothing was pinned; check it again later | The Shelly did not come back within the time limit. Check it again later; a Shelly that answers over HTTPS then asks for the normal certificate review. |
| The Shelly took the removal but did not restart ({error}) – the certificate changes at its next restart | The Shelly accepted **Remove certificate**, but the restart failed (the device text is in the brackets). The pin stays. Restart the Shelly, or wait for its next restart, then check it again: the check shows the certificate it presents then. |
| The Shelly presents a different certificate than the one just created – nothing was pinned | After the restart another certificate than the created one answered; the app pins nothing. Check the Shelly and try again. |
| The Shelly did not accept the removal of the certificate (…) | The Shelly refused to remove it; nothing changed. |
| The Shelly did not answer after its restart – check it again later | After the removal the Shelly answered neither over HTTPS nor over HTTP in time. Check it again later. |
| The Shelly is reached over HTTP – it has no certificate to review | The app reaches this Shelly over plain HTTP now, e.g. after its address changed in Home Assistant. There is no certificate to trust; reload the page |
| Unknown device (Trust n certificates, Device passwords) | The Shelly left the list while the dialog was open, e.g. it was removed from the list or merged with another entry of the same Shelly. Reload the page and open the dialog again |
| The Shelly answered with a redirect (HTTP …) – redirects are not followed | Something at the device address sends the request elsewhere, e.g. another web server or a proxy. The app never follows a redirect: check the address of the device in the Shelly integration |
| An open access point is no longer possible on this Shelly once a password was set – use a password instead (device answer: …) | According to the Shelly API documentation, firmware 1.7.5 and newer cannot set an access point password back to empty (Secure provisioning). Keep the current password or set a new one. The app shows this text for every refused open access point that had a password. If the device answer in brackets names another reason, correct that entry |
| The Shelly refused these access point settings as invalid (device answer: … (code -103)) | The Shelly did not accept the values the form sent (code -103: invalid argument). Check the network name and the password; the device answer in brackets may name the value |
| Device reports: … (code n) | The Shelly refused the request; the text and the code come from the device itself (English). Correct the entry the text names, e.g. an access point password of 8 to 63 characters; the code helps when you report the problem |
| A Shelly is missing from the list | Open the line "N of M Shellys listed · Why are K missing?" above the list: it names the reason (disabled, not set up or ignored in Home Assistant). Shellys behind a gateway and unsupported kinds are not listed as devices (see the [FAQ](#faq)) |
| No usable address (tile in the Devices tab) | The host name does not resolve, the IP address is outside the private networks, in the internal network of Home Assistant or an address of this app, or the device has no address. Set an address in the Shelly integration (IP address or a host name that Home Assistant resolves) |
| … files read from the disk – they could have been changed (Logs tab, warning) | The firmware list was rebuilt from files in the firmware folder after the state was lost. Taken-over Gen2+ files are used only when the Shelly update server offers the same SHA-256. Delete files you do not trust in the Firmware tab; unknown files are listed there and never deleted automatically. Gen1 files read back count as imported; a device that held one shows "check the device again" |
| Session expired – reload the page | The login of Home Assistant ran out while the page was in the background. The page retries silently for about 30 seconds; if the message stays, reload the page |
| Device address … is not in a private network | Only devices in a private network are contacted (see [Download base URL](#download-base-url)). Give the Shelly an address there |
| Device address … belongs to Home Assistant itself or its internal network – check the IP address of the device in the Shelly integration | The Shelly integration names an address of Home Assistant itself: its internal network `172.30.32.0/23` (IPv6 `fd0c:ac1e:2100::/48`) or an address of this app. A Shelly is never there, so the app sends nothing to it. Correct the IP address of the device in the Shelly integration |
| The app stopped and did not start again | Turn on **Watchdog** and **Start on boot** on the app page. With the Watchdog on, Home Assistant restarts the app after it stopped unexpectedly |
| The app is shown as running but does not respond | The container health check (a TCP connection to port 8098 every 30 seconds) is meant to make Home Assistant restart the app after three failures if the Watchdog is on. Otherwise restart the app by hand and report the lines of the app log if it happens again |
| Beta version withdrawn – beta firmware is switched off in the settings (Logs tab) | **Offer beta firmware** was switched off; the offered beta is no longer offered. Check the device to get the stable offer |
| Shelly firmware: scheduled installation – … was not started (notification) | The reason follows in the text: the version or file changed, the device is ignored or was removed from Home Assistant, the certificate of the Shelly needs your review, another Shelly answers at the device's address, the update server could not confirm the file, a check or schedule ran longer than 30 minutes, or installations are disabled. Approve the installation again |
| Shelly firmware: scheduled installation – … was missed (notification) | The app was not running at the scheduled time; it does not install later. Approve the installation again |
| A stored version is offered without the answer of the Shelly update server – check the device again first (Downgrade) | The Shelly update server did not confirm the offered version. Check the device again (row menu ⋮ → **Check for updates**), then downgrade |
| “Install at” is not possible: the device was removed from Home Assistant | A removed device cannot get a scheduled installation. Install now, or add the device to the Shelly integration again and check it |
| Cancel the scheduled installation first (Downgrade) | An installation is scheduled for the device. Cancel it in the row menu or the Schedules tab, then downgrade |
| … stored address outside the local network dropped (app log) | The state file named an address of this device that is not `http(s)://` with an IP of a private network, or an address in the internal network of Home Assistant or of this app, e.g. after it was edited by hand. The app never connects to it. Run **Check now**: the app reads the current address from Home Assistant |
| Damaged schedule … dropped from the state file (app log) | A schedule in the state file could not be read (e.g. edited by hand) and was left out; the app starts with the others. Add the schedule again |
| … damaged device fields dropped: … (app log) | Fields of this device in the state file had a wrong type (e.g. edited by hand) and were left out, so the lists keep working. Run **Check now**: the app reads them from the device again |
| Damaged store entry … dropped (app log) | A firmware entry in the state file had a wrong type of firmware ID, generation or version. The file stays in the firmware folder: it is read back if its content proves its firmware, otherwise it is listed as unknown file |
| n damaged log entries dropped (app log) | Entries of the activity log had fields of a wrong type (e.g. edited by hand). They were left out; the other entries are kept |
| Changelog file partly damaged … (app log) | Parts of the stored changelog pages had a wrong form and were left out. A later check fetches the page again when it needs a changelog it does not hold |
| Not possible now – … (Run now) | A check, an installation or another schedule runs. Try again when it has finished |
| The Shelly is restarting – please try again in a moment | A restart started from the app is still running (at most two minutes). Try again when the row no longer shows **Restarting …** |
| Schedule “…” is running – please try again afterwards | **Check now** and installations wait for the end of a schedule run. Try again when the run has finished (Logs tab) |
| Schedule run: … not reachable / refused (notification) | Some devices did not answer or refused the change. The log entry of the run names them; check those devices |
| Backup before the installation failed – nothing was installed: … | The device could not be backed up (not reachable, password missing). Solve the reason named after the colon and install again, or switch **Back up before every installation** off in the Settings tab |
| No Backup: Protected, and its password is not stored in this app | Store the device password in the row menu → **Device password**; then **Back up now** |
| Other model / Model not known (Import backup) | The manifest of the device backup names another model or app than the device, or one of them is not known (e.g. the device was not checked yet). A device backup can only be imported for a device of the same model: open **Import backup** in the dialog of such a device, or check the device first |
| Another device (Restore backup? / Import backup) | The backup was made on another device (MAC address or model differ). A backup can only be restored or imported for the device it was made on |
| Device not reachable (Restore backup?) | The comparison needs the device. Check that it is on and reachable, then open **Restore** again |
| … not applied (result of a restore) | The device refused a value or does not know the setting (other firmware). The result names each one; set it in the Shelly's own web interface if needed. The state before is stored as backup **Before restore** |
| The device did not answer again after the restore | Usually restored network settings that no longer fit. Check the device in your network; if it stays away, reset it at the device and set it up again |
| …sent, but no restart of the device was detected – check the device (restore of a device backup) | The device took the restore command but did not seem to restart within 2 minutes. Check its settings in the Shelly's web interface and restore again if they are not those of the backup |
| …not restored – the restore command did not reach the device (restore of a device backup) | No connection to the device could be made for the command; nothing was restored. Check that the device is reachable, then restore again |
| The model of the device backup or of the device is not known – nothing was restored | The file of the device backup or the device itself names no model and app. A device backup is restored only when both name the same model |
| The backup file does not match its entry in the list – nothing was restored | The file of this backup holds another backup (e.g. app data copied back by hand). Nothing was changed on the device; restore another backup |
| The backup cannot be compared: its content is nested too deeply (Restore backup?) | The backup, usually an imported one, is damaged. It cannot be restored; delete it |
| The app stopped during the restore – check the device (Logs tab) | The app was stopped or restarted while a backup was restored; the device may be restored in part. Check it and restore again – the state before is stored as **Before restore** |
| The device could not be read within 10 minutes – nothing was restored | The Shelly answers very slowly. Check its Wi-Fi connection, then restore again |
| The device did not take the settings within 10 minutes – the restore was stopped / The device could not be read again within 10 minutes (result of a restore) | The Shelly answers very slowly, so the restore is incomplete or unconfirmed. A script interrupted while it was written stays stopped; its old code is in the backup **Before restore**. Check its Wi-Fi and the result on the device, then restore again |
| The device did not finish within 10 minutes – nothing was stored | The device answered too slowly or without end, in a backup run or in a single backup (also the one before an installation or a restore, which then does not start). Other devices were not held up. Check the device and back it up again |
| The device did not take the device backup within 10 minutes – nothing was restored | The device answered, but took the upload of the device backup too slowly (e.g. weak Wi-Fi). The upload was stopped before the restore command was sent. Check its Wi-Fi connection and restore again |
| The device lists more scripts / jobs / hooks than a backup holds, A script on the device is larger than a backup holds, The scripts on the device are larger than a backup holds, The device delivered its backup in too many parts, The device backup is too large for this app | The device reports far more than a Shelly holds (limits: 50 scripts, 200 schedules, 200 webhooks, 256 KB per script, 2 MB of script code, a device backup of at most 2 MB in at most 2048 parts). Nothing was stored; check the device |
| The keys of the device backups could not be fetched: … | The connection to the app was interrupted (e.g. the Home Assistant session was renewed). The keys stay in the app until you confirm them as saved: use **Try again**, or **Show result** in the **Backups** tab later. A restart of the app drops them |
| No keys are waiting – they were already confirmed as saved, or the app was restarted | The keys of this run were already confirmed as saved (e.g. in another browser tab) or the app was restarted, which drops them. Close the dialog; a key that was not saved cannot be shown again – make a new device backup of that device |
| The keys of the last device backups are not saved yet – open the result of the run (Backups & Config tab) and save them | A run of device backups has keys you have not confirmed as saved. Open **Show result** in the bar of the **Backups & Config** tab (or **Back up now**), save the keys and tick **I have saved the key(s)**; then a new run can start |
| Wrong password, or the file was changed since the download | The password does not belong to this backup file, or the file is damaged. Use the password shown at the download of exactly this file |
| Damaged backup file: its time lies in the future (Import backup) | The file names a time more than one day after now: the clock of the system that made it was wrong, or the file was built by hand. It is not imported; **Import backups** leaves such a backup out, counts it as damaged and names it in the app log |
| n backup file(s) cannot be read with the key of this app and are not listed | The key file of the app was lost, damaged or replaced (e.g. app data restored only in part), or the disk reported an error while a file was read. The files stay in the app data; with the matching key file (or once the disk reads them again) they are listed again with their marks. A key file of the wrong size is kept as `key.damaged-<time>` |
| The key of the backups cannot be read or saved – backups are off until the app is restarted | The disk reported an error while the key file was read, or a new key could not be written (e.g. the disk is full at the first start). Nothing was changed; free space if needed and restart the app. If it stays, check the storage of Home Assistant. Stored device passwords are not available meanwhile. While **Back up before every installation** is on, no installation starts until then – switch it off in the Settings tab to install without a backup |
| The list of the backups cannot be read – the marks “Kept” and “Imported” are not shown … | The disk reported an error while the list of the backups was read. The backups are listed from their files; the list itself is left as it is, so its marks are back after a restart. Until then marks cannot be changed, backups cannot be imported (they would lose their marks) and no backup is removed by **Backups per device**. Restart the app; if it stays, check the storage of Home Assistant |
| The settings of this device are too large for a backup | What the device reports is larger than a backup file may hold (4 MB stored, 16 MB unpacked), so it could never be opened again. Nothing was stored; check the device |
| The backup cannot be compared or restored: its content is damaged | The backup was imported by an older version of the app and does not hold settings in the form the app writes. Nothing was read or written; delete it. An import refuses such a file as damaged |
| The file of the keys of the device backups cannot be read – nothing is stored in it until the app is restarted (also: … of the default configurations) | The stored keys (or passwords of default configurations) could not be read at the start; the file is left as it is. Until a restart, a device backup that needs its key stored is not kept. If it stays after a restart, the file is damaged: switching **Store keys of device backups** (or **Store passwords of default configurations**) off deletes it |
| Another Shelly answers at this address – no backup was stored | Another Shelly answers at the address the app knows for this device (e.g. after an address change in the router). Run **Check now** so the app reads the current addresses from Home Assistant, or correct the address in the Shelly integration |
| A backup run is in progress / A backup is being restored | Wait for the end (bar in the **Backups & Config** tab), then try again |
| Export expired – please start it again / Download expired – please start it again | The prepared export or download was downloaded completely more than 30 seconds ago, was requested 3 times, is older than 10 minutes, or was replaced by one started in another tab or window. Start it again, in one tab only |
| Not enough free disk space for the export | The export file is written to the storage of the app before it is sent. Free disk space in Home Assistant (or delete firmware you no longer need), then export again |
| Export failed – see the app log | An unexpected error while writing the export file; the app log names it. Check the free disk space, then export again |
| Transfer interrupted (export, download) | The connection broke off before the file was sent and the browser did not ask for it again within 10 s: the page was closed or reloaded, or the app stopped. Start it again and keep the page open |
| The browser did not start the download. | The browser or the Home Assistant app blocked the download link, so the file was never requested. Allow downloads for this page (or use a desktop browser) and start it again |
| The app did not answer – check the downloads of your browser. | The dialog could not reach the app for 30 s while the file was prepared. Check whether the browser downloaded the file; if not, start it again |
| No backups stored – nothing to export (Export backups) | The app holds no backup of device settings yet. Make one with **Back up now** first |
| n damaged backup(s) left out (see the log) (Import backups) | These backups of the file could not be read with the export password, are damaged (e.g. a time in the future, content nested too deeply, or two files of the same backup with different content) or could not be written (e.g. disk full); the app log names each one. The other backups were imported. A backup export leaves out stored backups it cannot read in the same way (log entry) |
| This file holds the firmware store only – import it with “Import firmware” (Settings → Firmware & Storage) | The file comes from **Export firmware**, which holds no backups (or from a store export of an older version that held no backups). Import it in the card **Firmware & Storage**, and use a file of **Export backups** here |
| This file holds backups only – import it with “Import backups” (Settings → Backups) | The file comes from **Export backups** (or from a store export of an older version with an empty firmware store). Import it in the card **Backups**, and use a file of **Export firmware** here |
| The file holds no backups – nothing to import / The file holds no firmware – nothing to import | The file lists neither firmware nor backups. Nothing was stored |
| Could not be stored: … – details in the app log | An upload or import could not be written to the app data, for example because the disk is full. The message names the reason; the app log names the file. Free space in Home Assistant, then try again |
| Storage error: State could not be saved: … | The app could not write its state file, for example because the disk is full. The previous state file stays intact. Free space in Home Assistant; the message disappears with the next successful save |
| Storage error: The state file was unreadable – the backup of the previous save was loaded | The app's state file was damaged (e.g. by a power failure) and the copy of the save before was used. Check the devices again; the message disappears with the next restart |
| Storage error: The settings file was unreadable (kept as settings.damaged) – the defaults apply | The app's settings file was damaged and was set aside; the app runs with the default settings. Check every setting in the **Settings** tab and save; the message disappears with the next restart |
| Storage error: Invalid values in the settings file – the defaults apply for: … | The settings file holds a value the app does not accept (e.g. after a change by hand). The named settings use their defaults; check them in the **Settings** tab and save, then the message disappears |
| Storage error: The file of the device passwords was damaged and is kept as credentials.damaged-… – enter the passwords again | The password file could not be read as a list of passwords (e.g. after a power failure). It was kept under that name, never overwritten; the app starts without stored passwords. Store the passwords again in **Device password**; the message disappears with the next stored password |
| Storage error: The file of the device passwords cannot be read / The key of the app cannot be read or saved – the stored device passwords are not available … | The disk reported an error at the start (or the key could not be written). No stored password is used and nothing is changed; storing a password is refused. Restart the app; if it stays, check the storage of Home Assistant |
| Storage error: n stored device password(s) cannot be read with the key of this app | The key file of the app was replaced (e.g. app data restored only in part). The entries stay in the file and open again with the matching key file; otherwise store the passwords of these devices again |
| Storage error: n stored device password(s) were damaged and are dropped | Entries of the password file had a wrong form (e.g. changed by hand). Store the passwords of these devices again. A file of an older version is kept as it was as `credentials.damaged-…` before it is sealed |
| Storage error: The state file was unreadable and no backup could be loaded | The device list starts empty and is filled by the next check. The firmware files stay on disk; at the start the app reads back those whose content names firmware ID and version, the others are listed as **Unknown Files** in the Firmware tab (see [Firmware](#firmware)) |

An installation interrupted by a restart of the app is shown as "Unconfirmed" – check
the device and run "Check for updates".

## FAQ

**How is this different from the update entities of the Shelly integration?** The
update entities let each Shelly fetch its firmware from Shelly's servers. This app does
it differently:

- Home Assistant downloads the firmware, the Shellys need no internet access.
- Required intermediate versions are read from Shelly's update server and offered step
  by step (see [How a check works](#how-a-check-works)).
- Every approval is bound to the SHA-256 of the exact file, and the result is verified
  afterwards.
- Older versions stay stored, so a downgrade is possible (Gen2+).
- You review and install several devices in one dialog.

**Does the app manage scripts, backups or other settings of a Shelly?** It backs up the
settings of every Shelly, scripts, schedules and webhooks included, and restores them
part by part (see [Backups](#backups)). It changes only the few device settings listed
under [Devices](#devices); scripts and other settings are edited on the Shelly or with
other tools. The main job stays safe firmware updates.

**Which Shellys does the app list?** Every device of the Home Assistant Shelly
integration that has its own address in your network, Gen1 to Gen4. Devices that are
connected through another Shelly (e.g. Bluetooth devices behind a gateway) and devices
disabled in Home Assistant are not listed. Shellys that Home Assistant knows but the
app cannot update appear under **Other Shellys**, display only (see
[Requirements](#requirements)).

**Why is a device under "Removed"?** It is no longer in the Home Assistant Shelly
integration. The app keeps it so it does not vanish unnoticed. Set it up in Home
Assistant again and the mark disappears, or use **Remove from list** in its row menu.

**Do the Shellys need internet access?** No. Home Assistant asks the Shelly servers and
downloads the firmware; the Shellys fetch it from the app on port 8098.

**Does the app install updates on its own?** No. A check only provides the firmware.
Every installation needs your approval in the installation dialog. The exception is installations
started by a Home Assistant event, if you switched that on (see
[Sensors in Home Assistant](#sensors-in-home-assistant)).

**Does it offer beta firmware?** Only if you switch on **Offer beta firmware** (Gen2+);
each beta needs an extra confirmation (see [Beta firmware](#beta-firmware)).

**Is there a beta version of the app?** Release candidates of the next version appear in
the `beta` branch of the repository. To try one, add
`https://github.com/g4mm3lHa/Shelly-Firmware-Manager#beta` as a second repository in the
app store (like the stable one, with `#beta` at the end). It offers **Firmware Manager
for Shelly (Beta)**, a separate app with its own data and its own firmware store. Only
one of the two apps can use host port 8098: give the beta app another host port in the
network section of its Configuration tab (e.g. 8097) and set its download base URL to
that port. The beta app shows a red **(beta)** next to its title. Report problems as
issues, with the app version.

**Why does a Shelly drop off Wi-Fi now and then?** Since firmware 1.7.1 a Shelly pings
its gateway and drops off Wi-Fi when it gets no answer. A router that blocks pings
(ICMP) or isolates Wi-Fi clients from each other causes this. Allow pings to the router
or turn off the client isolation for the Shellys.

**What about Shellys that only accept HTTPS?** The app reaches them over HTTPS on port
443. When a Shelly answers plain HTTP with a redirect to HTTPS, the next check switches
the device to HTTPS; the app never follows the redirect itself.

Before anything is sent to the device, you confirm its certificate once. From then on
the app accepts only that certificate for this device (see
[Certificate pinning](#certificate-pinning)). Such a Shelly is never asked over plain
HTTP again, also not at a new address, unless HTTPS was switched off on it and you chose
**Back to HTTP** (see [Shellys reached over HTTPS](#shellys-reached-over-https)), or you
removed the app's certificate with **Remove certificate** and the Shelly answers over HTTP.

**Why an IP address instead of a host name?** Many Shellys cannot resolve host names of
your network. The download then fails with a connection error (see
[Download base URL](#download-base-url)).

**Why has the download server on port 8098 no login?** Shellys cannot log in to a
download server. The server serves a firmware file only during an active update – while
its device installs it – and, by default, only to that device (see [Security](#security)).

**What happens if an installation is interrupted?** The device is shown as
"Unconfirmed" or "Error". Check the device again; a failed installation can be repeated
from **Updates Available**.

**How much disk space does the firmware store need?** The Firmware tab shows the number
of files, their size and the free disk space. Firmware is never deleted automatically;
the filter **Unused** lists files no device needs. The store is part of every Home
Assistant backup of the app, so backups grow with it: the size in the Firmware tab is
about what a backup of the app adds.

**Can I go back to an older firmware?** Yes, on Gen2+ devices, if the older version is
in the firmware store and **Allow downgrades** is switched on (see
[Downgrade](#downgrade-gen2)).

## Known limitations

- Only original Shelly firmware is supported; beta versions only for Gen2+ and only while
  **Offer beta firmware** is on.
- Home Assistant OS or Supervised is required. The user interface is in English and seven
  machine-translated languages; the activity log, texts of the Shelly itself and this
  documentation are English only.
- The connection test of the download server needs a Shelly of Gen 2 or newer; Gen1
  devices cannot fetch a test address.
- An imported device backup (`.zip`): where it was made and whether its key fits cannot be
  checked before the restore; it is assigned to the device it was imported for.
- Exports and backup downloads: the dialog follows a download until the app has sent the
  file; whether the browser saved it is not shown – check the downloads of the browser.
- Scheduled installations: at most 7 days ahead, once, and not for devices removed from
  Home Assistant; schedules have one action each.
  Runs the app misses (not running) are skipped, not caught up.
- Only Shellys on Wi-Fi/LAN that are set up in the Home Assistant Shelly integration are
  supported (see [Requirements](#requirements) for the devices that are not); they are
  shown under **Other Shellys** without update function.
- Only devices with their own address in a private network (see
  [Download base URL](#download-base-url)) are contacted. The internal network of Home
  Assistant (`172.30.32.0/23`, with IPv6 also `fd0c:ac1e:2100::/48`) and the addresses of
  this app are refused as device addresses; the address of the Home Assistant host in your
  network is not known to the app and not refused. Devices connected through
  another Shelly (e.g. Bluetooth devices behind a gateway) are not listed on purpose.
- Battery devices can only be checked, updated and backed up while they are awake.
- Backups: a device may take at most 10 minutes for a backup (in a run or alone) and for
  the upload of a device backup to restore, so a slow device cannot hold the app; an app backup holds at
  most 50 scripts (256 KB each, 2 MB together), 200 schedules and 200 webhooks – far more
  than a Shelly keeps.
- Gen1 device passwords have at most 50 characters, because a Gen1 Shelly accepts no
  longer one.
- Bluetooth on firmware 2.0 and later cannot be switched here, because the Shelly has no
  switch for it any more; whether it is active at the moment is not shown.
- App backups: passwords (Wi-Fi, device, MQTT) are never part of an app backup, because a
  Shelly does not give them out – after a reset they must be entered again. Also not part: the
  key-value store, virtual components, the device profile (Gen2+) and the mode (Gen1) –
  a difference there is named, not restored – and the script Home Assistant maintains for
  its Bluetooth proxy. An app backup can only be restored to the device it was made on. A
  re-created script, schedule or webhook can get another ID on the device. Gen1: actions
  are part of a backup only where the device lets them be read.
- Device backups (native): only Gen2+ with firmware 2.2.0 or later and not on battery
  devices; each one restarts the device. Without its key a device backup cannot be
  restored – the app keeps the key only with **Store keys of device backups**. It can be
  restored to the device of the backup or to another listed device of the same model that
  can make device backups (cloud, Bluetooth pairings and Matter must be set up again there). The comparison and the
  partial restore of app backups do not apply to it. A backup export carries device backups
  but not their stored keys (nor the stored passwords of default configurations), and the
  device's own file from **Download** cannot be imported back into the app.
- Default configurations: only on Shellys with firmware 2.2.0 or later that list them, one
  device at a time, always the whole setup (also in **Back up now** for multiple devices). A backup cannot be uploaded as default
  configuration, and there is no schedule for it. A lost password can only be bypassed with a
  reset to the true factory settings on the device itself (see the manual of the model).
- Device settings on multiple devices: the access point only off, no name or access point
  data; HTTPS certificates only set up (Gen2 or later, firmware 2.0 or later, not battery
  devices), one device after the other. A device with a Bluetooth proxy in Home Assistant gets
  Bluetooth turned on again there.
- Sensors in Home Assistant: local only (Supervisor API), three fixed entities. The check
  event starts a check only; the install event installs only the stable updates that are ready.
- Keep installed versions: the installed version can be stored only while Shelly still
  offers it, so a device that already has an open update has no previous version stored.
- Offer delay: the age counts from the build date, which can lie a few days before Shelly
  starts to offer the version; that start cannot be read.
- Gen1: Shelly offers the firmware only over plain HTTP and without a checksum (see
  [Gen1 firmware](#gen1-firmware)); no downgrade; no installation progress.
- A downgrade needs the older version in the firmware store – Shelly only offers the
  current version for download. A device may refuse a downgrade.
- Communication with the Shellys is unencrypted in your network, except with Shellys
  that only accept HTTPS (see [Certificate pinning](#certificate-pinning)).
- HTTPS is used on port 443 only, like the Home Assistant Shelly integration does. An
  HTTPS address with another port in the Shelly integration counts as no usable address.
- The app sets up, replaces and removes the certificate of Gen2 or later with firmware 2.0 or
  later only, not of battery devices; the key travels once unencrypted at setup.
- A Shelly reached over HTTPS still downloads its firmware from the app's download
  server, which serves plain HTTP only, like every other Shelly. This was tested on a
  real device with Enhanced Security switched on.
- Shelly's server interfaces are not officially guaranteed; a change on their side can
  break checks until the app is updated.

## Certificate pinning

### Shelly servers

Some Shelly servers (`updates.shelly.cloud`, `fwcdn.shelly.cloud`) use certificates
from Shelly's own certificate authority, which browsers and other software do not
trust. The app therefore accepts only certificates with known fingerprints for these
hosts; the fingerprints are included.

If Shelly changes a certificate, checks fail with a message that shows the new
fingerprint. Before adding it:

1. Verify the fingerprint independently, e.g. on a phone using mobile data: open
   `https://updates.shelly.cloud/update/Plus1` and compare the certificate's SHA-256
   fingerprint.
2. Settings tab → Pinned certificates → add the host and the fingerprint → Save.

Only hosts below `shelly.cloud` can be pinned.

### Shellys reached over HTTPS

According to Shelly, devices shipped with firmware 2.0 or later accept only HTTPS;
older ones do so after Enhanced Security was switched on. A Shelly makes its certificate
itself, so no certificate authority vouches for it.

The app therefore trusts a device certificate only after you confirmed it. It then
accepts only that exact certificate for that device (pinned by its SHA-256 fingerprint).

- **Not trusted yet:** the status shows **Trust certificate** and the device is listed
  under **Attention**. The app sends the Shelly nothing: it only reads the certificate
  (an encrypted connection is opened, no request is sent). While at least one
  certificate is not trusted yet, a line above the list offers **Review**.
- **Trust this certificate?** shows the issuer, the validity and the SHA-256 fingerprint.
  Compare the fingerprint with the one your browser shows for `https://<IP>` of the
  Shelly (padlock, certificate details), because anyone able to answer in your network
  could present another one. **Trust certificate** reads the certificate again and
  stores it only if it is still the one shown; the app then checks the device.
- **Trust n certificates?** lists the Shellys whose certificate is not trusted yet and
  was read, with the start and end of each fingerprint. One tick confirms all of them;
  each one is read again and pinned on its own. Shellys without a certificate read yet
  are only counted below the table: check them again or open them on their own.
- **Certificate changed:** the Shelly presents another certificate than the one you
  trusted. Nothing is checked, installed, backed up or changed on it until you decide.
  This is expected after a factory reset or a new certificate on the Shelly; otherwise
  another device may answer at its address. **Trust new certificate** needs the tick
  **I know why the certificate changed**; it is never part of **Trust n certificates?**.
  If the dialog finds the trusted certificate again, the app checks the device; any
  other successful request to the Shelly also ends this state.
- **New address:** a Shelly whose certificate you trusted never falls back to plain
  HTTP. When Home Assistant reports a new IP address, the app asks the Shelly at
  `https://<new IP>:443` and accepts only the trusted certificate there. If the Shelly
  refuses HTTPS at the new address, the check fails with *The Shelly no longer answers
  over HTTPS – nothing is sent over HTTP until you decide*, and so do later checks there
  until the Shelly answers over HTTPS at that address; no password is ever sent over
  HTTP. A trusted Shelly that an older version of the app kept at an HTTP address is asked
  at `https://<IP>:443` from the start of the app on.
- **HTTPS switched off:** the Shelly – with a trusted certificate, or one still waiting
  for your review – refuses the encrypted connection on port 443 (the
  port is closed or the TLS handshake fails – never just a timeout or another
  certificate), and at the same IP address the same Shelly (same MAC address) answers
  plain HTTP without a redirect. The app asks it only for its identity (`/shelly`),
  without a password. The status shows the red **HTTPS switched off** and the device is
  listed under **Attention** with the same message; a red line above the list (*1 Shelly
  no longer answers over HTTPS*) offers **Review**. Nothing is checked, installed, backed
  up or changed on it. Expected after a factory reset or when HTTPS was switched off on
  the Shelly. **Back to HTTP** in **Back to HTTP?** (click the status) is your decision:
  it needs the tick *I understand that the password of this Shelly is then sent
  unencrypted in my network*, the app checks once more that HTTPS is still refused
  and the same Shelly answers over HTTP, then drops the trusted certificate (if any), reaches the
  Shelly over HTTP from then on (its password then travels unencrypted in your network)
  and checks it. The decision is recorded in the activity log. It is never part of
  **Trust n certificates?**. If the Shelly answers over HTTPS with the trusted
  certificate again, the state ends by itself; if it redirects to HTTPS again later, it
  is treated like a new HTTPS device.

The device details show the section **HTTPS certificate** with **Status** (none for a
Shelly reached over HTTP; for HTTPS trusted since a date, not trusted yet, changed or HTTPS
switched off), **Origin** and the pinned **SHA-256** fingerprint. **Origin** says
**Created by this app**, **Factory certificate (Shelly)** or names the issuer; it is
missing for a certificate you trusted with an older version. Each trusted certificate is recorded
in the activity log with a shortened fingerprint. Certificate checks cannot be switched
off.

#### Set up, replace or remove a certificate

A Shelly with a factory certificate, none or one of its own can get a certificate made
by this app. It works for Gen2 or later with firmware 2.0 or later, not for battery
devices. The buttons below the section **HTTPS certificate** are:

- **Set up HTTPS certificate** (Shelly reached over HTTP): at each check the app tries a
  TLS handshake on port 443 (3 s at most, nothing is sent); if it succeeds, the action shows
  **Not used** and Set up replaces the present certificate. The app creates a self-signed
  certificate (EC P-256, valid for 10 years, issued for the IP address of the Shelly),
  sends it with its key to the Shelly (`Shelly.PutHTTPServerCert` and
  `Shelly.PutHTTPServerKey`), restarts it and reads the certificate over HTTPS. Only if it is
  exactly the one just created, the app pins it – without the trust dialog, as your
  tick in the set-up dialog is the confirmation. Otherwise nothing is pinned.
- **Replace certificate** and **Remove certificate** (Shelly with a trusted certificate):
  replace sends a new certificate over the pinned HTTPS connection. Remove deletes
  certificate and key from the Shelly and restarts it. A Shelly with a factory
  certificate falls back to it and the app asks you to trust it (**Review certificate**);
  until you trust it, nothing is checked, installed or backed up on that Shelly;
  any other Shelly switches HTTPS off and the app reaches it over HTTP again at once; the
  result says so, and no **Back to HTTP** step follows. The password hint in the dialog
  appears only for a Shelly with a password.
- If set up or replace fails after the certificate was sent, the dialog shows its SHA-256, so you can
  recognise it later.

Please note:

- At setup the private key travels **once unencrypted** over HTTP, because the Shelly
  speaks nothing else until then. Anyone who can read along in your network at that moment
  can copy it. Set up a certificate only in a network you trust. Replace sends the key over
  the pinned, encrypted connection.
- The key exists only in the memory of the app while the action runs. It is never
  stored, logged, exported or shown.
- Replacing a factory certificate makes browsers, apps and other Shellys that trust it
  stop doing so. **Remove certificate** brings it back.
- The Shelly restarts and is not reachable for about a minute. You can close the progress
  dialog; a message reports the end. Nothing is checked, installed or backed up on that
  Shelly meanwhile, and only one certificate action runs at a time.
- After set up or replace, HTTP stays on in the Shelly and Home Assistant keeps using
  it; only this app uses HTTPS. To encrypt Home Assistant too, **Reconfigure** the Shelly
  integration with port 443 and **Verify SSL certificate** off: the connection is
  encrypted, Home Assistant does not check the certificate. With Enhanced Security on,
  port 80 redirects to HTTPS: check the device again in the app.
- The way back: **Remove certificate** – a Shelly with a factory certificate asks you to
  review it, any other Shelly is on HTTP again at once. Or the web UI of the Shelly
  (**Settings**, TLS configuration): the app then asks you to review the certificate, or
  shows **HTTPS switched off** and you decide in **Back to HTTP?**.

## Privacy and network connections

The app connects only to:

- **Your Shellys** (private IP addresses from the Home Assistant device registry, see
  [Download base URL](#download-base-url)) – to read their state, change settings you
  approve and start installations. The connection test (started by you, or by the app after
  a failed download) asks one Shelly to fetch a test address from the app's own download server; **Try again** opens a connection to the
  device's web port and asks the device for its identity. For a Shelly reached over
  HTTPS the app also reads the certificate the device presents, to show it to you.
- **Shelly servers** below `shelly.cloud` – version offers, firmware downloads and the
  official changelog pages. Only the firmware ID (e.g. `Plus1`) and, for Gen2+ devices,
  the installed firmware version are part of the request; no other information about
  your devices or Home Assistant is sent. Firmware downloads go only to these hosts on
  the default port (80 or 443) and without a user name or password in the address; a
  firmware ID with other characters than letters, digits, `_` and `-` is refused before
  any request.
- **Home Assistant** via the Supervisor – device registry, entity registry (battery
  sensors of the Shelly integration), area registry (for the **Area** column), the
  Shelly config entries and discovery flows (for **Shellys not
  listed**), notifications, the app's own settings, its slug (for the link to the app
  page) and its host port (read for the **Settings** tab, set when you change **Host
  port**), and the Home Assistant version (only for **Details for a bug ticket**). With
  **Sensors in Home Assistant** on, the app also writes its three entities through the
  Supervisor to Home Assistant and listens there for the events
  `shelly_firmware_manager_check` and `shelly_firmware_manager_install` (their data is not read);
  nothing leaves your system.
  Before a new host port is set, the app opens a TCP connection to that port on the
  address of the download base URL and closes it at once, to see whether the port is
  in use.

While **Resolve host names** is on, the app looks up each device's host name (for
example `shellyplus1pm-a0dd6c29c3e0.local`) through the name resolution of Home
Assistant on every check, for the **Host name** column. This is a lookup only; the app does not connect to the address it gets.
Names ending in `.local` are answered by mDNS in your network (Home Assistant OS and
supervised systems with systemd-resolved). On a system without it, the DNS of Home
Assistant may pass the lookup on to your configured DNS servers.

The app stores in its private data (`/data` of the app, part of a Home Assistant
backup of the app): the settings, the device list and state, the firmware files, the
activity log, the device passwords you store (`credentials.json`, encrypted), the certificate fingerprints of Shellys
reached over HTTPS (the one you trusted with the time you trusted it, and the last one
presented with issuer and validity; in the state file), the result of the last connection test
and the date of the last complete download from the download server (per device and overall),
the comparison after an update (until the next check of the device), the
[backups](#backups) of your device settings and, only while **Store keys of device
backups** is on, the keys of the device backups (`backup_keys.json`, encrypted), and, only
while **Store passwords of default configurations** is on, the passwords of the default
configurations you set (`default_config_passwords.json`, encrypted). A backup
holds the configuration a Shelly reports – including Wi-Fi names, addresses of servers,
scripts and webhook addresses, which can contain tokens – but no passwords; a device
backup (native) holds everything the Shelly keeps, also its Wi-Fi password, encrypted with
the key of the device. Nothing of it
is sent anywhere; a backup leaves the app only as a file you download or as part of a
backup export.

The user interface loads nothing from the internet. No telemetry.

Home Assistant itself downloads the app image from `ghcr.io` when you install or update
the app. The app does not connect there and nothing about your system is sent.

## Security

- The interface is only reachable through Home Assistant (administrators only) and is
  protected against cross-site requests.
- The sensors of **Sensors in Home Assistant** are visible to every Home Assistant user and
  are recorded; they hold no IP address, MAC address or device ID. The event that starts a
  check cannot install anything. The install event works only while **Start installations with an
  event** is on; then any automation or script can start the installations of the ready stable updates.
- Every approval is bound to the SHA-256 of the exact file. Downgrades, deleting
  firmware and password changes need a second confirmation.
- A store or backup import is refused if the seal or any file does not match; each export
  has its own password, shown once and stored nowhere.
- Backups of device settings are stored encrypted with a key that is created at the
  first start and stays in the app data (file mode 0600); the key and the backups lie in
  the same app data, so this protects single files, not a copy of the whole app data. A
  downloaded backup and the backups in a backup export are encrypted with the password
  shown at the download or export instead; that password is stored nowhere. A file is
  only opened if its seal matches. Restoring needs a confirmation, network settings a
  second one; an app backup never reads, stores or restores passwords. A device backup
  (native) holds the Wi-Fi password, encrypted with the device key, and its restore writes
  it back.
- Device backups (native) are always requested encrypted; a backup the device delivers
  unencrypted is discarded. The archive is stored inside the encrypted backup store. Its
  key leaves the app only in two answers that are never cached: after a backup run while
  keys are not stored – held in memory only until you confirm in the result dialog that
  you saved it, gone with a restart of the app – or on **Show key** while they are. It is
  never written to the disk unless stored, nor to the log or the state. Stored keys lie in
  `backup_keys.json` (file mode 0600), each sealed with the key of the backup store – with the same limit as above: a copy of the whole app
  data holds both.
- Device passwords (Gen1 password, Gen2+ hash) lie in `credentials.json` (file mode 0600),
  each sealed with the key of the app and bound to its device. The same key seals the
  backups, stored keys and passwords of default configurations; each sealed entry names
  its purpose, so one kind is never opened as another (entries of older versions without
  a purpose are accepted as a backup, key or default-configuration password, never as a
  device password). Passwords are never written to the
  log, the state or an answer of the app.
- The password of a default configuration reaches the app only in the request of its dialog
  (with the protection against cross-site requests; the answers are never cached). It is
  sent to the device only, never written to the log, the state or an answer. Stored
  passwords lie in `default_config_passwords.json` (file mode 0600), each sealed with the key
  of the backup store like the keys of device backups; they are deleted when their storage is
  switched off.
- The download server (port 8098) serves a firmware file only during an active update:
  while its device installs it, including the wait for the second step of a two-step
  update. A provided update that waits for your approval is not served. By default the
  file goes only to the device being updated. It has no login, because Shellys cannot
  authenticate. The one exception is the connection test, started by you or by the app after a failed
  download of a Gen2+ Shelly: a test address with
  a random token, valid only during that test, fetched once by the chosen device; it
  returns a short text, never firmware. A connection that stays idle is closed after
  30 seconds. At most 128 connections are open at a time, at most 40 from one address;
  a further one is closed at once. This leaves room for 20 parallel installations, also
  of Shellys behind a router that share one address.
- Shellys reached over HTTPS: the app accepts only the certificate you confirmed,
  pinned per device by its SHA-256 fingerprint. A changed certificate stops checks,
  installations, backups and settings of the device until you decide; certificate checks
  cannot be switched off. A pinned Shelly is never asked over plain HTTP with its
  password – not at a new address, and after HTTPS was switched off only once you chose
  **Back to HTTP** or removed the app's certificate with **Remove certificate**.
  Certificates are read only from devices at private addresses, like every device
  request, and their fingerprints are kept in the state file. A certificate the app
  makes goes to the Shelly only after your confirmation; its private key stays in memory
  for that action, is never stored or logged and is sent over plain HTTP once at setup.
- A known device is compared with the Shelly that answers at its address before any
  password is sent: another MAC address (of Home Assistant's device registry, else the
  one stored) or another generation ends the check, the reload, the password dialog,
  reading or changing the settings, Restart, the Wi-Fi signal, backups, restores,
  installations, schedules and the connection test with an error, and the device keeps
  its data. A device removed from Home Assistant whose
  old address is answered by another Shelly counts as not reachable; its stored password
  is not used. A stored address outside the private networks, in the internal network of
  Home Assistant or of this app is dropped when the app starts.
- **Details for a bug ticket** masks names, host names, IP and MAC addresses and never contains
  passwords; the text is only copied to the clipboard, nothing is sent. For a Shelly
  reached over HTTPS it names only the certificate state, not the fingerprint.
- All Python packages are bundled and pinned by checksum; the base image is pinned.
  The app runs inside its own container (as root there) without access to your Home
  Assistant files.
- An AppArmor profile (on hosts with AppArmor, e.g. Home Assistant OS) restricts the app
  further: it may only run Python, read its program files, write its private storage and
  use the network – no other programs, no special privileges.

Remaining risks: communication with Shellys reached over plain HTTP is unencrypted, and
the download server of the app serves the firmware over plain HTTP; Gen1 firmware, uploaded
files and imported files that Shelly has not offered cannot be verified; Shelly's
server interfaces are not officially guaranteed. The key of the app lies in the app data
beside everything it seals (device passwords, backups, stored keys): it protects a copy of
a single file, a support excerpt or a file shared by mistake – not someone who reads all of
the app data or an unencrypted Home Assistant backup.

## Upgrading from older versions

What changes when you update from an older version. Going back to an older app version is not
supported.

- **From 3.15.0 or older:** at the first start the stored device passwords are sealed with
  the key of the app; nothing to do. The old file is replaced only once the sealed one is
  completely written; if entries of a wrong form are dropped, the old file is kept as
  `credentials.damaged-<time>` first. An older version of the app cannot read the sealed passwords: after
  going back, store them again.
- **From 3.14.2 or older:** **Export firmware** holds the firmware only; the backups move with
  **Export backups** in the card **Backups** (see [Moving the backups](#moving-the-backups)).
  An export file of an older version holds both: **Import firmware** takes its firmware,
  **Import backups** its backups, so import it twice to move both.
- **From 3.13.3 or older:** a Shelly that only accepts HTTPS showed an error. The first
  check after the update switches it to HTTPS; then trust its certificate once (see
  [Shellys reached over HTTPS](#shellys-reached-over-https)). Gen1 passwords stored before keep
  the user name `admin`.
- **From 3.11.1 or older:** the options move from the **Configuration** tab of the app
  page into the app. At the first start the app takes over the values saved there, stores
  them itself and empties the **Configuration** tab. A value that is no longer valid gets
  its default; the app log names it. If Home Assistant cannot be asked, the app starts
  with the defaults and tries again at the next start. Going back to an older version of
  the app afterwards starts it with the default options. The card **Getting started**
  appears only on new installations; the areas of Home Assistant show after the next check.
- **From 3.8.0 or older:** these versions stored imported files as downloads, and a
  Gen1 file cannot be checked against Shelly. At the first start all stored Gen1 files
  are therefore marked as imported; a Gen1 update provided from them, also one whose
  installation failed, is withdrawn until the next check, which downloads Shelly's
  current file again. A Gen2+ update provided from a file the Shelly update server does
  not name is replaced by Shelly's file at the next check. Delete stored
  files you imported from an export you do not fully trust. **Keep installed versions**
  is on after the update: the next check also downloads the version each up-to-date
  Gen2+ device runs (about 1–2 MB per version). Switch it off if you do not need it.
- **From 3.7.1 or older:** the list **Allowed Gen1 types** is gone; all Gen1 devices of
  the Shelly integration are checked. Turn off **Enable Gen1 updates** to skip them
  (they then show as **Not checked**). A saved value is ignored. Devices that disappear
  from Home Assistant now stay in the list under **Removed**.
- **From 3.6.0 or older:** an IP address outside the private networks that was saved as
  download base URL is no longer accepted. Installations stay disabled until you correct
  it; the notice above the tabs names the reason.
- **From 3.1.1 or older:** downgrades are off after the update – switch on **Allow
  downgrades** in the Settings tab if you use them. The sort order and columns of the
  Devices table start fresh and are then kept per browser. Check that the **Watchdog**
  switch on the app page is on.
- **From 3.0.0 release candidates:** the old example address `http://192.168.178.50:8098`
  no longer needs a confirmation – it is checked like any other address. If it is not the
  address of your Home Assistant, correct it in the Settings tab (**Test connection** shows
  whether the Shellys reach it).
- **From 2.x or 1.x:** update to 3.0.0 first and start it once (it removes the former
  shared Shelly password from the stored options and converts the table settings), then
  update to the current version – or remove and reinstall the app. Backups made before
  the 3.0 upgrade still contain the old shared password.

## Support

1. Look up the message in [Troubleshooting](#troubleshooting) and the [FAQ](#faq).
2. Questions and discussion: the Home Assistant community thread
   <https://community.home-assistant.io/t/firmware-manager-for-shelly-devices/1035784>.
3. Bugs, device problems and feature requests:
   <https://github.com/g4mm3lHa/Shelly-Firmware-Manager/issues/new/choose>. Pick the
   form **Device problem** if one Shelly misbehaves. A report needs the versions of the
   app and of Home Assistant, the Shelly model, generation and firmware, the entry of
   the activity log (Logs tab) and, if there is one, the lines of the app log (Log tab
   of the app page).
4. Do not report security problems in a public issue; the repository's `SECURITY.md`
   describes the private way.

Problems of Home Assistant itself or of the Shelly firmware belong to those projects.

## Credits

Firmware Manager for Shelly is an unofficial community project. It is not affiliated
with, endorsed or sponsored by Allterco Robotics or Shelly. Shelly is a trademark of its
holder; the name is used only to say which devices the app works with. No Shelly
firmware or documentation is part of the app – firmware is downloaded from Shelly's
servers when you run a check.

The app itself is released under the MIT License (`LICENSE` in the repository). It uses
the following open-source components:

| Component | License |
|---|---|
| [aiohttp](https://github.com/aio-libs/aiohttp) (with llhttp) | Apache-2.0 and MIT |
| [aiohappyeyeballs](https://github.com/aio-libs/aiohappyeyeballs) | PSF-2.0 |
| [aiosignal](https://github.com/aio-libs/aiosignal) | Apache-2.0 |
| [attrs](https://github.com/python-attrs/attrs) | MIT |
| [cffi](https://github.com/python-cffi/cffi) | MIT-0 |
| [cryptography](https://github.com/pyca/cryptography) (with a statically linked OpenSSL, Apache-2.0) | Apache-2.0 OR BSD-3-Clause |
| [frozenlist](https://github.com/aio-libs/frozenlist) | Apache-2.0 |
| [idna](https://github.com/kjd/idna) | BSD-3-Clause |
| [multidict](https://github.com/aio-libs/multidict) | Apache-2.0 |
| [propcache](https://github.com/aio-libs/propcache) | Apache-2.0 |
| [pycparser](https://github.com/eliben/pycparser) | BSD-3-Clause |
| [typing-extensions](https://github.com/python/typing_extensions) | PSF-2.0 |
| [yarl](https://github.com/aio-libs/yarl) | Apache-2.0 |
| [Material Design Icons](https://pictogrammers.com/library/mdi/) (inlined icons) | Apache-2.0 |
| [Python](https://www.python.org/) and [Alpine Linux](https://alpinelinux.org/) (base image) | PSF-2.0 and the licenses of the Alpine packages |

The Python packages are the versions pinned in `requirements.txt`. Their license files
are part of the image (`/deps/<package>.dist-info/licenses/`), the license texts of the
app and of the icons are in `/app/licenses/`.
