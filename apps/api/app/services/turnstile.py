"""Cloudflare Turnstile check for the public account forms.

Optional: with no keys configured every check passes, which is the default for a
self-hosted install. Once configured it fails closed: no token, a refused token
or an unreachable Cloudflare all reject the request.
"""

from __future__ import annotations

import logging

import httpx
from fastapi import HTTPException, Request, status

from app.config import get_settings
from app.i18n import t

VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"

log = logging.getLogger("turnstile")


def enabled() -> bool:
    settings = get_settings()
    return bool(settings.turnstile_site_key and settings.turnstile_secret_key)


def enforce(request: Request, token: str | None, locale: str) -> None:
    if not enabled():
        return
    if token and _accepted(token):
        return
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST, detail=t("captcha_failed", locale)
    )


def _accepted(token: str) -> bool:
    try:
        response = httpx.post(
            VERIFY_URL,
            data={"secret": get_settings().turnstile_secret_key, "response": token},
            timeout=8.0,
        )
        return response.json().get("success") is True
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("turnstile.unreachable: %s", type(exc).__name__)
        return False
