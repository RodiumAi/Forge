import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime
from urllib.parse import quote

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import (
    MEDIA_TOKEN_TTL_MINUTES,
    get_current_user,
    hash_password,
    media_token_for_user,
    token_for_user,
    verify_password,
)
from app.config import get_settings
from app.crypto import decrypt_secret
from app.db import SessionLocal, get_db
from app.i18n import resolve_locale, t
from app.models import AuthToken, OauthAccount, User, UserSettings
from app.schemas import (
    ForgeEntitlementsOut,
    ForgeModelChoice,
    ForgeModelChoicesOut,
    ForgeStatusOut,
    ForgotPasswordRequest,
    LoginRequest,
    LogoutResponse,
    MediaTokenResponse,
    OAuthCallbackRequest,
    OAuthFirebaseRequest,
    OAuthStartResponse,
    PasswordChangeRequest,
    PasswordChangeResponse,
    PlanTaskCostOut,
    RegisterRequest,
    RegistrationResponse,
    ResendVerificationRequest,
    ResetPasswordRequest,
    RodiumAccountOut,
    RodiumApiKeyOut,
    RodiumGenerateKeyResponse,
    RodiumHandoffRequest,
    RodiumSelectKeyRequest,
    RodiumSelectKeyResponse,
    RodiumWalletOut,
    SimpleOkResponse,
    TeamSeatRemoveCodeRequest,
    TeamSeatRemoveConfirmRequest,
    TokenResponse,
    UserOut,
    VerifyEmailRequest,
)
from app.services import auth_tokens, firebase_auth, mail, rate_limit, rodium_provisioning, turnstile
from app.services.rodium_generation import (
    ensure_default_api_key_id,
    ensure_rodium_access_token,
    has_generation_key,
    pick_default_api_key_id,
    select_api_key_id,
    store_oauth_tokens,
)
from app.services.rodium_oidc import (
    RodiumOidcError,
    build_authorize_url,
    create_api_key,
    create_oauth_state,
    exchange_code,
    exchange_handoff_code,
    fetch_api_keys,
    fetch_userinfo,
    fetch_wallet,
    generate_pkce,
    handoff_configured,
    parse_oauth_state,
    resolve_rodium_profile,
    revoke_token,
)
from app.services.signup_email import signup_email_problem

router = APIRouter(prefix="/auth", tags=["auth"])
logger = logging.getLogger("auth")


@router.get("/features")
def auth_features() -> dict[str, bool | str | None]:
    """Public feature flags for the login UI (no secrets).

    Opensource clones leave ``RODIUM_OIDC_CLIENT_ID`` empty (or a placeholder
    like ``EMPTY``) — the web app hides "Continue with RodiumAi" when this is
    false, instead of showing a dead button until the first 503.
    """
    settings = get_settings()
    return {
        "rodium_oidc": settings.rodium_oidc_configured,
        "rodium_handoff": handoff_configured(),
        # Public key: the web app draws the widget only when this is set.
        "turnstile_site_key": settings.turnstile_site_key if turnstile.enabled() else None,
        "firebase": bool(
            settings.firebase_project_id and settings.firebase_client_email and settings.firebase_private_key
        ),
    }


def _picture_from_userinfo(info: dict) -> str | None:
    raw = info.get("picture") or info.get("avatarUrl") or info.get("avatar_url")
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value:
        return None
    if value.startswith(("http://", "https://")):
        return value
    if value.startswith("/"):
        origin = get_settings().rodium_user_app_url.rstrip("/")
        return f"{origin}{value}"
    return value


def _user_out(user: User, payment_country_iso: str | None = None) -> UserOut:
    return UserOut(
        id=user.id,
        email=user.email,
        name=user.name,
        avatar_url=user.avatar_url,
        rodium_linked=bool(user.rodium_sub),
        rodium_sub=user.rodium_sub,
        email_verified=user.email_verified_at is not None,
        has_password=bool(user.password_hash),
        created_at=user.created_at,
        payment_country_iso=payment_country_iso,
    )


def _get_or_create_settings(db: Session, user: User) -> UserSettings:
    row = db.get(UserSettings, user.id)
    if row is None:
        from app.services.plan_models import plan_default_model

        row = UserSettings(user_id=user.id, default_model=plan_default_model(db, user))
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def _store_oauth_tokens(row: UserSettings, tokens: dict) -> None:
    store_oauth_tokens(row, tokens)


async def _ensure_rodium_access_token(db: Session, user: User) -> str:
    row = _get_or_create_settings(db, user)
    return await ensure_rodium_access_token(db, user, row)


def _wallet_out(raw: dict | None) -> RodiumWalletOut | None:
    if not raw:
        return None
    provided_total = raw.get("providedTotalRodi") or raw.get("provided_total_rodi")
    if not provided_total:
        credits = raw.get("providedCredits") or raw.get("provided_credits")
        if isinstance(credits, list):
            try:
                total = sum(
                    float(c.get("remainingRodi") or c.get("amountRodi") or c.get("balance") or 0)
                    for c in credits
                    if isinstance(c, dict)
                )
                provided_total = str(total)
            except Exception:
                provided_total = None
    balance = raw.get("balanceRodi")
    if balance in (None, ""):
        balance = raw.get("balance_rodi")
    if balance in (None, ""):
        balance = raw.get("rodi")
    return RodiumWalletOut(
        balance_rodi=None if balance in (None, "") else str(balance),
        reserved_rodi=str(raw.get("reservedRodi") or raw.get("reserved_rodi") or "") or None,
        provided_total_rodi=str(provided_total) if provided_total not in (None, "") else None,
        raw=raw,
    )


def _pick_default_api_key_id(keys: list, preferred: str | None = None) -> str | None:
    return pick_default_api_key_id(keys, preferred)


async def _ensure_default_generation_key(
    db: Session,
    user: User,
    row: UserSettings,
    keys: list | None = None,
) -> bool:
    return await ensure_default_api_key_id(db, user, row, keys)


async def _hydrate_rodium_account_cache(user_id: uuid.UUID, access_token: str) -> None:
    """Fetch Nest keys/wallet after login JWT is already returned to the browser.

    New accounts often have zero keys: Nest mints ``Default · Forge`` on the
    first list *or* via the trusted create endpoint when ``autoGenerateApiKey``
    is on. We create here so the first dashboard paint already has a selection.
    """
    try:
        keys = await fetch_api_keys(access_token)
        if not isinstance(keys, list):
            keys = []
        if not keys:
            try:
                await create_api_key(access_token, name="Default · Forge")
                keys = await fetch_api_keys(access_token)
                if not isinstance(keys, list):
                    keys = []
            except Exception:
                logger.warning(
                    "rodium.callback.hydrate_create_key_failed",
                    extra={"user_id": str(user_id)},
                    exc_info=True,
                )
        wallet = await fetch_wallet(access_token)
    except Exception:
        logger.warning(
            "rodium.callback.hydrate_nest_failed",
            extra={"user_id": str(user_id)},
            exc_info=True,
        )
        return

    try:
        with SessionLocal() as db:
            user = db.get(User, user_id)
            if user is None:
                return
            row = _get_or_create_settings(db, user)
            row.rodium_api_keys_json = json.dumps(keys)
            if isinstance(wallet, dict):
                row.rodium_wallet_json = json.dumps(wallet)
            if not row.rodium_api_key_hint:
                row.rodium_api_key_hint = "RodiumAi account"
            db.commit()
            await _ensure_default_generation_key(db, user, row, keys)
    except Exception:
        logger.warning(
            "rodium.callback.hydrate_db_failed",
            extra={"user_id": str(user_id)},
            exc_info=True,
        )


def _api_keys_out(items: list) -> list[RodiumApiKeyOut]:
    out: list[RodiumApiKeyOut] = []
    for item in items:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        out.append(
            RodiumApiKeyOut(
                id=str(item["id"]),
                name=str(item.get("name") or "API key"),
                prefix=item.get("prefix"),
                last4=item.get("last4"),
                billing_source=item.get("billingSource") or item.get("billing_source"),
                is_active=bool(item.get("isActive", item.get("is_active", True))),
            )
        )
    return out


@router.get("/rodium/start", response_model=OAuthStartResponse)
def rodium_oauth_start(request: Request) -> OAuthStartResponse:
    """Begin "Continue with RodiumAi".

    `state_binding` is a one-time secret the browser generated and kept in
    `sessionStorage`; only its hash reaches us. The callback must present the
    original, which is what ties the flow to the browser that started it.

    Optional `prompt` (e.g. `login`) is forwarded to the issuer so leftover
    RodiumAi cookies cannot silently approve the wrong identity.
    """
    locale = resolve_locale(request)
    settings = get_settings()
    if not settings.rodium_oidc_configured:
        raise HTTPException(status_code=503, detail=t("rodium_oauth_not_configured", locale))
    binding = (request.query_params.get("state_binding") or "").strip() or None
    if binding is None:
        # No binding means no login-CSRF protection, and the opt-out was the
        # attack. Refuse rather than mint an unbound state.
        raise HTTPException(status_code=400, detail=t("rodium_oauth_binding_required", locale))
    prompt = (request.query_params.get("prompt") or "").strip() or None
    try:
        verifier, challenge = generate_pkce()
        state = create_oauth_state(verifier, binding)
        url = build_authorize_url(state=state, code_challenge=challenge, prompt=prompt)
    except RodiumOidcError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return OAuthStartResponse(authorize_url=url)


@router.post("/rodium/callback", response_model=TokenResponse)
async def rodium_oauth_callback(
    body: OAuthCallbackRequest,
    request: Request,
    background_tasks: BackgroundTasks,
) -> TokenResponse:
    """Complete RodiumAi OIDC without pinning a DB connection during Nest I/O.

    Nest token/profile can take several seconds. Holding ``Depends(get_db)``
    across those awaits can exhaust the Forge pool under concurrent logins; we
    only open a session after the issuer round-trips succeed.
    """
    locale = resolve_locale(request)
    rate_limit.enforce(request, "oauth-rodium-callback", limit=20, window_seconds=900)
    # Critical path only: code exchange + profile (id_token preferred over
    # /userinfo). Keys/wallet hydrate in background so a slow Nest/ALB cut
    # never surfaces as "Network request failed".
    try:
        verifier = parse_oauth_state(body.state, body.state_binding)
        tokens = await exchange_code(code=body.code, code_verifier=verifier)
        info = await resolve_rodium_profile(tokens)
    except RodiumOidcError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return _complete_rodium_sign_in(
        tokens=tokens,
        info=info,
        locale=locale,
        background_tasks=background_tasks,
    )


@router.post("/rodium/handoff", response_model=TokenResponse)
async def rodium_session_handoff(
    body: RodiumHandoffRequest,
    request: Request,
    background_tasks: BackgroundTasks,
) -> TokenResponse:
    """Finish "Open Forge" from the RodiumAi dashboard without a second sign-in.

    The dashboard hands this tab a one-time code (URL fragment, 60 s) bound to
    a secret the tab generated. We redeem both server-side with our OAuth
    client secret and get the same token set as the authorization-code flow,
    so the rest is the regular sign-in.
    """
    locale = resolve_locale(request)
    rate_limit.enforce(request, "oauth-rodium-handoff", limit=20, window_seconds=900)
    if not handoff_configured():
        raise HTTPException(status_code=503, detail=t("rodium_oauth_not_configured", locale))
    try:
        tokens = await exchange_handoff_code(body.code, body.binding)
        info = await resolve_rodium_profile(tokens)
    except RodiumOidcError as exc:
        logger.info("rodium.handoff.rejected status=%s", exc.status_code)
        raise HTTPException(status_code=400, detail=t("rodium_handoff_invalid", locale)) from exc

    return _complete_rodium_sign_in(
        tokens=tokens,
        info=info,
        locale=locale,
        background_tasks=background_tasks,
    )


def _complete_rodium_sign_in(
    *,
    tokens: dict,
    info: dict,
    locale: str,
    background_tasks: BackgroundTasks,
) -> TokenResponse:
    """Link or create the Forge user for a verified RodiumAi identity."""
    access = tokens["access_token"]
    if info.get("email_verified") is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=t("email_not_verified", locale),
        )

    sub = str(info["sub"])
    email = str(info.get("email") or f"{sub}@rodium.local").lower()
    name = info.get("name")
    picture = _picture_from_userinfo(info)

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.rodium_sub == sub).first()
        if user is None:
            # Adopt a local account with the same address — but only once that
            # address is proven here too. Without the check, registering locally
            # with someone else's address (unverified) and waiting for them to
            # open Forge from their RodiumAi dashboard would hand the attacker
            # their identity, their OAuth tokens and their RODI balance.
            candidate = db.query(User).filter(User.email == email).first()
            if candidate is not None and candidate.email_verified_at is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=t("account_needs_password_login", locale),
                )
            user = candidate
        if user is None:
            user = User(
                email=email,
                password_hash=None,
                rodium_sub=sub,
                name=name,
                avatar_url=picture,
                # Reaching us through the RodiumAi issuer proves the address.
                email_verified_at=datetime.now(UTC),
            )
            db.add(user)
            db.flush()
            db.add(UserSettings(user_id=user.id, default_model=get_settings().effective_default_model))
        else:
            user.rodium_sub = sub
            user.email = email
            if user.email_verified_at is None:
                user.email_verified_at = datetime.now(UTC)
            if name:
                user.name = name
            if picture:
                user.avatar_url = picture

        db.commit()
        db.refresh(user)

        settings_row = _get_or_create_settings(db, user)
        _store_oauth_tokens(settings_row, tokens)
        if not settings_row.rodium_api_key_hint:
            settings_row.rodium_api_key_hint = "RodiumAi account"
        db.commit()

        user_id = user.id
        access_token = token_for_user(user, locale=locale)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    background_tasks.add_task(_hydrate_rodium_account_cache, user_id, access)

    return TokenResponse(access_token=access_token, email_verified=True)


def _wallet_from_gateway(user: User) -> dict | None:
    """RODI from FastAPI when the OAuth wallet call does not answer.

    The same internal balance the sidebar already uses. It carries the wallet
    figure next to the weekly FRODI.
    """
    settings = get_settings()
    if not user.rodium_sub or not settings.provisioning_enabled:
        return None
    base = settings.rodium_gateway_internal_url.strip().rstrip("/")
    token = settings.rodium_provision_token.strip()
    if not base or not token:
        return None
    try:
        response = httpx.get(
            f"{base}/internal/forge/balance",
            params={"uid": user.rodium_sub},
            headers={"X-Internal-Token": token},
            timeout=4.0,
        )
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    body = response.json()
    if not isinstance(body, dict) or body.get("rodi") is None:
        return None
    return {"balanceRodi": str(body.get("rodi"))}


@router.get("/rodium/account", response_model=RodiumAccountOut)
async def rodium_account(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RodiumAccountOut:
    if not user.rodium_sub:
        return RodiumAccountOut(linked=False, can_generate_key=False)
    locale = resolve_locale(request)
    row = _get_or_create_settings(db, user)
    # Prefer DB cache so navbar/profile never wait on Nest latency.
    keys: list = []
    wallet: dict = {}
    if row.rodium_api_keys_json:
        try:
            parsed_keys = json.loads(row.rodium_api_keys_json)
            if isinstance(parsed_keys, list):
                keys = parsed_keys
        except Exception:
            keys = []
    if row.rodium_wallet_json:
        try:
            parsed_wallet = json.loads(row.rodium_wallet_json)
            if isinstance(parsed_wallet, dict):
                wallet = parsed_wallet
        except Exception:
            wallet = {}

    # fresh=1: longer timeout after billing events (chat/generation) so the UI
    # does not stick on the login-time balance.
    fresh = (request.query_params.get("fresh") or "").lower() in ("1", "true", "yes")
    timeout_s = 8.0 if fresh else 2.5
    live_ok = False

    try:
        async with asyncio.timeout(timeout_s):
            access = await _ensure_rodium_access_token(db, user)
            live_keys = await fetch_api_keys(access)
            live_wallet = await fetch_wallet(access)
            keys = live_keys if isinstance(live_keys, list) else keys
            wallet = live_wallet if isinstance(live_wallet, dict) else wallet
            row.rodium_api_keys_json = json.dumps(keys)
            row.rodium_wallet_json = json.dumps(wallet)
            db.commit()
            live_ok = True
    except Exception:
        # Tokens missing after logout, or Nest blip — try a trusted reissue
        # before falling back to the stale DB cache.
        try:
            access = await _reissue_rodium_tokens(db, user)
            if access:
                async with asyncio.timeout(timeout_s):
                    live_keys = await fetch_api_keys(access)
                    live_wallet = await fetch_wallet(access)
                    keys = live_keys if isinstance(live_keys, list) else keys
                    wallet = live_wallet if isinstance(live_wallet, dict) else wallet
                    row.rodium_api_keys_json = json.dumps(keys)
                    row.rodium_wallet_json = json.dumps(wallet)
                    db.commit()
                    live_ok = True
        except Exception:
            pass

    if not live_ok and fresh and not wallet:
        # Last resort: pasted API key path (manual key users).
        try:
            from app.services.rodium import fetch_wallet_balance_by_api_key

            if row.rodium_api_key_encrypted:
                api_key = decrypt_secret(row.rodium_api_key_encrypted)
                live_wallet = await fetch_wallet_balance_by_api_key(api_key, locale)
                if isinstance(live_wallet, dict):
                    wallet = live_wallet
                    row.rodium_wallet_json = json.dumps(wallet)
                    db.commit()
        except Exception:
            pass

    if live_ok:
        if not keys:
            try:
                access = await _ensure_rodium_access_token(db, user)
                await create_api_key(access, name="Default · Forge")
                live_keys = await fetch_api_keys(access)
                if isinstance(live_keys, list):
                    keys = live_keys
                    row.rodium_api_keys_json = json.dumps(keys)
                    db.commit()
            except Exception:
                pass
        if keys:
            await _ensure_default_generation_key(db, user, row, keys if isinstance(keys, list) else [])
    elif not has_generation_key(user, row) and keys:
        await _ensure_default_generation_key(db, user, row, keys if isinstance(keys, list) else [])

    if not (
        isinstance(wallet, dict)
        and (wallet.get("balanceRodi") not in (None, "") or wallet.get("balance_rodi") not in (None, ""))
    ):
        gateway_wallet = _wallet_from_gateway(user)
        if gateway_wallet:
            wallet = {**(wallet if isinstance(wallet, dict) else {}), **gateway_wallet}
            row.rodium_wallet_json = json.dumps(wallet)
            db.commit()

    return RodiumAccountOut(
        linked=True,
        rodium_sub=user.rodium_sub,
        email=user.email,
        name=user.name,
        avatar_url=user.avatar_url,
        wallet=_wallet_out(wallet if isinstance(wallet, dict) else None),
        api_keys=_api_keys_out(keys if isinstance(keys, list) else []),
        selected_api_key_id=row.selected_rodium_api_key_id,
        has_generation_key=has_generation_key(user, row),
        generation_key_hint=row.rodium_api_key_hint,
        can_generate_key=rodium_provisioning.enabled(),
    )


@router.post("/rodium/ensure-generation-key", response_model=RodiumSelectKeyResponse)
async def rodium_ensure_generation_key(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RodiumSelectKeyResponse:
    """Pick (or mint) the first active account key when none is selected yet."""
    locale = resolve_locale(request)
    if not user.rodium_sub:
        raise HTTPException(status_code=400, detail=t("rodium_oauth_required", locale))
    row = _get_or_create_settings(db, user)
    if has_generation_key(user, row):
        return RodiumSelectKeyResponse(
            ok=True,
            selected_api_key_id=row.selected_rodium_api_key_id or "",
            has_generation_key=True,
            generation_key_hint=row.rodium_api_key_hint,
        )
    keys: list = []
    try:
        access = await _ensure_rodium_access_token(db, user)
        live_keys = await fetch_api_keys(access)
        if isinstance(live_keys, list):
            keys = live_keys
        if not keys:
            # Silent SSO path: Nest list is empty until we ask the trusted
            # client to mint Default · Forge.
            await create_api_key(access, name="Default · Forge")
            live_keys = await fetch_api_keys(access)
            if isinstance(live_keys, list):
                keys = live_keys
        row.rodium_api_keys_json = json.dumps(keys)
        db.commit()
    except HTTPException:
        raise
    except RodiumOidcError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "Failed to list API keys") from exc
    ok = await _ensure_default_generation_key(db, user, row, keys)
    if not ok:
        raise HTTPException(status_code=400, detail=t("rodium_key_required", locale))
    db.refresh(row)
    return RodiumSelectKeyResponse(
        ok=True,
        selected_api_key_id=row.selected_rodium_api_key_id or "",
        has_generation_key=True,
        generation_key_hint=row.rodium_api_key_hint,
    )


@router.post("/rodium/generate-key", response_model=RodiumGenerateKeyResponse)
async def rodium_generate_key(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RodiumGenerateKeyResponse:
    """Mint (or reuse) a RodiumAi API key and select it for generation.

    Official instance only (`RODIUM_PROVISION_TOKEN`). Opensource clones paste
    a key manually instead.
    """
    locale = resolve_locale(request)
    if not rodium_provisioning.enabled():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=t("rodium_generate_key_unavailable", locale),
        )
    if not user.rodium_sub:
        raise HTTPException(status_code=400, detail=t("rodium_oauth_required", locale))

    row = _get_or_create_settings(db, user)
    try:
        access = await _ensure_rodium_access_token(db, user)
        created = await create_api_key(access)
        key_id = str(created["id"])
        live_keys = await fetch_api_keys(access)
        if isinstance(live_keys, list):
            row.rodium_api_keys_json = json.dumps(live_keys)
            db.commit()
        else:
            live_keys = [created]
            row.rodium_api_keys_json = json.dumps(live_keys)
            db.commit()
        hint = await select_api_key_id(db, user, row, key_id)
    except RodiumOidcError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "Failed to generate API key") from exc

    db.refresh(row)
    keys_raw: list = []
    if row.rodium_api_keys_json:
        try:
            parsed = json.loads(row.rodium_api_keys_json)
            if isinstance(parsed, list):
                keys_raw = parsed
        except Exception:
            keys_raw = []

    return RodiumGenerateKeyResponse(
        ok=True,
        selected_api_key_id=row.selected_rodium_api_key_id or key_id,
        has_generation_key=True,
        generation_key_hint=hint or row.rodium_api_key_hint,
        api_keys=_api_keys_out(keys_raw),
        can_generate_key=True,
    )


@router.post("/rodium/select-key", response_model=RodiumSelectKeyResponse)
async def rodium_select_key(
    body: RodiumSelectKeyRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RodiumSelectKeyResponse:
    """Pick a RodiumAi account key by id (playground model — no plaintext secret)."""
    locale = resolve_locale(request)
    if not user.rodium_sub:
        raise HTTPException(status_code=400, detail=t("rodium_oauth_required", locale))
    row = _get_or_create_settings(db, user)
    try:
        hint = await select_api_key_id(db, user, row, body.api_key_id)
    except RodiumOidcError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "Failed to select API key") from exc

    db.refresh(row)
    return RodiumSelectKeyResponse(
        ok=True,
        selected_api_key_id=row.selected_rodium_api_key_id or body.api_key_id,
        has_generation_key=True,
        generation_key_hint=hint or row.rodium_api_key_hint,
    )


async def _link_rodium_account(db: Session, user: User) -> str | None:
    """Create the RodiumAi account behind a native Forge account.

    Called only where the address is proven — a consumed verification link, or
    a provider that verified it. Never at sign-up: at that point the address is
    just a claim.

    On success we store the tokens exactly as the OIDC callback does, so from
    here on the account is indistinguishable from a linked one: key picker,
    wallet balance and refresh all work.

    Returns the access token so the caller can hydrate keys and wallet in the
    background, or None when nothing was linked.
    """
    if user.rodium_sub or not rodium_provisioning.enabled():
        return None
    try:
        result = await rodium_provisioning.provision(
            email=user.email, full_name=user.name, avatar_url=user.avatar_url
        )
    except rodium_provisioning.ProvisionConflict:
        # Unexpected after Nest adopts verified emails. Keep as a soft fallback
        # so a stale 409 never breaks email verification / login.
        logger.warning("rodium.provision.exists email=%s", user.email)
        return None
    if result is None:
        return None

    user.rodium_sub = result.user_id
    user.rodium_provisioned_at = datetime.now(UTC)
    row = _get_or_create_settings(db, user)
    _store_oauth_tokens(row, result.tokens)
    if not row.rodium_api_key_hint:
        row.rodium_api_key_hint = "RodiumAi account"
    db.commit()
    return str(result.tokens.get("access_token") or "") or None


async def _reissue_rodium_tokens(db: Session, user: User) -> str | None:
    """Restore OAuth tokens for an already-linked account after Forge logout.

    Logout clears refresh tokens but keeps `rodium_sub`. Google/email login
    proves the address again; Nest re-mints tokens only when `userId` matches.
    """
    if not user.rodium_sub or not rodium_provisioning.enabled():
        return None
    row = _get_or_create_settings(db, user)
    if row.rodium_refresh_token_encrypted:
        return None
    result = await rodium_provisioning.reissue_tokens(email=user.email, user_id=str(user.rodium_sub))
    if result is None:
        return None
    _store_oauth_tokens(row, result.tokens)
    if not row.rodium_api_key_hint:
        row.rodium_api_key_hint = "RodiumAi account"
    db.commit()
    return str(result.tokens.get("access_token") or "") or None


async def _retry_link_rodium_account(user_id: uuid.UUID) -> None:
    """Second chance when Nest was briefly unreachable during verify/login."""
    try:
        with SessionLocal() as db:
            user = db.get(User, user_id)
            if user is None or user.rodium_sub:
                return
            access = await _link_rodium_account(db, user)
            if access:
                await _hydrate_rodium_account_cache(user_id, access)
            else:
                logger.warning(
                    "rodium.provision.retry_still_unlinked",
                    extra={"user_id": str(user_id), "email": getattr(user, "email", None)},
                )
    except Exception:
        logger.warning(
            "rodium.provision.retry_failed",
            extra={"user_id": str(user_id)},
            exc_info=True,
        )


async def _ensure_rodium_tokens_after_login(
    db: Session, user: User, background_tasks: BackgroundTasks
) -> None:
    """Provision or reissue RodiumAi tokens, then hydrate wallet/keys off-request."""
    access = await _link_rodium_account(db, user)
    db.refresh(user)
    if not access:
        access = await _reissue_rodium_tokens(db, user)
        db.refresh(user)
    if access:
        background_tasks.add_task(_hydrate_rodium_account_cache, user.id, access)
    elif not user.rodium_sub and rodium_provisioning.enabled():
        # Failures are still non-fatal for Forge login, but retry once off the
        # request so a blip on Nest does not leave the account permanently unlinked.
        background_tasks.add_task(_retry_link_rodium_account, user.id)


def _send_verification_email(db: Session, user: User, locale: str) -> None:
    """Issue a fresh verification link and mail it.

    Any outstanding link is burned first, so "resend" leaves exactly one
    working link rather than a growing set of them.
    """
    auth_tokens.invalidate_outstanding(db, user.id, AuthToken.KIND_EMAIL_VERIFY)
    raw = auth_tokens.issue_email_verify(db, user.id)
    db.commit()
    url = get_settings().web_url(f"/verify-email?token={quote(raw)}")
    mail.send(mail.build_verify_email(user.email, url, locale))


@router.post("/register", response_model=RegistrationResponse, status_code=status.HTTP_201_CREATED)
def register(body: RegisterRequest, request: Request, db: Session = Depends(get_db)) -> RegistrationResponse:
    """Create a local account. Returns no session — the address comes first.

    Signing someone in before they confirm would drop them into an empty
    builder: no RodiumAi account, so no wallet, no generation key, nothing to
    build with. Confirmation is what triggers all of that, so it is the real
    end of registration and the UI says so.
    """
    locale = resolve_locale(request)
    rate_limit.enforce(request, "register", limit=5, window_seconds=3600)
    turnstile.enforce(request, body.turnstile_token, locale)

    email = body.email.strip().lower()
    # Reserved and placeholder addresses (rodiumai, example.com, test@...)
    # never open an account; checked before any lookup or mail.
    if signup_email_problem(email) or not rodium_provisioning.email_allowed(email, "signup"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=t("invalid_email_address", locale)
        )
    existing = db.query(User).filter(User.email == email).first()
    if existing is not None and existing.password_hash is None and existing.email_verified_at is None:
        existing.password_hash = hash_password(body.password)
        if body.name.strip():
            existing.name = body.name.strip()
        db.commit()
        db.refresh(existing)
        _send_verification_email(db, existing, locale)
        return RegistrationResponse(email=existing.email, message=t("verify_email_sent", locale))
    if existing is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=t("email_taken", locale))

    user = User(
        email=email,
        password_hash=hash_password(body.password),
        name=body.name.strip(),
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError as exc:  # lost a race on the unique index
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=t("email_taken", locale)) from exc
    db.add(UserSettings(user_id=user.id, default_model=get_settings().effective_default_model))
    db.commit()
    db.refresh(user)

    _send_verification_email(db, user, locale)
    return RegistrationResponse(email=user.email, message=t("verify_email_sent", locale))


@router.post("/verify-email", response_model=TokenResponse)
async def verify_email(
    body: VerifyEmailRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    db: Session = Depends(get_db),
) -> TokenResponse:
    """Consume a verification link.

    Returns a fresh session token so someone who opens the link in a different
    browser than the one they signed up in lands signed in rather than at a
    login screen.

    This is also where the address becomes proven, so it is where the RodiumAi
    account gets created.
    """
    locale = resolve_locale(request)
    rate_limit.enforce(request, "verify-email", limit=20, window_seconds=3600)

    user_id = auth_tokens.consume(db, body.token, AuthToken.KIND_EMAIL_VERIFY)
    if user_id is None:
        raise HTTPException(status_code=400, detail=t("invalid_or_expired_link", locale))

    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=400, detail=t("invalid_or_expired_link", locale))
    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(UTC)
        # The address is only proven now. Until this point an attacker who
        # registered with the victim's email and chosen a password could still
        # log in with that registration password. Wipe that credential so only
        # a fresh password (or SSO) works after verification.
        user.password_hash = None
        user.token_version = (user.token_version or 0) + 1
    db.commit()
    db.refresh(user)

    await _ensure_rodium_tokens_after_login(db, user, background_tasks)

    return TokenResponse(access_token=token_for_user(user, locale=locale), email_verified=True)


@router.post("/verify-email/resend", response_model=SimpleOkResponse)
def resend_verification(
    body: ResendVerificationRequest, request: Request, db: Session = Depends(get_db)
) -> SimpleOkResponse:
    """Re-send the verification link. Always reports success.

    Accepts either the address (post-registration inbox screen) or the raw
    token from an expired/used link (verify-email fail page), so the visitor
    does not have to re-type their email. Answering differently for a known
    and an unknown address/token would turn this into a membership oracle.
    """
    locale = resolve_locale(request)
    user: User | None = None
    rate_subject: str

    if body.token:
        rate_subject = auth_tokens.hash_token(body.token)[:32]
        rate_limit.enforce(
            request, "verify-resend", limit=3, window_seconds=900, subject=rate_subject, per_ip=True
        )
        user_id = auth_tokens.lookup_user_id(db, body.token, AuthToken.KIND_EMAIL_VERIFY)
        if user_id is not None:
            user = db.get(User, user_id)
    elif body.email:
        email = body.email.strip().lower()
        rate_subject = email
        rate_limit.enforce(
            request, "verify-resend", limit=3, window_seconds=900, subject=rate_subject, per_ip=True
        )
        turnstile.enforce(request, body.turnstile_token, locale)
        user = db.query(User).filter(User.email == email).first()
    else:
        raise HTTPException(status_code=422, detail="email or token is required")

    # Per-address ceiling, whoever asks: past it nothing more is mailed, with
    # the same answer, so a stranger cannot block the owner with a 429.
    if (
        user is not None
        and user.email_verified_at is None
        and rate_limit.allow(
            request, "verify-resend-address", limit=6, window_seconds=3600, subject=str(user.id)
        )
    ):
        _send_verification_email(db, user, locale)
    return SimpleOkResponse(message=t("verify_email_sent", locale))


@router.post("/forgot-password", response_model=SimpleOkResponse)
def forgot_password(
    body: ForgotPasswordRequest, request: Request, db: Session = Depends(get_db)
) -> SimpleOkResponse:
    """Start a password reset. Always reports success (membership oracle)."""
    locale = resolve_locale(request)
    email = body.email.strip().lower()
    # Keyed on the address and the caller: a stranger who knows the address
    # only spends their own budget, never the owner's.
    rate_limit.enforce(request, "forgot-password", limit=3, window_seconds=900, subject=email, per_ip=True)
    turnstile.enforce(request, body.turnstile_token, locale)

    user = db.query(User).filter(User.email == email).first()
    # Per-address ceiling, whoever asks. Past it nothing is mailed and the last
    # link sent stays valid (no `invalidate_outstanding`), so the owner can
    # still use it; the answer does not change (membership oracle).
    if user is not None and not rate_limit.allow(
        request, "forgot-password-address", limit=6, window_seconds=3600, subject=str(user.id)
    ):
        return SimpleOkResponse(message=t("reset_email_sent", locale))
    # Always return the same success payload (membership oracle).
    #
    # Send a real reset link when the mailbox is proven (`email_verified_at`)
    # even if `password_hash` is None: verify-email wipes the registration
    # password (anti pre-hijack), so treating that as "SSO-only" locked out
    # legitimate email signups. Reset proves the same mailbox control.
    #
    # SSO hint only for unverified accounts with no local password (edge /
    # invite seats that never completed email proof).
    if user is not None and (user.password_hash or user.email_verified_at):
        auth_tokens.invalidate_outstanding(db, user.id, AuthToken.KIND_PASSWORD_RESET)
        raw = auth_tokens.issue_reset_link(db, user.id)
        db.commit()
        url = get_settings().web_url(f"/reset-password?token={quote(raw)}")
        mail.send(mail.build_reset_password(user.email, url, locale))
    elif user is not None:
        login_url = get_settings().web_url("/login")
        mail.send(mail.build_reset_password_sso_hint(user.email, login_url, locale))
    return SimpleOkResponse(message=t("reset_email_sent", locale))


@router.post("/team/seat-remove/code", response_model=SimpleOkResponse)
def team_seat_remove_code(
    body: TeamSeatRemoveCodeRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SimpleOkResponse:
    """Mail a 6-digit code to the signed-in owner before a seat is emptied."""
    locale = resolve_locale(request)
    member = str(body.member_email).strip().lower()
    reason = body.reason.strip()
    if member == user.email.strip().lower():
        raise HTTPException(status_code=422, detail=t("team_remove_self", locale))
    rate_limit.enforce(request, "team-seat-remove", limit=5, window_seconds=900, subject=str(user.id))
    code = auth_tokens.issue_team_seat_removal(db, user.id, member, reason)
    db.commit()
    sent = mail.send(mail.build_seat_remove_code(user.email, code, member, locale))
    if not sent:
        raise HTTPException(status_code=503, detail=t("team_remove_mail_failed", locale))
    return SimpleOkResponse(message=user.email)


@router.post("/team/seat-remove/confirm", response_model=SimpleOkResponse)
def team_seat_remove_confirm(
    body: TeamSeatRemoveConfirmRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SimpleOkResponse:
    """Burn the emailed code. The seat change itself stays on the caller."""
    locale = resolve_locale(request)
    member = str(body.member_email).strip().lower()
    reason = body.reason.strip()
    rate_limit.enforce(request, "team-seat-remove-confirm", limit=8, window_seconds=900, subject=str(user.id))
    owner_id = auth_tokens.consume(
        db,
        auth_tokens.seat_removal_material(body.code, member, reason),
        AuthToken.KIND_TEAM_SEAT_REMOVE,
    )
    if owner_id != user.id:
        raise HTTPException(status_code=400, detail=t("team_remove_bad_code", locale))
    db.commit()
    from app.services import team_seats

    team_seats.mark_removed(db, user, member, reason)
    return SimpleOkResponse()


@router.post("/reset-password", response_model=TokenResponse)
def reset_password(
    body: ResetPasswordRequest, request: Request, db: Session = Depends(get_db)
) -> TokenResponse:
    """Set a new password from a reset link, and kill every other session."""
    locale = resolve_locale(request)
    rate_limit.enforce(request, "reset-password", limit=10, window_seconds=3600)

    user_id = auth_tokens.consume(db, body.token, AuthToken.KIND_PASSWORD_RESET)
    if user_id is None:
        raise HTTPException(status_code=400, detail=t("invalid_or_expired_link", locale))

    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=400, detail=t("invalid_or_expired_link", locale))

    user.password_hash = hash_password(body.password)
    user.token_version = (user.token_version or 0) + 1
    # Reaching the reset link proves control of the mailbox — at least as
    # strong as the verification link, so treat the address as confirmed.
    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(UTC)
    auth_tokens.invalidate_outstanding(db, user.id, AuthToken.KIND_PASSWORD_RESET)
    db.commit()
    db.refresh(user)

    return TokenResponse(access_token=token_for_user(user, locale=locale), email_verified=True)


@router.post("/oauth/firebase", response_model=TokenResponse)
async def oauth_firebase(
    body: OAuthFirebaseRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    db: Session = Depends(get_db),
) -> TokenResponse:
    """Sign in with Google or GitHub via a Firebase ID token.

    Linking policy — the one rule this file enforces everywhere:

    * a match on `(provider, provider_account_id)` is the identity, and always
      wins;
    * otherwise we may adopt an existing account with the same address **only
      if that address is already verified on both sides**. Otherwise anyone
      could register locally with someone else's address (unverified) and wait
      for the real owner to sign in with Google to inherit their projects.
    """
    locale = resolve_locale(request)
    rate_limit.enforce(request, "oauth-firebase", limit=20, window_seconds=900)

    if not firebase_auth.enabled():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=t("oauth_not_configured", locale),
        )
    try:
        identity = firebase_auth.verify_id_token(body.id_token)
    except firebase_auth.FirebaseAuthError as exc:
        reason = str(exc)
        if reason == "email_required":
            raise HTTPException(status_code=400, detail=t("oauth_email_required", locale)) from exc
        if reason == "unsupported_provider":
            raise HTTPException(status_code=400, detail=t("oauth_provider_unsupported", locale)) from exc
        if reason == "firebase_not_configured":
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=t("oauth_not_configured", locale),
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=t("oauth_invalid_token", locale)
        ) from exc

    link = (
        db.query(OauthAccount)
        .filter(
            OauthAccount.provider == identity.provider,
            OauthAccount.provider_account_id == identity.provider_account_id,
        )
        .first()
    )
    user = db.get(User, link.user_id) if link else None

    if user is None:
        existing = db.query(User).filter(User.email == identity.email).first()
        if existing is not None:
            if not identity.email_verified or existing.email_verified_at is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=t("account_needs_password_login", locale),
                )
            user = existing
        else:
            # Only a brand-new account is refused; an existing one keeps
            # signing in with Google/GitHub whatever its address.
            if signup_email_problem(identity.email) or not await run_in_threadpool(
                rodium_provisioning.email_allowed, identity.email, "signup"
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail=t("invalid_email_address", locale)
                )
            user = User(
                email=identity.email,
                password_hash=None,
                name=identity.name,
                avatar_url=identity.picture,
                # The provider vouched for the address; that is the same
                # evidence our own verification link produces.
                email_verified_at=datetime.now(UTC) if identity.email_verified else None,
            )
            db.add(user)
            db.flush()
            db.add(UserSettings(user_id=user.id, default_model=get_settings().effective_default_model))

    # An existing account: refused only once the platform blocks sign in too.
    if user.email_verified_at is not None and not await run_in_threadpool(
        rodium_provisioning.email_allowed, user.email, "signin"
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=t("invalid_email_address", locale)
        )

    if link is None:
        db.add(
            OauthAccount(
                user_id=user.id,
                provider=identity.provider,
                provider_account_id=identity.provider_account_id,
            )
        )
    if identity.name and not user.name:
        user.name = identity.name
    if identity.picture and not user.avatar_url:
        user.avatar_url = identity.picture

    db.commit()
    db.refresh(user)

    # Most providers vouch for the address, which is what makes this a valid
    # moment to provision — no verification link needed.
    if user.email_verified_at is None:
        # GitHub accounts with a hidden or unconfirmed address land here. One
        # rule everywhere: no confirmed address, no session — otherwise they
        # would reach a builder with no RodiumAi account behind it. Send the
        # link so they have a way forward.
        _send_verification_email(db, user, locale)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=t("email_not_verified", locale),
        )

    await _ensure_rodium_tokens_after_login(db, user, background_tasks)

    return TokenResponse(access_token=token_for_user(user, locale=locale), email_verified=True)


@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
) -> TokenResponse:
    locale = resolve_locale(request)
    email = body.email.strip().lower()
    # IP bucket (spray), then failed attempts only: per address and caller,
    # and a higher ceiling per address against brute force from many IPs.
    # Counting failures (not requests) keyed with the caller means a stranger
    # who knows the address cannot lock its owner out cheaply.
    rate_limit.enforce(request, "login", limit=10, window_seconds=900)
    # Counted up front so parallel attempts cannot all pass, given back below
    # when the password is right.
    rate_limit.enforce(request, "login-fail", limit=10, window_seconds=900, subject=email, per_ip=True)
    turnstile.enforce(request, body.turnstile_token, resolve_locale(request))
    rate_limit.enforce(request, "login-fail-account", limit=50, window_seconds=900, subject=email)

    user = db.query(User).filter(User.email == email).first()
    if user is None or not user.password_hash or not verify_password(body.password, user.password_hash):
        # One message for "no such account" and "wrong password" — the
        # distinction is only useful to someone enumerating addresses.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=t("invalid_credentials", locale),
        )
    rate_limit.refund(request, "login-fail", subject=email, per_ip=True)
    rate_limit.refund(request, "login-fail-account", subject=email)
    # After the password, so the answer tells a stranger nothing.
    if not await run_in_threadpool(rodium_provisioning.email_allowed, email, "signin"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=t("invalid_email_address", locale)
        )
    # Correct password, unconfirmed address: no session. 403 rather than 401 so
    # the sign-in form can tell "wrong password" from "confirm your email" and
    # offer to resend the link. Only reachable once the password checks out, so
    # it reveals nothing to someone guessing addresses.
    if user.email_verified_at is None:
        # The sign-in screen tells them a link is waiting. Send it now: the one
        # from registration may be hours old, and a wiped Mailpit inbox leaves
        # them with a message and no mail.
        _send_verification_email(db, user, locale)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=t("email_not_verified", locale),
        )
    await _ensure_rodium_tokens_after_login(db, user, background_tasks)
    return TokenResponse(
        access_token=token_for_user(user, locale=locale),
        email_verified=user.email_verified_at is not None,
    )


@router.post("/media-token", response_model=MediaTokenResponse)
def issue_media_token(
    request: Request,
    user: User = Depends(get_current_user),
) -> MediaTokenResponse:
    """Short-lived, read-only token for `<img src>` and iframe loads.

    Those requests cannot set an Authorization header, so their credential
    ends up in the query string — and therefore in access logs. This keeps
    what leaks there scoped to reads and valid for an hour, instead of a
    7-day session that opens the whole API.
    """
    rate_limit.enforce(request, "media-token", limit=30, window_seconds=900, subject=str(user.id))
    return MediaTokenResponse(
        token=media_token_for_user(user),
        expires_in=MEDIA_TOKEN_TTL_MINUTES * 60,
    )


@router.get("/me", response_model=UserOut)
async def me(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> UserOut:
    user_id = user.id
    if user.rodium_sub:
        try:
            async with asyncio.timeout(1.5):
                access = await _ensure_rodium_access_token(db, user)
                info = await fetch_userinfo(access)
                name = info.get("name") if isinstance(info.get("name"), str) else None
                picture = _picture_from_userinfo(info)
                # Re-bind after token refresh commits (avoid DetachedInstanceError).
                fresh = db.get(User, user_id) or user
                dirty = False
                if name and name != fresh.name:
                    fresh.name = name
                    dirty = True
                if picture and picture != fresh.avatar_url:
                    fresh.avatar_url = picture
                    dirty = True
                if dirty:
                    db.commit()
                user = db.get(User, user_id) or fresh
        except Exception:
            user = db.get(User, user_id) or user
    return _user_out(user, _get_or_create_settings(db, user).payment_country_iso)


@router.get("/forge/models", response_model=ForgeModelChoicesOut)
async def forge_models(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ForgeModelChoicesOut:
    """Text models the account may pick. Auto stays the platform default.

    A Forge plan with model choice lists the models of its tiers. A BYOK account
    lists what its own key can reach, within the Forge catalogue. Anything else
    gets ``selectable=false``.
    """
    from app.services.llm import RodiumError
    from app.services.model_choice import model_label, selectable_models

    locale = resolve_locale(request)
    try:
        choices = await selectable_models(db, user, locale)
    except RodiumError as exc:
        # The gateway could not answer: a 502 lets the browser keep the choice it shows.
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return ForgeModelChoicesOut(
        selectable=choices.selectable,
        own_key=choices.own_key,
        models=[ForgeModelChoice(slug=slug, label=model_label(slug)) for slug in choices.slugs],
    )


@router.get("/forge/status", response_model=ForgeStatusOut)
async def forge_status(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ForgeStatusOut:
    """Builder-header snapshot: live FRODI/RODI reservoirs plus the cached plan.

    Reads FastAPI ``GET /internal/forge/balance`` with the shared internal
    token and the platform uid, then stores the plan on this account. Off
    Forge Cloud both come back empty.
    """
    from app.services.entitlements import get_entitlements, pull_forge_account

    live = pull_forge_account(db, user)
    frodi: float | None = None
    rodi: float | None = None
    frodi_grant: float | None = None
    frodi_resets_at = None
    if isinstance(live, dict):
        try:
            frodi = float(live.get("frodi") or 0)
            rodi = float(live.get("rodi") or 0)
        except (TypeError, ValueError):
            frodi = None
            rodi = None
        raw_grant = live.get("frodiPerCycle", live.get("frodi_per_cycle"))
        try:
            if raw_grant is not None:
                frodi_grant = float(raw_grant)
        except (TypeError, ValueError):
            frodi_grant = None
        raw_reset = live.get("frodiExpiresAt", live.get("frodi_expires_at"))
        if isinstance(raw_reset, str) and raw_reset.strip():
            frodi_resets_at = raw_reset.strip()

    row = get_entitlements(db, user)
    entitlements: ForgeEntitlementsOut | None = None
    plan: str | None = None
    if row is not None:
        plan = row.plan_slug
        tiers: list[str] | None = None
        if row.allowed_model_tiers:
            try:
                parsed = json.loads(row.allowed_model_tiers)
                if isinstance(parsed, list):
                    tiers = [str(item) for item in parsed]
            except Exception:
                tiers = None
        entitlements = ForgeEntitlementsOut(
            plan_slug=row.plan_slug,
            status=row.status,
            max_projects=row.max_projects,
            model_selection=row.model_selection,
            custom_domain=row.custom_domain,
            export_enabled=row.export_enabled,
            history_enabled=row.history_enabled,
            history_limit=row.history_limit,
            priority_generation=row.priority_generation,
            allowed_model_tiers=tiers,
            frodi_balance=row.frodi_balance,
            export_pdf=bool(row.export_pdf),
            export_html=bool(row.export_html),
            export_pptx=bool(row.export_pptx),
            remove_badge=bool(row.remove_badge),
            design_system_sharing=bool(row.design_system_sharing),
        )
        # Live gateway read failed but we still have a cached FRODI figure — show
        # it rather than a blank so the header does not regress to RODI-only.
        if frodi is None:
            frodi = float(row.frodi_balance)

    settings = get_settings()
    plan_task_frodi: PlanTaskCostOut | None = None
    if frodi is not None and settings.forge_plan_task_frodi_high > 0:
        low = max(0.0, settings.forge_plan_task_frodi_low)
        plan_task_frodi = PlanTaskCostOut(low=low, high=max(low, settings.forge_plan_task_frodi_high))

    return ForgeStatusOut(
        frodi=frodi,
        rodi=rodi,
        frodi_grant=frodi_grant,
        frodi_resets_at=frodi_resets_at,
        plan=plan,
        entitlements=entitlements,
        plan_task_frodi=plan_task_frodi,
    )


@router.post("/logout", response_model=LogoutResponse)
async def logout(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> LogoutResponse:
    row = db.get(UserSettings, user.id)
    if row is not None:
        refresh_plain: str | None = None
        if row.rodium_refresh_token_encrypted:
            try:
                refresh_plain = decrypt_secret(row.rodium_refresh_token_encrypted)
            except Exception:
                refresh_plain = None
        if refresh_plain:
            await revoke_token(refresh_plain)
        row.rodium_access_token_encrypted = None
        row.rodium_refresh_token_encrypted = None
        row.rodium_token_expires_at = None
        # Drop the cached balance so a later Google login cannot show a stale
        # figure while live Nest fetch is still re-linking tokens.
        row.rodium_wallet_json = None
    # Revoke the session itself. Without this the caller's JWT stayed valid after
    # logout, so the same token kept reaching authenticated routes — and, since
    # we just cleared the cached wallet, it slipped past the RODI gate unmetered.
    # Bumping the version makes `get_current_user` reject the old token.
    user.token_version = (user.token_version or 0) + 1
    db.commit()
    return LogoutResponse()


@router.post("/change-password", response_model=PasswordChangeResponse)
def change_password(
    body: PasswordChangeRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PasswordChangeResponse:
    locale = resolve_locale(request)
    # Bound credential-change attempts per account (spray / stolen-session abuse).
    rate_limit.enforce(request, "change-password", limit=5, window_seconds=3600, subject=str(user.id))
    if user.password_hash and not verify_password(body.current_password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=t("invalid_current_password", locale)
        )
    # First local password (SSO or after verify-email wipe): no current
    # credential to check when password_hash is absent.
    user.password_hash = hash_password(body.new_password)
    # Revoke every outstanding session, including any the caller does not
    # control. `access_token` below re-authenticates the current browser so
    # changing your password does not log you out of the tab you did it in.
    user.token_version = (user.token_version or 0) + 1
    db.commit()
    db.refresh(user)
    return PasswordChangeResponse(access_token=token_for_user(user, locale=locale))
