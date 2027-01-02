from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from app.services import turnstile


def _settings(monkeypatch, site: str, secret: str) -> None:
    monkeypatch.setattr(
        turnstile,
        "get_settings",
        lambda: SimpleNamespace(turnstile_site_key=site, turnstile_secret_key=secret),
    )


def _answer(monkeypatch, success: bool) -> None:
    monkeypatch.setattr(
        turnstile.httpx, "post", lambda *a, **k: httpx.Response(200, json={"success": success})
    )


@pytest.mark.parametrize("site,secret", [("", ""), ("site", ""), ("", "secret")])
def test_off_unless_both_keys_are_set(monkeypatch, site, secret):
    _settings(monkeypatch, site, secret)
    turnstile.enforce(None, None, "en")


def test_accepts_a_token_cloudflare_confirms(monkeypatch):
    _settings(monkeypatch, "site", "secret")
    _answer(monkeypatch, True)
    turnstile.enforce(None, "token", "en")


@pytest.mark.parametrize("token", [None, "", "refused"])
def test_rejects_a_missing_or_refused_token(monkeypatch, token):
    _settings(monkeypatch, "site", "secret")
    _answer(monkeypatch, False)
    with pytest.raises(HTTPException) as caught:
        turnstile.enforce(None, token, "en")
    assert caught.value.status_code == 400


def test_rejects_when_cloudflare_is_unreachable(monkeypatch):
    _settings(monkeypatch, "site", "secret")

    def boom(*args, **kwargs):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(turnstile.httpx, "post", boom)
    with pytest.raises(HTTPException):
        turnstile.enforce(None, "token", "en")
