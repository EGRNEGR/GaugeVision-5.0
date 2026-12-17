"""SEC-01 / IND-SEC-005: authentication must fail closed on a malformed GAUGEVISION_AUTH_REQUIRED.

Baseline: any value other than 1/true/yes/on (e.g. a typo "ture", "maybe", "enable") turned
authentication OFF and every request ran as the bypass admin. Only explicit
0/false/no/off may disable it.
"""
from __future__ import annotations

import pytest

from app import auth


@pytest.mark.parametrize("raw", ["1", "true", "YES", "on", " On ", "maybe", "ture", "enable", "2", ""])
def test_auth_enabled_unless_explicitly_disabled(raw, monkeypatch):
    monkeypatch.setenv("GAUGEVISION_AUTH_REQUIRED", raw)
    assert auth.is_auth_required() is True


@pytest.mark.parametrize("raw", ["0", "false", "No", "off", " OFF "])
def test_auth_disabled_only_by_explicit_falsy(raw, monkeypatch):
    monkeypatch.setenv("GAUGEVISION_AUTH_REQUIRED", raw)
    assert auth.is_auth_required() is False


@pytest.mark.asyncio
async def test_malformed_value_does_not_grant_bypass_admin(monkeypatch):
    monkeypatch.setenv("GAUGEVISION_AUTH_REQUIRED", "maybe")
    from starlette.requests import Request

    req = Request({"type": "http", "method": "GET", "path": "/api/cameras", "headers": [], "query_string": b""})
    dep = auth.require_role("operator")
    with pytest.raises(Exception) as ei:
        await dep(req)
    assert getattr(ei.value, "status_code", None) == 401
