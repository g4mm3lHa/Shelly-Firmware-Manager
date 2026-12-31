"""HTTPS certificate the app makes for a Shelly: a new key and a self-signed certificate.

The only module that uses the package cryptography. create makes, per call, an EC P-256
key (prime256v1) and a self-signed X.509 v3 certificate for the IP address of the device:
subject = issuer = CN "Shelly <model>", subject alternative name = the IP address
(IPv4 or IPv6), valid from 5 minutes ago until the same day and time 10 years later
(years_later), a random serial number,
signature ECDSA with SHA-256, BasicConstraints CA=false (critical), KeyUsage
digitalSignature and keyAgreement (critical), ExtendedKeyUsage serverAuth.

The private key exists only in memory: it is returned once as PEM (PKCS#8, unencrypted –
what the Shelly stores) for the upload and is never written, logged or shown; the object
that carries it leaves it out of its repr. The caller drops it right after the upload.

cryptography is imported by the first call of create, not with this module: it takes
several megabytes of memory that an app which never makes a certificate does not need.
"""

import datetime
import hashlib
import ipaddress
import re
from dataclasses import dataclass, field

VALID_YEARS = 10  # validity of a certificate made here: until the same day and time this many years later
BACKDATE = datetime.timedelta(minutes=5)  # start of the validity before now (clock difference of the Shelly)
CN_PREFIX = "Shelly"  # common name of the certificate: "Shelly <model>", or this alone without a model
MODEL_MAX = 48  # characters of the model kept in the common name (a common name has at most 64)
MODEL_DROP_RE = re.compile(r"[^A-Za-z0-9 ._()+-]")  # characters of a model left out of the common name


@dataclass(frozen=True)
class NewCertificate:
    """A key and certificate made by create: the certificate and the private key as PEM,
    the SHA-256 of the certificate in DER form (the value the app pins) and the validity
    as "YYYY-MM-DD" (UTC). The key is left out of the repr."""

    cert_pem: str
    key_pem: str = field(repr=False)
    sha256: bytes
    not_before: str
    not_after: str


def common_name(model: object) -> str:
    """CN of the certificate: "Shelly <model>" with the model cleaned (letters, digits,
    space and . _ ( ) + - only) and capped at MODEL_MAX characters; "Shelly" without a
    usable model."""
    text = MODEL_DROP_RE.sub("", model if isinstance(model, str) else "").strip()[:MODEL_MAX].strip()
    return f"{CN_PREFIX} {text}" if text else CN_PREFIX


def years_later(moment: datetime.datetime, years: int) -> datetime.datetime:
    """moment on the same day and time years later; 29 February becomes 28 February in a
    year without it."""
    try:
        return moment.replace(year=moment.year + years)
    except ValueError:  # 29 February in a year without it
        return moment.replace(year=moment.year + years, day=28)


def create(ip: str, model: object = None, now: datetime.datetime | None = None) -> NewCertificate:
    """A new EC P-256 key and a self-signed certificate for the device at ip (an IPv4 or
    IPv6 address, with or without brackets; ValueError otherwise). model: the model of the
    device entry for the common name (see common_name). now: the time of the validity
    start (default: now, UTC): valid from BACKDATE before it until the same day and time
    VALID_YEARS later (years_later). The first call loads the package cryptography (see the
    module text), which takes a moment: call it outside the event loop."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    address = ipaddress.ip_address(ip.strip("[]"))
    moment = (now or datetime.datetime.now(datetime.UTC)).astimezone(datetime.UTC)
    start = moment - BACKDATE
    end = years_later(moment, VALID_YEARS)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name(model))])
    usage = x509.KeyUsage(
        digital_signature=True, content_commitment=False, key_encipherment=False, data_encipherment=False,
        key_agreement=True, key_cert_sign=False, crl_sign=False, encipher_only=False, decipher_only=False,
    )  # fmt: skip
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(end)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(usage, critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(address)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    der = certificate.public_bytes(serialization.Encoding.DER)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode("ascii")
    return NewCertificate(
        cert_pem=certificate.public_bytes(serialization.Encoding.PEM).decode("ascii"),
        key_pem=key_pem,
        sha256=hashlib.sha256(der).digest(),
        not_before=start.date().isoformat(),
        not_after=end.date().isoformat(),
    )
