"""Text of "Details for a bug ticket" (device details): what a report on GitHub or a
question in a forum needs, with names and addresses masked (pure functions; the
manager collects the values, see Manager.device_report).

Masked: every name of the device (Home Assistant name, Shelly name, host name) as
"[Name 1]", the host name of the download base URL as "[Host name]", IPv4 addresses
to their first two numbers ("192.168.x.x"), IPv6 addresses entirely, MAC addresses and
Shelly device IDs to their last four characters. Passwords never reach this module.
"""

import ipaddress
import re
import time
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

from shelly import plain

LOG_LINES = 5  # log lines of the device in the text

LINE_MAX = 300  # characters of one log line

# IPv4 address
IPV4_RE = re.compile(r"\b(\d{1,3})\.(\d{1,3})\.\d{1,3}\.\d{1,3}\b")
# Candidate for an IPv6 address: a run of hex digits, colons and dots with at least one colon,
# optionally in brackets; only a candidate that ipaddress accepts is masked (a time like 20:14 stays)
IPV6_CANDIDATE_RE = re.compile(r"(?<![\w:.])(\[)?([0-9A-Fa-f.:]*:[0-9A-Fa-f.:]*)(?(1)\])(?!\w)")
# MAC address with or without separators, also inside a Shelly ID (shellyplus1-a8032ab12345)
MAC_RE = re.compile(r"\b[0-9A-Fa-f]{2}(?:[:-]?[0-9A-Fa-f]{2}){5}\b|(?<=-)[0-9A-Fa-f]{12}\b")

# Fields of a log entry that the text shows (anything else stays out)
LOG_FIELDS = ("event", "old", "new", "version", "offer", "error", "detail", "result", "reason", "message")


class Masker:
    """Replaces names and addresses in texts of the report (see the module text)."""

    def __init__(self, own: Iterable[object], hosts: Iterable[str | None] = ()) -> None:
        """own: the names of the device itself, all shown as "[Name 1]". hosts: other host
        names to hide (the host of the download base URL), shown as "[Host name]" wherever they
        stand as a whole name (any case); an IP address among them is left to the address rules."""
        self.names: dict[str, str] = {}
        for name in own:
            if isinstance(name, str) and name.strip():
                self.names[name.strip()] = "[Name 1]"
        self.hosts: list[re.Pattern[str]] = []
        for host in hosts:
            name = (host or "").strip().rstrip(".")
            if not name or _is_ip(name):
                continue
            # A whole host name only: not inside a longer name, word or address (a dot that
            # ends the sentence stays)
            self.hosts.append(re.compile(rf"(?<![\w.-]){re.escape(name)}(?!\.?[\w-])", re.IGNORECASE))

    def text(self, value: object) -> str:
        """value with every known name and every address masked."""
        out = plain(value, LINE_MAX)
        for name in sorted(self.names, key=len, reverse=True):  # longest first: no partial replacement
            out = out.replace(name, self.names[name])
        for pattern in self.hosts:
            out = pattern.sub("[Host name]", out)
        # IPv6 first: the MAC pattern would otherwise take twelve hex digits out of an IPv6 address
        out = IPV6_CANDIDATE_RE.sub(_mask_ipv6, out)
        out = MAC_RE.sub(lambda m: "****" + re.sub(r"[:-]", "", m.group(0))[-4:].upper(), out)
        return IPV4_RE.sub(lambda m: f"{m.group(1)}.{m.group(2)}.x.x", out)


def _is_ip(text: str) -> bool:
    """True for an IPv4 or IPv6 address (masked by the address rules, not as a host name)."""
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def base_host(url: object) -> str | None:
    """Host of the download base URL (None if it has none or cannot be read)."""
    try:
        return urlsplit(str(url or "")).hostname
    except ValueError:
        return None


def _mask_ipv6(match: re.Match[str]) -> str:
    """Replacement of an IPv6 candidate: "[IPv6]" when it is an IPv6 address (a trailing "." or
    ":" of the sentence stays), otherwise the candidate unchanged."""
    candidate = match.group(2)
    for core in (candidate, candidate.rstrip(".:")):
        try:
            ipaddress.IPv6Address(core)
        except ValueError:
            continue
        return "[IPv6]" + candidate[len(core) :]
    return match.group(0)


def _when(ts: object) -> str:
    """Local time "YYYY-MM-DD HH:MM" of an epoch, "–" without one."""
    if not isinstance(ts, (int, float)) or isinstance(ts, bool) or not ts:
        return "–"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def log_lines(entries: Iterable[dict[str, Any]], name: str, masker: Masker) -> list[str]:
    """The newest LOG_LINES lines of the log about the device named name: its own
    entries and its findings in check entries."""
    lines: list[str] = []
    for entry in entries:  # newest first
        kind = str(entry.get("kind") or "")
        parts: list[dict[str, Any]] = []
        if entry.get("device") == name:
            parts.append(entry)
        if kind == "check":
            parts += [f for f in entry.get("findings") or [] if isinstance(f, dict) and f.get("device") == name]
        for part in parts:
            severity = part.get("severity") or entry.get("severity") or ""
            fields = [f"{key}: {part[key]}" for key in LOG_FIELDS if part.get(key) not in (None, "", [])]
            line = f"{_when(entry.get('ts'))} {kind} {severity}" + (" – " + " · ".join(fields) if fields else "")
            lines.append(masker.text(line))
        if len(lines) >= LOG_LINES:
            break
    return lines[:LOG_LINES]


def report(values: dict[str, Any], entries: Iterable[dict[str, Any]]) -> str:
    """The text for a report. values: app, home_assistant, arch, the device entry
    ("device", with "cert_state" for a device reached over HTTPS), whether a password is
    stored ("password_stored"), the download base
    URL (as shown, without user name or password) and its last connection test, the options
    that matter for a report. The host name of the download base URL is masked everywhere in
    the text, like the names of the device."""
    dev: dict[str, Any] = values["device"]
    masker = Masker(
        [dev.get("name"), dev.get("shelly_name"), dev.get("host_name"), dev.get("shelly_id")],
        [base_host(values.get("download_base"))],
    )
    gen = dev.get("gen")
    offer = dev.get("offer_version")
    lines = [
        f"App: Firmware Manager for Shelly {values['app']}",
        f"Home Assistant: {values.get('home_assistant') or 'unknown'} · {values.get('arch') or '?'}",
        "",
        f"Device: {dev.get('model') or '?'} · Gen {gen or '?'} · {dev.get('type') or '?'}",
        f"Firmware: {dev.get('version') or '?'}"
        + (f" · offered {offer} ({'beta' if dev.get('beta') else 'stable'})" if offer else ""),
        (
            f"Status: {dev.get('status') or '?'} · last check {_when(dev.get('last_check'))}"
            f" · last success {_when(dev.get('last_success'))}"
        ),
    ]
    if dev.get("message"):
        lines.append(masker.text(f"Message: {dev['message']}"))
    lines += [
        masker.text(
            f"Name: [Name 1] · IP: {dev.get('ip') or '?'} · MAC: {dev.get('mac') or '?'}"
            + (" · battery device" if dev.get("battery") else "")
        ),
        "Password protection: "
        + ("on" if dev.get("auth_enabled") is True else "off" if dev.get("auth_enabled") is False else "unknown")
        + f" · password stored in the app: {'yes' if values.get('password_stored') else 'no'}",
    ]
    if dev.get("cert_state"):  # reached over HTTPS: the state only (a fingerprint would be masked like a MAC)
        lines.append(f"HTTPS certificate: {dev['cert_state']}")
    test = values.get("connection_test")
    test_text = "not tested"
    if isinstance(test, dict):
        test_text = ("reachable" if test.get("ok") else "not reachable") + f" ({_when(test.get('at'))})"
        if test.get("detail"):  # the device's raw answer of a failed test
            test_text += f" · device answer: {test['detail']}"
    base = values.get("download_base") or "not set"
    lines.append(masker.text(f"Download base URL: {base} · connection test: {test_text}"))
    lines.append("Options: " + " · ".join(f"{k} {v}" for k, v in values.get("options", {}).items()))
    found = log_lines(entries, str(dev.get("name") or ""), masker)
    lines += ["", f"Log (last {len(found)} entries of this device):" if found else "Log: no entries of this device"]
    lines += found
    return "\n".join(lines)
