"""SEC-01 / IND-SEC-006: the HTTPS private key is created owner-only and stays loadable."""
from __future__ import annotations

import os
import stat
import sys

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from app.cert_gen import generate_self_signed_cert


def test_key_written_and_loadable(tmp_path):
    cert, key = generate_self_signed_cert(tmp_path / "cert.pem", tmp_path / "key.pem", lan_ip="10.20.0.5")
    serialization.load_pem_private_key(key.read_bytes(), password=None)
    x509.load_pem_x509_certificate(cert.read_bytes())
    assert not (tmp_path / "key.pem.tmp").exists()
    # regenerating over an existing key works (os.replace)
    generate_self_signed_cert(tmp_path / "cert.pem", tmp_path / "key.pem", lan_ip="10.20.0.6")


@pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX permission bits")
def test_key_mode_owner_only(tmp_path):
    old = os.umask(0o022)
    try:
        _, key = generate_self_signed_cert(tmp_path / "c.pem", tmp_path / "k.pem", lan_ip="10.0.0.1")
    finally:
        os.umask(old)
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
