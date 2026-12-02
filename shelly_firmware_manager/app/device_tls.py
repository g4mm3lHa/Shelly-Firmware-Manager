"""Certificates of Shellys reached over HTTPS: the pin registry and the certificate reader.

A Shelly with an HTTPS origin ('https://<ip>:443', see shelly_net.resolve_device_origin)
presents a certificate no public authority signed (self-signed or the device's own
authority). It is trusted only by the SHA-256 fingerprint the user confirmed (trust on
first use): the registry maps each origin to exactly one tls.FingerprintSet, which aiohttp
checks after the handshake instead of the CA chain and the host name. The registry is
filled from the stored pins (set_pins replaces the whole map); shelly looks the pin up for
every request and every OTA WebSocket.

aiohttp keys pooled connections by the ssl object itself (identity, not value), so the
registry hands out the same FingerprintSet instance for an origin as long as its pin stays
the same; a new pin is a new object, so no connection made under the old pin is reused.

read_certificate opens an unverified TLS connection only to read the certificate the
device presents (nothing is sent), for the user to review before trusting it. Issuer and
validity come from a small DER reader written here: it reads a bounded input along the
fixed path of an X.509 certificate and gives None for any field it cannot read; it never
raises on malformed input. This module sits below shelly.py and never imports it.
"""

import asyncio
import contextlib
import datetime
import hashlib
import ipaddress
import ssl
from collections.abc import Mapping
from dataclasses import dataclass

from tls import FingerprintSet

READ_TIMEOUT_S = 10  # longest wait for the TLS handshake of read_certificate
DEFAULT_PORT = 443  # port of a device's HTTPS origin
MAX_DER = 16 * 1024  # largest certificate the DER reader looks into (bytes)
MAX_TEXT = 200  # longest issuer text returned
MAX_LENGTH_BYTES = 4  # longest long-form DER length field accepted (bytes)

# Names of the attribute types shown in an issuer (other types appear as dotted OID)
ATTRIBUTE_NAMES = {
    "2.5.4.3": "CN",
    "2.5.4.6": "C",
    "2.5.4.7": "L",
    "2.5.4.8": "ST",
    "2.5.4.10": "O",
    "2.5.4.11": "OU",
}
# DER tags read here
TAG_INTEGER = 0x02
TAG_OID = 0x06
TAG_SEQUENCE = 0x30
TAG_SET = 0x31
TAG_VERSION = 0xA0  # [0] EXPLICIT version of the tbsCertificate
TAG_UTC_TIME = 0x17
TAG_GENERALIZED_TIME = 0x18
# String types of an attribute value -> codec
STRING_CODECS = {
    0x0C: "utf-8",  # UTF8String
    0x13: "ascii",  # PrintableString
    0x16: "ascii",  # IA5String
    0x14: "latin-1",  # TeletexString (read as Latin-1)
    0x1E: "utf-16-be",  # BMPString
    0x1C: "utf-32-be",  # UniversalString
}


@dataclass(frozen=True)
class CertificateInfo:
    """A certificate a device presented: its SHA-256 (of the DER form) and, when readable,
    the issuer ("CN=…, O=…") and the validity dates as "YYYY-MM-DD" (UTC)."""

    sha256: bytes
    issuer: str | None
    not_before: str | None
    not_after: str | None


# ---- Pin registry

_pins: dict[str, FingerprintSet] = {}  # origin -> the one FingerprintSet of its pin


def _key(origin: str) -> str:
    """Registry key of an origin (without a trailing slash, scheme and host in lower case)."""
    return origin.rstrip("/").lower()


def set_pins(pins: Mapping[str, bytes]) -> None:
    """Replace the whole registry with origin -> SHA-256 (32 bytes); origins missing from
    pins lose their pin. An origin whose pin stays the same keeps its FingerprintSet
    instance (its pooled connections stay usable). Raises ValueError for a digest that is
    not 32 bytes; the registry is unchanged then."""
    fresh: dict[str, FingerprintSet] = {}
    for origin, digest in pins.items():
        if len(digest) != hashlib.sha256().digest_size:
            raise ValueError("A certificate pin must be a SHA-256 digest (32 bytes)")
        key = _key(origin)
        current = _pins.get(key)
        fresh[key] = current if current is not None and current.digests == {digest} else FingerprintSet([digest])
    _pins.clear()
    _pins.update(fresh)


def pin_for(origin: str) -> FingerprintSet | None:
    """The FingerprintSet of an origin's pin, or None if the origin has none."""
    return _pins.get(_key(origin))


# ---- Certificate reader


async def read_certificate(ip: str, port: int = DEFAULT_PORT) -> CertificateInfo:
    """The certificate the device at ip:port presents in the TLS handshake.

    ip must be an IP address (no name lookup; an IPv6 address with or without brackets);
    the caller takes it from a pinned device origin. The connection is unverified and is
    closed after the handshake: nothing is sent or received. Raises ValueError for an ip
    that is no IP address, TimeoutError after READ_TIMEOUT_S, OSError (ssl.SSLError
    included) if no TLS connection comes about."""
    host = str(ipaddress.ip_address(ip.strip("[]")))
    probe = ssl.create_default_context()
    probe.check_hostname = False
    # Deliberately unverified: only reads the certificate for the user to review, sends nothing
    probe.verify_mode = ssl.CERT_NONE  # nosec B501
    _reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port, ssl=probe, server_hostname=host), READ_TIMEOUT_S
    )
    try:
        der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    finally:
        writer.close()
    if not der:
        raise ssl.SSLError("The device presented no certificate")
    return certificate_info(bytes(der))


def certificate_info(der: bytes) -> CertificateInfo:
    """CertificateInfo of a DER certificate; issuer and dates None where unreadable (also
    for input larger than MAX_DER). Never raises on malformed input."""
    issuer = not_before = not_after = None
    if len(der) <= MAX_DER:
        with contextlib.suppress(ValueError, IndexError, UnicodeError):
            issuer_tlv, validity_tlv = _issuer_and_validity(der)
            issuer = _issuer_text(der, *issuer_tlv)
            not_before, not_after = _validity(der, *validity_tlv)
    return CertificateInfo(hashlib.sha256(der).digest(), issuer, not_before, not_after)


def _tlv(data: bytes, pos: int, end: int) -> tuple[int, int, int]:
    """(tag, start of the value, end of the value) of the DER element at pos, which must
    end by end. ValueError for an element that is not valid DER or does not fit."""
    if pos + 2 > end:
        raise ValueError("truncated element")
    tag = data[pos]
    if tag & 0x1F == 0x1F:
        raise ValueError("high tag numbers are not used in certificates")
    first = data[pos + 1]
    pos += 2
    if first < 0x80:
        length = first
    else:
        count = first & 0x7F
        if count == 0 or count > MAX_LENGTH_BYTES or pos + count > end:
            raise ValueError("unsupported length")
        length = int.from_bytes(data[pos : pos + count], "big")
        pos += count
    if pos + length > end:
        raise ValueError("element longer than its container")
    return tag, pos, pos + length


def _expect(data: bytes, pos: int, end: int, tag: int) -> tuple[int, int]:
    """(start, end) of the value of the element at pos, which must carry tag."""
    got, start, stop = _tlv(data, pos, end)
    if got != tag:
        raise ValueError("unexpected element")
    return start, stop


def _issuer_and_validity(der: bytes) -> tuple[tuple[int, int], tuple[int, int]]:
    """(start, end) of the issuer Name and of the Validity of a certificate: the fixed
    path Certificate -> tbsCertificate -> [version], serialNumber, signature, issuer,
    validity."""
    start, end = _expect(der, 0, len(der), TAG_SEQUENCE)  # Certificate
    pos, end = _expect(der, start, end, TAG_SEQUENCE)  # tbsCertificate
    tag, _start, stop = _tlv(der, pos, end)
    if tag == TAG_VERSION:
        pos = stop
    pos = _expect(der, pos, end, TAG_INTEGER)[1]  # serialNumber
    pos = _expect(der, pos, end, TAG_SEQUENCE)[1]  # signature AlgorithmIdentifier
    issuer = _expect(der, pos, end, TAG_SEQUENCE)
    validity = _expect(der, issuer[1], end, TAG_SEQUENCE)
    return issuer, validity


def _issuer_text(der: bytes, start: int, end: int) -> str | None:
    """Issuer as "CN=…, O=…" in certificate order; None if it has no readable attribute."""
    parts: list[str] = []
    pos = start
    while pos < end:
        set_start, set_end = _expect(der, pos, end, TAG_SET)  # RelativeDistinguishedName
        inner = set_start
        while inner < set_end:
            attr_start, attr_end = _expect(der, inner, set_end, TAG_SEQUENCE)  # AttributeTypeAndValue
            oid_start, oid_end = _expect(der, attr_start, attr_end, TAG_OID)
            tag, value_start, value_end = _tlv(der, oid_end, attr_end)
            codec = STRING_CODECS.get(tag)
            if codec is not None:
                oid = _oid_text(der[oid_start:oid_end])
                value = _printable(der[value_start:value_end].decode(codec))
                parts.append(f"{ATTRIBUTE_NAMES.get(oid, oid)}={value}")
            inner = attr_end
        pos = set_end
    text = ", ".join(parts)
    return text[:MAX_TEXT] or None


def _oid_text(raw: bytes) -> str:
    """Dotted form of a DER object identifier."""
    if not raw or raw[-1] & 0x80:
        raise ValueError("invalid object identifier")
    numbers: list[int] = []
    value = 0
    for byte in raw:
        value = (value << 7) | (byte & 0x7F)
        if value.bit_length() > 64:
            raise ValueError("object identifier arc too large")
        if not byte & 0x80:
            numbers.append(value)
            value = 0
    first = numbers[0]
    head = [min(first // 40, 2), first - 40 * min(first // 40, 2)]
    return ".".join(str(n) for n in head + numbers[1:])


def _printable(text: str) -> str:
    """text without control characters (a certificate field is device-controlled)."""
    return "".join(char for char in text if char.isprintable())


def _validity(der: bytes, start: int, end: int) -> tuple[str | None, str | None]:
    """(notBefore, notAfter) of a Validity as "YYYY-MM-DD"; a time that cannot be read is None."""
    first = _tlv(der, start, end)
    second = _tlv(der, first[2], end)
    return _date(der, *first), _date(der, *second)


def _date(der: bytes, tag: int, start: int, end: int) -> str | None:
    """Date of a UTCTime (YYMMDD…, years 50-99 are 19xx) or GeneralizedTime (YYYYMMDD…)."""
    text = der[start:end].decode("ascii")
    if tag == TAG_UTC_TIME and len(text) >= 6 and text[:6].isdigit():
        year = int(text[:2])
        year += 1900 if year >= 50 else 2000
        month, day = int(text[2:4]), int(text[4:6])
    elif tag == TAG_GENERALIZED_TIME and len(text) >= 8 and text[:8].isdigit():
        year, month, day = int(text[:4]), int(text[4:6]), int(text[6:8])
    else:
        return None
    try:
        return datetime.date(year, month, day).isoformat()
    except ValueError:
        return None
