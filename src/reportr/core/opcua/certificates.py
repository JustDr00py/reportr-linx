# Vendored from OPC-AD (opcua/certificates.py); keep in sync by hand.

"""Create OPC UA client certificates and fetch server certificates.

A client certificate the device has already been told to trust must never be replaced
silently, so creation refuses to overwrite existing files.
"""

import os
import socket
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from asyncua import Client
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from reportr.core.opcua.client import DEFAULT_APPLICATION_URI, fingerprint_of, validate_endpoint

CERTIFICATE_FILE = "client_cert.der"
PRIVATE_KEY_FILE = "client_key.pem"
SERVER_CERTIFICATE_FILE = "server_cert.der"
VALIDITY_DAYS = 730
KEY_SIZE = 2048


@dataclass(frozen=True, slots=True)
class ClientCertificate:
    certificate: Path
    private_key: Path
    fingerprint: str


def certificate_fingerprint(path: str | Path) -> str:
    return fingerprint_of(Path(path).read_bytes())


def create_client_certificate(
    folder: str | Path,
    *,
    application_uri: str = DEFAULT_APPLICATION_URI,
    hostname: str | None = None,
    common_name: str = "reportr Client",
) -> ClientCertificate:
    """Create a self-signed OPC UA application certificate and private key in `folder`.

    Raises FileExistsError if either file already exists.
    """
    folder = Path(folder)
    certificate_path = folder / CERTIFICATE_FILE
    key_path = folder / PRIVATE_KEY_FILE
    for path in (certificate_path, key_path):
        if path.exists():
            raise FileExistsError(f"{path} already exists")
    folder.mkdir(parents=True, exist_ok=True)

    key = rsa.generate_private_key(public_exponent=65537, key_size=KEY_SIZE)
    name = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, common_name),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "reportr"),
    ])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now - timedelta(minutes=5) + timedelta(days=VALIDITY_DAYS))
        .add_extension(
            x509.SubjectAlternativeName([
                x509.UniformResourceIdentifier(application_uri),
                x509.DNSName(hostname or socket.gethostname()),
            ]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=True, key_encipherment=True,
                data_encipherment=True, key_agreement=False, key_cert_sign=False,
                crl_sign=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH, ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    key_bytes = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    # Exclusive create with owner-only permissions (POSIX); on Windows the per-user
    # profile folder's ACL protects it.
    descriptor = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(key_bytes)
    der = certificate.public_bytes(serialization.Encoding.DER)
    certificate_path.write_bytes(der)
    return ClientCertificate(certificate_path, key_path, fingerprint_of(der))


async def fetch_server_certificate(endpoint: str, destination: str | Path) -> str:
    """Save the server's certificate from its endpoint list (no session) and return its
    fingerprint, which the user should compare with the device before trusting it."""
    validate_endpoint(endpoint)
    endpoints = await Client(endpoint, timeout=10).connect_and_get_server_endpoints()
    der = next((item.ServerCertificate for item in endpoints if item.ServerCertificate), None)
    if not der:
        raise ValueError("The server did not provide a certificate")
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(der)
    return fingerprint_of(der)
