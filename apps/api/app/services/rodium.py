from __future__ import annotations

import hashlib
import time

import httpx

from app.config import get_settings
from app.i18n import Locale, t
from app.services.llm import RodiumError


async def verify_rodium_api_key(api_key: str, locale: Locale = "fr") -> None:
    settings = get_settings()
    url = settings.rodium_base_url.rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {api_key}"}

    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
        response = await client.get(url, headers=headers)
        if response.status_code in (401, 403):
            raise RodiumError(t("rodium_invalid_key", locale), response.status_code)
        if response.status_code >= 400:
            text = response.text[:500]
            raise RodiumError(t("rodium_error", locale), response.status_code, detail=text)


async def fetch_wallet_balance_by_api_key(api_key: str, locale: Locale = "fr") -> dict:
    """Call hidden gateway GET /v1/wallet/balance with a RodiumAi API key."""
    settings = get_settings()
    url = settings.rodium_base_url.rstrip("/") + "/wallet/balance"
    headers = {"Authorization": f"Bearer {api_key}"}

    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
        response = await client.get(url, headers=headers)
        if response.status_code in (401, 403):
            raise RodiumError(t("rodium_invalid_key", locale), response.status_code)
        if response.status_code >= 400:
            text = response.text[:500]
            raise RodiumError(t("rodium_error", locale), response.status_code, detail=text)
        data = response.json()
        if not isinstance(data, dict):
            raise RodiumError(
                t("rodium_error", locale),
                502,
                detail="invalid wallet payload",
            )
        return data


#: How long a key's model list is reused. The gateway list changes rarely, and the
#: home, the composer and the editors all ask for it on load.
_ACCESSIBLE_TTL_S = 60.0
_ACCESSIBLE_MAX_KEYS = 256
_accessible_cache: dict[str, tuple[float, frozenset[str]]] = {}


def accessible_slugs_from_payload(payload: object) -> frozenset[str]:
    """Slugs a key can call, from a gateway ``GET /v1/models`` answer.

    The list also carries models that are switched off (``rodiumai_status`` is
    ``unavailable``): they cannot serve a request, so they are left out.
    """
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return frozenset()
    slugs: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        slug = item.get("id")
        if not isinstance(slug, str) or not slug.strip():
            continue
        status = item.get("rodiumai_status")
        if isinstance(status, str) and status != "available":
            continue
        slugs.add(slug.strip())
    return frozenset(slugs)


async def fetch_accessible_model_slugs(api_key: str, locale: Locale = "fr") -> frozenset[str]:
    """Models this key can use, as the gateway lists them for it.

    A key paid by a provided credit sees fewer models than one paid by the main
    wallet, so this is the list a BYOK user may pick from (before the Forge
    catalogue narrows it). A bad key raises ``RodiumError`` with 401 or 403; any
    other failure raises it with the gateway status, or 502 on a network error.
    """
    digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    now = time.monotonic()
    hit = _accessible_cache.get(digest)
    if hit is not None and now - hit[0] < _ACCESSIBLE_TTL_S:
        return hit[1]

    settings = get_settings()
    url = settings.rodium_base_url.rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=8.0)) as client:
            response = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        raise RodiumError(t("rodium_error", locale), 502, detail=str(exc)[:200]) from exc
    if response.status_code in (401, 403):
        raise RodiumError(t("rodium_invalid_key", locale), response.status_code)
    if response.status_code >= 400:
        raise RodiumError(t("rodium_error", locale), response.status_code, detail=response.text[:500])
    try:
        slugs = accessible_slugs_from_payload(response.json())
    except ValueError as exc:
        raise RodiumError(t("rodium_error", locale), 502, detail="invalid models payload") from exc

    if len(_accessible_cache) >= _ACCESSIBLE_MAX_KEYS:
        _accessible_cache.clear()
    _accessible_cache[digest] = (now, slugs)
    return slugs
