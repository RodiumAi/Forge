"""Which models a user may pick for a chat message.

Two lanes, told apart by whether Forge bills the account:

* Forge Cloud: the plan decides. A plan with ``model_selection`` lists the
  catalogue models of its tiers.
* BYOK (no Forge plan, the user's own RodiumAi key pays): the model is theirs to
  pick. A key paid by a provided credit reaches fewer models than one paid by the
  main wallet, so the list is what the gateway shows for that key, narrowed to the
  models Forge allows (active text models of its catalogue).

The server is the authority: ``can_pick_model`` gates the ``model`` field of a
message, and a slug outside the Forge catalogue is ignored in both lanes.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.crypto import decrypt_secret
from app.i18n import Locale
from app.models import ModelCatalog, User, UserSettings
from app.services.entitlements import entitlements_apply, get_entitlements
from app.services.llm import RodiumError
from app.services.rodium import fetch_accessible_model_slugs


def model_label(slug: str) -> str:
    name = slug.split("/")[-1].replace("-", " ")
    return name[:1].upper() + name[1:] if name else slug


@dataclass(frozen=True)
class ModelChoices:
    selectable: bool = False
    slugs: list[str] = field(default_factory=list)
    own_key: bool = False


def _settings_row(db: Session, user: User) -> UserSettings | None:
    return db.get(UserSettings, user.id)


def uses_own_key(db: Session, user: User) -> bool:
    """True for a BYOK account: Forge does not bill it and it has pasted a key."""
    if entitlements_apply(user):
        return False
    row = _settings_row(db, user)
    return bool(row is not None and row.rodium_api_key_encrypted)


def can_pick_model(db: Session, user: User, cached: Any) -> bool:
    """May this account choose the model of a message? ``cached`` is its plan row.

    A plan row only exists for a Forge Cloud account (``get_entitlements``), so when
    there is one the plan decides. Without one, only a BYOK account may pick.
    """
    if cached is not None:
        return bool(cached.model_selection)
    return uses_own_key(db, user)


def _own_key(db: Session, user: User) -> str | None:
    row = _settings_row(db, user)
    if row is None or not row.rodium_api_key_encrypted:
        return None
    try:
        return decrypt_secret(row.rodium_api_key_encrypted)
    except ValueError:
        return None


def _allowed_tiers(cached: Any) -> set[str] | None:
    raw = getattr(cached, "allowed_model_tiers", None)
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return {str(item) for item in parsed} if isinstance(parsed, list) else None


def _catalogue(db: Session) -> list[ModelCatalog]:
    return (
        db.query(ModelCatalog)
        .filter(ModelCatalog.status == "active", ModelCatalog.role == "text")
        .order_by(ModelCatalog.slug.asc())
        .all()
    )


async def selectable_models(db: Session, user: User, locale: Locale) -> ModelChoices:
    """The models the account may pick, or ``selectable=False`` (Auto only).

    A BYOK account whose key the gateway rejects gets Auto only. Any other
    gateway failure raises ``RodiumError`` so the caller can keep what the
    browser already shows instead of dropping the user's choice.
    """
    if entitlements_apply(user):
        cached = get_entitlements(db, user)
        if cached is None or not cached.model_selection:
            return ModelChoices()
        tiers = _allowed_tiers(cached)
        slugs = [row.slug for row in _catalogue(db) if tiers is None or row.tier in tiers]
        return ModelChoices(selectable=True, slugs=slugs)

    key = _own_key(db, user)
    if key is None:
        return ModelChoices()
    try:
        reachable = await fetch_accessible_model_slugs(key, locale)
    except RodiumError as exc:
        if exc.status_code in (401, 403):
            return ModelChoices(own_key=True)
        raise
    slugs = [row.slug for row in _catalogue(db) if row.slug in reachable]
    return ModelChoices(selectable=True, slugs=slugs, own_key=True)
