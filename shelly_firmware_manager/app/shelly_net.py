"""Device addresses: which addresses the app may contact and how they are found.

Every device request goes to an origin made by resolve_device_origin: the host of the
integration's configuration_url resolved once, every address checked against the fixed
list LAN_NETWORKS and the first one pinned as 'http://<ip>:<port>' or 'https://<ip>:443'
(no DNS rebinding between the check and the request). The list is never extended (no carrier-grade NAT,
no link-local addresses). A device address must in addition not lie in the internal network
of Home Assistant (HA_INTERNAL_NETWORKS) or be an address of this app's own container
(is_device_address), so a registry entry pointing there never receives the device requests.
The address of the Home Assistant host in the LAN is not known to the app and not refused.
The host name helpers only look a name up for the Host name
column (the host name of the registry entry, else <device id>.local; a name set on the
Shelly is never used); they never send a request.
"""

import asyncio
import ipaddress
import re
import socket
from pathlib import Path
from urllib.parse import urlsplit

from shelly import ShellyError, clip, error_text

# Why the device registry gives no usable device address (AddressError.reason)
ADDRESS_MISSING = "missing"  # no configuration_url, or neither http://host[:port] nor https://host[:443]
ADDRESS_UNRESOLVED = "unresolved"  # host name does not resolve
ADDRESS_NOT_PRIVATE = "not_private"  # (resolved) IP address outside LAN_NETWORKS
# (resolved) IP address of Home Assistant itself: inside HA_INTERNAL_NETWORKS or an address of this app
ADDRESS_HOME_ASSISTANT = "home_assistant"

HTTPS_PORT = 443  # the only port a device is reached at over HTTPS
DEFAULT_PORTS = {"http": 80, "https": HTTPS_PORT}  # port of a device URL that names none, by scheme


class AddressError(ShellyError):
    """The device registry gives no usable local address for a device; reason is one
    of ADDRESS_MISSING, ADDRESS_UNRESOLVED, ADDRESS_NOT_PRIVATE, ADDRESS_HOME_ASSISTANT."""

    def __init__(self, reason: str, message: str) -> None:
        """Error with the machine-readable reason and the text for the user."""
        super().__init__(message)
        self.reason = reason


# Networks a Shelly may be in: the private IPv4 ranges (RFC 1918) and the unique local
# IPv6 addresses (RFC 4193). A fixed list on purpose: the result does not depend on what
# the Python version in use counts as "private". Everything else is refused – loopback,
# link-local, carrier-grade NAT, multicast, public addresses, and IPv4 addresses written
# as IPv6 (::ffff:a.b.c.d).
LAN_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)


def is_lan_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True only for an address inside one of LAN_NETWORKS. Also the rule of the download
    base URL (app_options); a device address must pass is_device_address."""
    return any(ip in network for network in LAN_NETWORKS)


# Internal network of Home Assistant: the Supervisor puts Core, the Supervisor, its DNS,
# the Ingress proxy and every app without host network (this app included, see config.yaml)
# into this fixed Docker network, IPv4 and (with IPv6 switched on) its IPv6 network – the
# Supervisor's DOCKER_NETWORK_MASK and DOCKER_IPV6_NETWORK_MASK. They lie inside
# 172.16.0.0/12 and fc00::/7 but never hold a Shelly; a device request there would reach
# Home Assistant itself.
HA_INTERNAL_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("172.30.32.0/23"),
    ipaddress.ip_network("fd0c:ac1e:2100::/48"),
)

# Kernel lists of the container's own addresses (Linux, read with the standard library only):
# the IPv4 routing table (an address of an interface is a '/32 host LOCAL' entry) and the
# IPv6 addresses of the interfaces (first field: 32 hex digits)
FIB_TRIE = Path("/proc/net/fib_trie")
IF_INET6 = Path("/proc/net/if_inet6")


def own_addresses() -> set[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """The IP addresses of this app's own network interfaces, read from FIB_TRIE and IF_INET6
    (small text files the kernel builds in memory, so read at every call: no stale list
    after the container's network changed). A file that cannot be read or an entry that is
    no address adds nothing (e.g. outside Linux or without IPv6)."""
    found: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    try:
        candidate = ""
        for line in FIB_TRIE.read_text(encoding="ascii", errors="replace").splitlines():
            entry = line.strip()
            if entry.startswith("|-- "):
                candidate = entry[4:].strip()  # the address the next line describes
            elif entry.startswith("/32 host LOCAL") and candidate:
                found.add(ipaddress.IPv4Address(candidate))
    except (OSError, ValueError):
        pass
    try:
        for line in IF_INET6.read_text(encoding="ascii", errors="replace").splitlines():
            fields = line.split()
            if fields and len(fields[0]) == 32:
                found.add(ipaddress.IPv6Address(int(fields[0], 16)))
    except (OSError, ValueError):
        pass
    return found


def is_home_assistant_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True for an address of Home Assistant itself as far as the app knows it: inside
    HA_INTERNAL_NETWORKS or one of the app's own addresses (own_addresses). The address of
    the Home Assistant host in the LAN is not among them."""
    return any(ip in network for network in HA_INTERNAL_NETWORKS) or ip in own_addresses()


def is_device_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True only for an address a Shelly may be contacted at: inside LAN_NETWORKS and not an
    address of Home Assistant itself (is_home_assistant_address)."""
    return is_lan_address(ip) and not is_home_assistant_address(ip)


def home_assistant_text(address: str) -> str:
    """Text of AddressError(ADDRESS_HOME_ASSISTANT) for the refused address (shown at the device)."""
    return (
        f"Device address {address} belongs to Home Assistant itself or its internal network – "
        "check the IP address of the device in the Shelly integration"
    )


def host_name_of(configuration_url: str | None) -> str | None:
    """Host name of the integration's configuration_url (e.g. shellyplus1-abc.local);
    None for an IP address or a URL without host (shown in the Host name column)."""
    try:
        host = urlsplit(configuration_url or "").hostname
    except ValueError:
        return None
    if not host:
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return clip(host, 253)
    return None


# Device ID as a host name label (Gen2+ id, e.g. shellyplus1pm-a0dd6c29c3e0; Gen1
# /settings device.hostname, e.g. shelly1-b929cc). A name set on the Shelly is not a host
# label: it may contain spaces and is only the DNS-SD service instance name.
HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

HOST_RESOLVE_TIMEOUT_S = 5  # longest wait for one host name lookup (mDNS may be slow)


def local_host_name(device_id: object) -> str | None:
    """Host name <device id>.local the device announces itself under (mDNS), from
    the ID the device reports; None if the ID is missing or no valid host label. The
    .local host stays the device ID also when a name is set on the Shelly (the name
    is only its DNS-SD service instance name)."""
    label = str(device_id or "").strip().lower()
    return f"{label}.local" if HOST_LABEL_RE.fullmatch(label) else None


async def host_resolves(host: str) -> bool:
    """True if the host name resolves to at least one address within
    HOST_RESOLVE_TIMEOUT_S. Any address counts: it is not checked that the address
    belongs to the device. Only a lookup: no request is sent to the address."""
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, 80, type=socket.SOCK_STREAM), HOST_RESOLVE_TIMEOUT_S
        )
    except (OSError, UnicodeError, TimeoutError):  # socket.gaierror is an OSError
        return False
    return bool(infos)


async def resolve_lan_address(host: str) -> str | None:
    """The IP address to contact for host (an IP address or a host name) if it lies inside
    LAN_NETWORKS, else None. A host name counts only if it resolves within
    HOST_RESOLVE_TIMEOUT_S and every address it resolves to is a LAN address (rule:
    nothing outside the LAN is contacted); the lowest of them is returned. Only a lookup:
    nothing is sent to the address. Used for the host of the download base URL, never for a
    device (a device origin comes from resolve_device_origin)."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return str(ip) if is_lan_address(ip) else None
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, None, type=socket.SOCK_STREAM), HOST_RESOLVE_TIMEOUT_S
        )
        addresses = sorted({ipaddress.ip_address(str(info[4][0]).split("%")[0]) for info in infos}, key=str)
    except (OSError, UnicodeError, TimeoutError, ValueError):  # socket.gaierror is an OSError
        return None
    if not addresses or not all(is_lan_address(address) for address in addresses):
        return None
    return str(addresses[0])


async def resolve_device_origin(configuration_url: str | None) -> str:
    """Returns 'http://<private-ip>:<port>' or 'https://<private-ip>:443' from the
    integration's configuration_url (an IPv6 address in brackets).

    http keeps its port (default 80); https is accepted on port 443 only (written or
    implied). Raises AddressError (with its reason) if the registry gives no usable
    address: no URL, another scheme, https on another port, a user name or password in
    the URL, a host name that does not resolve, an address outside the private
    networks (LAN_NETWORKS), or an address of Home Assistant itself (its internal network
    or an address of this app, ADDRESS_HOME_ASSISTANT; see is_device_address)."""
    try:
        parts = urlsplit(configuration_url or "")
        port = parts.port or DEFAULT_PORTS.get(parts.scheme)
    except ValueError:  # invalid port or brackets
        raise AddressError(ADDRESS_MISSING, "No usable local device address in the device registry") from None
    usable = parts.scheme == "http" or (parts.scheme == "https" and port == HTTPS_PORT)
    if not usable or port is None or not parts.hostname or parts.username or parts.password:
        raise AddressError(ADDRESS_MISSING, "No usable local device address in the device registry")

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as err:
        raise AddressError(
            ADDRESS_UNRESOLVED, f"Host name {clip(parts.hostname, 100)} could not be resolved ({error_text(err, 100)})"
        ) from None
    addresses = sorted({str(info[4][0]).split("%")[0] for info in infos})
    if not addresses:
        raise AddressError(ADDRESS_UNRESOLVED, f"Host name {clip(parts.hostname, 100)} could not be resolved")
    for address in addresses:
        if not is_lan_address(ipaddress.ip_address(address)):
            raise AddressError(ADDRESS_NOT_PRIVATE, f"Device address {address} is not in a private network")
        if is_home_assistant_address(ipaddress.ip_address(address)):
            raise AddressError(ADDRESS_HOME_ASSISTANT, home_assistant_text(address))

    ip = addresses[0]
    host = f"[{ip}]" if ":" in ip else ip
    return f"{parts.scheme}://{host}:{port}"


def lan_origin(origin: object) -> bool:
    """True if origin is an origin resolve_device_origin may have made: 'http://<ip>[:<port>]'
    or 'https://<ip>[:443]' with an IP address (IPv6 in brackets) that is a device address
    (is_device_address: inside LAN_NETWORKS, not of Home Assistant itself) and nothing else
    (no user name, password, path, query or fragment). Used for origins read from the state
    file, which was not written by this check."""
    if not isinstance(origin, str):
        return False
    try:
        parts = urlsplit(origin)
        port = parts.port or DEFAULT_PORTS.get(parts.scheme)
        ip = ipaddress.ip_address(parts.hostname or "")
    except ValueError:  # invalid port, brackets or IP address (also a host name)
        return False
    if parts.scheme not in DEFAULT_PORTS or (parts.scheme == "https" and port != HTTPS_PORT):
        return False
    if parts.username or parts.password or parts.path not in ("", "/") or parts.query or parts.fragment:
        return False
    return is_device_address(ip)


def origin_ip(origin: str) -> str | None:
    """IP address from an origin created by resolve_device_origin."""
    return urlsplit(origin).hostname
