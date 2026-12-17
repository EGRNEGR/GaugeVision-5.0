"""SEC-01: SSRF policy for RTSP / HTTP-MJPEG camera sources.

Private addresses are legitimate for cameras, so the policy cannot simply
block RFC 1918. Regressions covered here (IND-SEC-001..003):
  * well-known OT/management ports (Modbus 502, S7 102, OPC UA 4840, SMB 445 ...)
    must not be reachable through a "camera URL" (blind SSRF / port scan of PLCs);
  * the IPv6 cloud metadata address fd00:ec2::254 is blocked like 169.254.169.254;
  * an object-level allowlist (GAUGEVISION_ALLOWED_STREAM_CIDRS) can be made
    exclusive (GAUGEVISION_STREAM_CIDRS_EXCLUSIVE=1), then other private ranges
    and unresolvable names are rejected.
Legitimate camera URLs must keep working (backward compatibility).
"""
from __future__ import annotations

import pytest

from app import security

LEGIT = [
    ("rtsp", "rtsp://admin:pw@192.168.1.64:554/Streaming/Channels/101"),
    ("rtsp", "rtsp://10.20.0.11/live"),
    ("rtsp", "rtsp://10.20.0.12:8554/cam"),
    ("http_mjpeg", "http://10.0.0.7:8080/video"),
    ("http_mjpeg", "https://172.16.5.9/mjpg/video.mjpg"),
]

OT_PORTS = [
    ("rtsp", "rtsp://10.0.0.20:502/"),        # Modbus TCP
    ("rtsp", "rtsp://10.0.0.21:102/"),        # Siemens S7
    ("http_mjpeg", "http://10.0.0.22:4840/"),  # OPC UA
    ("http_mjpeg", "http://10.0.0.23:44818/"),  # EtherNet/IP
    ("http_mjpeg", "http://10.0.0.24:445/"),   # SMB
    ("rtsp", "rtsp://10.0.0.25:20000/"),      # DNP3
    ("http_mjpeg", "http://10.0.0.26:15020/"),  # own Modbus gateway port
]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("GAUGEVISION_ALLOWED_STREAM_CIDRS", "GAUGEVISION_STREAM_CIDRS_EXCLUSIVE",
              "GAUGEVISION_DENIED_STREAM_PORTS", "GAUGEVISION_ALLOW_LOOPBACK_STREAMS",
              "GAUGEVISION_ALLOW_EXTERNAL_STREAMS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(security.config, "ALLOWED_STREAM_CIDRS", "", raising=False)


@pytest.mark.parametrize("cam_type,url", LEGIT)
def test_legit_private_cameras_still_accepted(cam_type, url):
    assert security.validate_network_stream_url(cam_type, url) == url


@pytest.mark.parametrize("cam_type,url", OT_PORTS)
def test_ot_and_management_ports_rejected(cam_type, url):
    with pytest.raises(ValueError):
        security.validate_network_stream_url(cam_type, url)


def test_denied_ports_overridable(monkeypatch):
    monkeypatch.setenv("GAUGEVISION_DENIED_STREAM_PORTS", "none")
    assert security.validate_network_stream_url("rtsp", "rtsp://10.0.0.20:502/")


@pytest.mark.parametrize("url", ["http://[fd00:ec2::254]/", "http://169.254.169.254/latest/meta-data",
                                 "http://[::ffff:169.254.169.254]/"])
def test_cloud_metadata_blocked(url):
    with pytest.raises(ValueError):
        security.validate_network_stream_url("http_mjpeg", url)


def test_exclusive_allowlist(monkeypatch):
    monkeypatch.setenv("GAUGEVISION_ALLOWED_STREAM_CIDRS", "10.20.0.0/16")
    monkeypatch.setenv("GAUGEVISION_STREAM_CIDRS_EXCLUSIVE", "1")
    assert security.validate_network_stream_url("rtsp", "rtsp://10.20.0.11/live")
    with pytest.raises(ValueError):
        security.validate_network_stream_url("rtsp", "rtsp://192.168.1.64/live")
    with pytest.raises(ValueError):
        # unresolvable *.local cannot be checked against the allowlist
        security.validate_network_stream_url("rtsp", "rtsp://cam-unknown-xyz.local/live")


def test_non_exclusive_allowlist_keeps_private_lan(monkeypatch):
    monkeypatch.setenv("GAUGEVISION_ALLOWED_STREAM_CIDRS", "10.20.0.0/16")
    assert security.validate_network_stream_url("rtsp", "rtsp://192.168.1.64/live")


@pytest.mark.parametrize("cidrs", ["", "   ", " , ", "not-a-cidr, 999.999.999.999/24", "10.20.0.0/16, invalid-cidr"])
def test_exclusive_empty_or_malformed_cidrs_fail_closed(monkeypatch, cidrs):
    """ENG-NEW-01: при EXCLUSIVE=1 пустой или содержащий ошибки список НИКОГДА не откатывается к RFC 1918."""
    monkeypatch.setenv("GAUGEVISION_STREAM_CIDRS_EXCLUSIVE", "1")
    monkeypatch.setenv("GAUGEVISION_ALLOWED_STREAM_CIDRS", cidrs)
    assert security.stream_cidrs_exclusive() is True
    for url in ("rtsp://192.168.1.50:554/stream", "rtsp://10.20.0.11/live", "rtsp://cam.local/live"):
        with pytest.raises(ValueError):
            security.validate_network_stream_url("rtsp", url)


def test_exclusive_typo_flag_fails_closed(monkeypatch):
    monkeypatch.setenv("GAUGEVISION_STREAM_CIDRS_EXCLUSIVE", "ture")
    monkeypatch.setenv("GAUGEVISION_ALLOWED_STREAM_CIDRS", "")
    assert security.stream_cidrs_exclusive() is True
    with pytest.raises(ValueError):
        security.validate_network_stream_url("rtsp", "rtsp://192.168.1.50:554/stream")
