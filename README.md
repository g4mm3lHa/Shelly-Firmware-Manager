<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/logo-dark.png">
    <img src="docs/images/logo-light.png" alt="Firmware Manager for Shelly" width="250">
  </picture>
</p>

# Firmware Manager for Shelly

[![Release](https://img.shields.io/github/v/release/g4mm3lHa/Shelly-Firmware-Manager)](https://github.com/g4mm3lHa/Shelly-Firmware-Manager/releases)
[![CI](https://github.com/g4mm3lHa/Shelly-Firmware-Manager/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/g4mm3lHa/Shelly-Firmware-Manager/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Supports aarch64](https://img.shields.io/badge/aarch64-yes-green.svg)
![Supports amd64](https://img.shields.io/badge/amd64-yes-green.svg)

Home Assistant app that keeps your Shelly devices (Gen1 to Gen4) up to date – locally
and under your control. It finds all Shellys of the Shelly integration, checks for new
firmware, downloads it and serves it to the devices from its own download server
in your network. Nothing is installed without your approval – except installations started
by a Home Assistant event, if you switched that on.
How this differs from the update entities of the Shelly integration is answered in the
[FAQ](shelly_firmware_manager/DOCS.md#faq).

![Devices tab with sections for updates, attention and up-to-date devices](docs/images/devices-desktop.png)

<p align="center">
  <img src="docs/images/install-dialog.png" alt="Installation dialog with checks, SHA-256 and changelog" width="420">
  <img src="docs/images/backups-phone.png" alt="Backups & Config tab on a phone" width="250">
</p>

Six base colours (Settings → Display), each in the light and the dark theme of Home Assistant:

![Base colours Default, Blue, Teal, Green, Violet and Orange, each light and dark](docs/images/base-colours.png)

## Features

- All Shellys of the Shelly integration in one list, sorted by what needs your attention,
  with search, filters, Home Assistant areas, a security overview and CSV export.
- Automatic check on a schedule; Home Assistant notifies you about new updates.
- Optional sensors in Home Assistant (updates, last check, busy) and an event that starts a check;
  another event can install the ready stable updates (off by default).
- Shellys only talk to Home Assistant – no internet access needed; a connection test checks it.
- Every installation is approved by you (except by that event), bound to the exact file
  (SHA-256) and verified afterwards; required intermediate versions are offered step by step.
- Shellys that only accept HTTPS (shipped with firmware 2.0 or newer, or Enhanced
  Security on): each device certificate is pinned after you confirmed it, and the app can
  set up, replace or remove one.
- Install now or at a chosen time (up to 7 days ahead); optional beta firmware (Gen2+).
- Optional hold-back of brand-new versions for a number of days.
- The version a device runs is kept, so you can go back to it (downgrade, Gen2 and newer).
- Device settings, cloud switch and passwords for one or many devices; the firmware
  store moves to another Home Assistant instance as one sealed ZIP file.
- Schedules restart Shellys or switch their cloud or Bluetooth at fixed times.
- Backups of the device settings (scripts, schedules and webhooks included): by hand,
  before every installation and on a schedule; compare and restore part by part.
  Shellys with firmware 2.2.0 or newer also make complete device backups and keep a
  default configuration for a factory reset.
- English, German, Dutch, French, Italian, Spanish, Polish, Portuguese (machine translated).

## Requirements

- Home Assistant OS or Home Assistant Supervised (apps need the Supervisor; Home
  Assistant Container and Core cannot run apps), version 2026.10 or newer.
- A 64-bit system: `aarch64` (e.g. Raspberry Pi 4 or 5) or `amd64`.
- The Home Assistant Shelly integration – the app works with the devices it knows: Shellys
  on Wi-Fi/LAN. Not supported: Shelly BLU, Zigbee, Matter and MQTT-only devices (Gen4
  with Zigbee/Matter firmware only when also set up in the Shelly integration).
- The Shellys must reach Home Assistant on TCP port 8098.

Only original Shelly firmware is supported. More limits:
[Known limitations](shelly_firmware_manager/DOCS.md#known-limitations).

## Installation

1. Add this repository to your Home Assistant app store:

   [![Open your Home Assistant instance and show the add app repository dialog with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fg4mm3lHa%2FShelly-Firmware-Manager)

   Or by hand: **Settings → Apps → App store → ⋮ → Repositories**, enter
   `https://github.com/g4mm3lHa/Shelly-Firmware-Manager` and click **Add**.
2. Open **Firmware Manager for Shelly** in the app store and click **Install**.
3. Start the app and set the **download base URL** in its Settings tab – see
   [Quick start](shelly_firmware_manager/DOCS.md#quick-start). Installations on Shellys
   are disabled until it is set. This badge opens the app page in your Home Assistant:

   [![Open your Home Assistant instance and show the app.](https://my.home-assistant.io/badges/supervisor_addon.svg)](https://my.home-assistant.io/redirect/supervisor_addon/?addon=7bbcfb16_shelly_firmware_manager)

Updates of the app are offered by Home Assistant like for any other app.

## Documentation

- [User documentation](shelly_firmware_manager/DOCS.md) – also the Documentation tab of
  the app page in Home Assistant. It covers the configuration, every tab,
  [troubleshooting](shelly_firmware_manager/DOCS.md#troubleshooting) and a
  [FAQ](shelly_firmware_manager/DOCS.md#faq).
- [Version history](shelly_firmware_manager/CHANGELOG.md)

## Privacy and security

The app connects only to your Shellys in your private network, to the Shelly servers
below `shelly.cloud` (version offers, firmware, changelogs) and to Home Assistant. Only
the firmware ID and, for Gen2+, the installed version are sent to Shelly. The user
interface loads nothing from the internet, and there is no telemetry. Details:
[Privacy and network connections](shelly_firmware_manager/DOCS.md#privacy-and-network-connections)
and [Security](shelly_firmware_manager/DOCS.md#security).

## Support

1. Look up the message in
   [Troubleshooting](shelly_firmware_manager/DOCS.md#troubleshooting) and the
   [FAQ](shelly_firmware_manager/DOCS.md#faq).
2. Questions and discussion: the
   [Home Assistant community thread](https://community.home-assistant.io/t/firmware-manager-for-shelly-devices/1035784).
3. Found a bug, has one Shelly a problem, or do you miss a feature? Open an
   [issue](https://github.com/g4mm3lHa/Shelly-Firmware-Manager/issues/new/choose) with
   the matching form. A report needs the versions of the app and of Home Assistant, the
   Shelly model, generation and firmware, the entry of the activity log and, if there is
   one, the lines of the app log.
4. Security problems are not reported in public issues – see
   [`SECURITY.md`](SECURITY.md).

Problems of Home Assistant itself or of the Shelly firmware belong to those projects.

## Contributing

Pull requests are welcome after the change was agreed on in an issue. Setup, checks
and rules: [`CONTRIBUTING.md`](CONTRIBUTING.md).

## License

Released under the [MIT License](LICENSE). Components used and their licenses are listed
in the [credits](shelly_firmware_manager/DOCS.md#credits).

This is an unofficial community project. It is not affiliated with, endorsed or sponsored by
Allterco Robotics or Shelly. Shelly is a trademark of its holder.

Developed with AI assistance; every change reviewed by the maintainer.
