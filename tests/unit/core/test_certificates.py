import hashlib
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import ExtendedKeyUsageOID

from reportr.core.opcua.certificates import (
    ClientCertificate,
    certificate_fingerprint,
    create_client_certificate,
)
from reportr.core.opcua.client import DEFAULT_APPLICATION_URI, certificate_application_uri


def test_creates_opc_ua_client_certificate_and_key(tmp_path):
    created = create_client_certificate(tmp_path / "pki", hostname="ops-pc-7")

    assert isinstance(created, ClientCertificate)
    cert = x509.load_der_x509_certificate(created.certificate.read_bytes())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.UniformResourceIdentifier) == [DEFAULT_APPLICATION_URI]
    assert san.get_values_for_type(x509.DNSName) == ["ops-pc-7"]
    usage = cert.extensions.get_extension_for_class(x509.KeyUsage).value
    assert usage.digital_signature and usage.key_encipherment and usage.data_encipherment
    assert usage.content_commitment and not usage.key_cert_sign
    assert ExtendedKeyUsageOID.CLIENT_AUTH in cert.extensions.get_extension_for_class(
        x509.ExtendedKeyUsage
    ).value
    assert cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    lifetime = cert.not_valid_after_utc - cert.not_valid_before_utc
    assert timedelta(days=729) < lifetime < timedelta(days=731)
    assert cert.not_valid_before_utc <= datetime.now(timezone.utc)


def test_private_key_matches_certificate_and_is_protected(tmp_path):
    created = create_client_certificate(tmp_path)

    key = serialization.load_pem_private_key(created.private_key.read_bytes(), password=None)
    cert = x509.load_der_x509_certificate(created.certificate.read_bytes())
    assert key.public_key().public_numbers() == cert.public_key().public_numbers()
    assert key.key_size == 2048
    if sys.platform != "win32":
        assert os.stat(created.private_key).st_mode & 0o777 == 0o600


def test_fingerprint_is_colon_separated_sha1_of_der(tmp_path):
    created = create_client_certificate(tmp_path)

    expected = hashlib.sha1(created.certificate.read_bytes()).hexdigest().upper()
    assert created.fingerprint == certificate_fingerprint(created.certificate)
    assert created.fingerprint.replace(":", "") == expected
    assert len(created.fingerprint.split(":")) == 20


def test_existing_certificate_is_never_overwritten(tmp_path):
    first = create_client_certificate(tmp_path)

    with pytest.raises(FileExistsError):
        create_client_certificate(tmp_path)
    assert certificate_fingerprint(first.certificate) == first.fingerprint


def test_client_uses_the_generated_certificate_uri(tmp_path):
    created = create_client_certificate(tmp_path, application_uri="urn:plant:hmi-2")

    assert certificate_application_uri(created.certificate) == "urn:plant:hmi-2"
