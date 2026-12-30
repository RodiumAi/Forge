"""Temporary mail services, asked from the platform before an account is used."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import HTTPException

from app.routers import auth as auth_mod
from app.schemas import RegisterRequest
from app.services import rodium_provisioning


def _settings(enabled: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        provisioning_enabled=enabled,
        rodium_provisioning_url="https://nest.local/api/v1/internal/provisioning/users",
        rodium_provision_token="secret",
    )


def test_asks_the_platform(monkeypatch):
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs["json"]))
        return httpx.Response(200, json={"allowed": False})

    monkeypatch.setattr(rodium_provisioning, "get_settings", _settings)
    monkeypatch.setattr(rodium_provisioning.httpx, "post", post)

    assert rodium_provisioning.email_allowed("a@yopmail.com", "signup") is False
    assert calls == [
        (
            "https://nest.local/api/v1/internal/provisioning/email-check",
            {"email": "a@yopmail.com", "purpose": "signup"},
        )
    ]


@pytest.mark.parametrize("status", [404, 500])
def test_fails_open_when_the_platform_cannot_answer(monkeypatch, status):
    monkeypatch.setattr(rodium_provisioning, "get_settings", _settings)
    monkeypatch.setattr(rodium_provisioning.httpx, "post", lambda *_a, **_k: httpx.Response(status))
    assert rodium_provisioning.email_allowed("a@yopmail.com", "signup") is True

    def down(*_a, **_k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(rodium_provisioning.httpx, "post", down)
    assert rodium_provisioning.email_allowed("a@yopmail.com", "signin") is True


def test_register_refuses_a_blocked_domain(monkeypatch):
    monkeypatch.setattr(auth_mod.rate_limit, "enforce", lambda *_a, **_k: None)
    monkeypatch.setattr(rodium_provisioning, "email_allowed", lambda _email, _purpose: False)
    request = MagicMock()
    request.headers = {"accept-language": "en"}
    db = MagicMock()

    with pytest.raises(HTTPException) as exc:
        auth_mod.register(
            body=RegisterRequest(email="jane@yopmail.com", password="Correct-horse-1", name="Ada"),
            request=request,
            db=db,
        )

    assert exc.value.status_code == 400
    db.add.assert_not_called()
