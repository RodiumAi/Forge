import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"

# Placeholders that must NOT enable "Continue with RodiumAi" for opensource clones.
_OIDC_PLACEHOLDERS = frozenset(
    {
        "",
        "empty",
        "changeme",
        "xxx",
        "todo",
        "replace-me",
        "your-client-id",
        "your-client-secret",
    }
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: Literal["local", "test", "staging", "production"] = "local"
    log_level: str = "info"
    posthog_enabled: bool = False
    posthog_api_key: str = ""
    posthog_host: str = "https://eu.i.posthog.com"
    # Tag sent as `environment` on every event. The production task still runs
    # ENVIRONMENT=staging (the KMS/Secrets Manager providers are not wired), so
    # events were all labelled staging; this decouples the analytics label.
    posthog_environment: str = ""
    api_base_url: str = "http://localhost:8100"
    sites_base_domain: str = "lvh.me:8080"

    database_url: str = "postgresql+psycopg://forge:forge@127.0.0.1:5434/rodium_forge"
    secret_key: str = "dev-secret-change-me"
    # Shared secret for RodiumAi Nest admin → Forge internal routes (X-Forge-Admin-Secret).
    admin_secret: str = ""
    encryption_key: str = ""
    # Local RodiumAi FastAPI gateway (LLM). Override for prod.
    rodium_base_url: str = "http://127.0.0.1:8001/v1"
    # Local RodiumAi NestJS OIDC issuer (Sign in with RodiumAi).
    # Browser-facing authorize URL (must resolve on the host).
    rodium_oidc_issuer: str = "http://127.0.0.1:3001"
    # Server-side token/userinfo base when API runs in Docker (host.docker.internal).
    # Empty → same as rodium_oidc_issuer.
    rodium_oidc_internal_issuer: str = ""
    rodium_oidc_client_id: str = ""
    rodium_oidc_client_secret: str = ""
    rodium_oidc_redirect_uri: str = "http://localhost:3100/auth/callback"
    rodium_oidc_scopes: str = "openid profile email api_keys.read wallet.read"
    # Forge Cloud lane. Empty on open-source clones (BYOK).
    rodium_forge_gateway_token: str = ""
    rodium_gateway_internal_url: str = ""
    # Gateway `/v1` base Forge Cloud generates through with each user's own
    # RodiumAi access token (billed to that user's FRODI, then RODI). Empty =
    # rodium_base_url.
    rodium_gateway_url: str = ""
    # Transition: when a user has no usable token, or the gateway refuses it,
    # generate through the internal Forge lane instead. Shared projects billed
    # to their owner still use that lane (per-collaborator FRODI ceiling).
    forge_internal_lane_fallback: bool = True
    # Default per-collaborator weekly FRODI ceiling applied when a project is
    # shared `owner_pays` and the owner leaves the cap blank. A guardrail so an
    # invitee can't silently drain the owner's whole balance. The owner can
    # raise/lower it, or set 0 for "no cap". FRODI units.
    forge_default_collab_frodi_cap: int = 2000
    # Clarity gauge: before a new build, the AI scores how clear the request is
    # (0-100). At or above the threshold Forge builds straight away; below it,
    # the AI asks targeted questions and merges the answers into a final brief.
    forge_clarity_gauge_enabled: bool = True
    forge_clarity_threshold: int = 70

    @field_validator("rodium_oidc_client_id", "rodium_oidc_client_secret", mode="before")
    @classmethod
    def _blank_oidc_placeholders(cls, value: object) -> str:
        """Treat EMPTY/changeme as unset so opensource clones hide Rodium login."""
        if value is None:
            return ""
        text = str(value).strip()
        if text.lower() in _OIDC_PLACEHOLDERS:
            return ""
        return text

    @property
    def rodium_oidc_configured(self) -> bool:
        return bool(self.rodium_oidc_client_id)

    # Public origin of the RodiumAi user app (avatars often live there locally).
    rodium_user_app_url: str = "http://localhost:3000"
    # Public origin of THIS web app — used to build the links we email out
    # (verify email, reset password). Must be the URL a browser can reach.
    web_app_url: str = "http://localhost:3100"

    # ── Local accounts (email/password, Google, GitHub) ──────────────────────
    # Transport for transactional mail:
    #   smtp     → plain SMTP. The default, pointed at the Mailpit container in
    #              docker-compose: a real inbox at http://localhost:8026 with
    #              nothing to sign up for. Same setup the platform API uses.
    #   console  → write the link to the log. For running the API outside
    #              Docker, where there is no SMTP server to talk to.
    #   ses      → AWS SES via boto3 (needs the AWS_* credentials below)
    #   disabled → send nothing (verification links become unobtainable)
    mail_transport: Literal["smtp", "ses", "console", "disabled"] = "smtp"
    mail_from: str = "Forge By RodiumAi <noreply@rodiumai.io>"
    # Cloudflare Turnstile on the local sign-up, sign-in and password forms.
    # Off unless BOTH are set, so a self-hosted Forge needs neither.
    turnstile_site_key: str = ""
    turnstile_secret_key: str = ""

    smtp_host: str = "mailpit"
    smtp_port: int = 1025
    #: Mailpit wants neither; a real relay will.
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = False
    # Firebase Admin — verifies the Google/GitHub ID tokens minted in the browser.
    # All three empty → the social endpoints return 503 and the web app hides
    # the buttons, so a clone never shows an option that cannot work.
    firebase_project_id: str = ""
    firebase_client_email: str = ""
    firebase_private_key: str = ""

    # ── RodiumAi account provisioning (official instance only) ───────────────
    # Empty token → no-op. A clone creates local accounts and nothing else.
    rodium_provision_url: str = ""
    rodium_provision_token: str = ""
    projects_root: str = "./data/projects"
    # Forkable starter kits (Vite/React snapshots). Docker: /data/templates
    templates_root: str = "./data/templates"
    integrations_root: str = "./data/integrations"
    cors_origins: str = "http://localhost:3100,http://127.0.0.1:3100,http://localhost:8080"
    # LLM models (override via .env or the RodiumAi admin platform settings)
    # LITE_MODEL: small edits, classify, coherence
    # DEFAULT_MODEL: sections, medium edits, verify.repair
    # ESCALATION_MODEL: scaffold plans + large edits (strong instruction-following)
    # DEFAULT_IMAGE_MODEL: image generation
    lite_model: str = "google/gemini-3.7-flash"
    default_model: str = "google/gemini-3.7-flash"
    default_image_model: str = "openai/gpt-image-2"
    enable_pro_escalation: bool = True
    escalation_model: str = "anthropic/claude-sonnet-5-5"
    # Code-generation sampling. Without an explicit max_tokens the gateway caps
    # Claude/Gemini output at 4096 tokens, far below a multi-file task.
    generation_max_output_tokens: int = 32_000
    generation_temperature: float = 0.4
    # Effort for code and document generation on Claude models (low|medium|high|xhigh|max).
    # Short calls (planner, naming, compaction) use low. Ignored by non-Claude models.
    generation_effort: str = "medium"
    # Wall-clock ceiling for one plan task, continuations included.
    forge_task_budget_seconds: float = 600.0
    # Typical FRODI cost of one plan task (low and high end), measured on the
    # gateway. The builder multiplies them by the tasks left to show an
    # estimate before "Run plan", and blocks the run when the balance is
    # below the low end. 0 turns the estimate off.
    forge_plan_task_frodi_low: float = 110.0
    forge_plan_task_frodi_high: float = 270.0
    # Full-content layer of every code prompt (characters). index.css gets its
    # own reserved share so later tasks always see the foundation in full.
    context_full_files_max_chars: int = 160_000
    context_css_reserved_chars: int = 48_000
    # First build of a blank project: write a project-specific DESIGN.md (palette
    # + web fonts) from the brief, and generate this many brand images.
    forge_auto_charter_enabled: bool = True
    forge_scaffold_images: int = 2
    # Publish: render every route to HTML in headless Chromium (falls back to a
    # client-rendered site when no browser is available).
    forge_prerender_enabled: bool = True
    # Forge Design project kinds. Each new
    # kind ships dark: creation and its routes stay closed until its flag is on.
    forge_kind_slides_enabled: bool = False
    forge_kind_codelab_enabled: bool = False
    forge_kind_design_system_enabled: bool = False
    # Free image bank behind the image panel's "Libres" tab (Pixabay). Server
    # side only, never sent to the browser. Empty = the search answers 503.
    pixabay_api_key: str = ""
    access_token_expire_minutes: int = 60 * 24 * 7
    preview_port_start: int = 5200
    preview_port_end: int = 5299
    preview_public_host: str = "lvh.me"
    preview_public_port: int = 3100
    preview_public_scheme: str = "http"
    # Parent origins allowed to talk to the preview runner (comma-separated)
    runner_parent_origins: str = "http://localhost:3100,http://127.0.0.1:3100"

    # Outbound URL guard (app/services/net_guard.py): when False (default),
    # fetches of user-supplied URLs (website capture, image markers) refuse any
    # host resolving to a private/loopback/link-local/reserved address or a
    # cloud-metadata endpoint. Set True only for local dev/tests reaching 127.0.0.1.
    url_fetch_allow_private: bool = False

    # Object store (MinIO local / S3 or R2 in production)
    object_store_provider: Literal["s3_compatible"] = "s3_compatible"
    object_store_endpoint: str | None = "http://127.0.0.1:9000"
    object_store_public_endpoint: str | None = "http://localhost:9000"
    object_store_access_key: str = "rodiumdev"
    object_store_secret_key: str = "rodiumdev123"
    object_store_region: str = "us-east-1"
    object_store_addressing: Literal["path", "virtual"] = "path"
    object_store_prefix: str = "forge"
    bucket_site_assets: str = "forge-assets"
    bucket_uploads: str = "forge-uploads"
    bucket_runtime: str = "forge-runtime"

    # Legacy AWS_* aliases (SES / prod S3). Prefer OBJECT_STORE_* for storage.
    filesystem: str = "s3"
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    aws_s3_region: str = "eu-west-1"
    aws_s3_bucket: str = ""
    aws_s3_public_base_url: str = ""
    aws_s3_prefix: str = "forge"

    # Encryption
    key_provider: Literal["local", "kms"] = "local"
    dev_master_key: str | None = "SFyCEKXp4zIrhIu6Lh9Vbh/RiVLjWbNVsik7dw+uBvg="
    kms_key_id: str | None = None

    # Secrets
    secret_provider: Literal["env", "aws_secrets_manager"] = "env"
    site_jwt_master_secret: str | None = "ZGV2LWp3dC1tYXN0ZXItc2VjcmV0LWNoYW5nZS1tZQ=="
    site_jwt_master_secret_previous: str | None = None

    # Queue (Valkey / Redis Streams — same impl local and prod)
    queue_provider: Literal["redis"] = "redis"
    redis_url: str = "redis://:forge-dev-valkey@127.0.0.1:6380/0"
    usage_stream: str = "sites:usage"
    usage_consumer_group: str = "billing"
    # Rate-limit client IP: only trust X-Forwarded-For when the TCP peer is a
    # proxy in trusted_proxy_cidrs, then take the entry at len(parts) - hops.
    # Local/Caddy → 1; prod CloudFront+ALB → 2.
    trusted_proxy_hops: int = 1
    # Comma-separated CIDRs. Empty → RFC1918 + loopback (see property below).
    trusted_proxy_cidrs: str = ""
    # SSE comment heartbeats so ALB/proxies with long idle timeouts stay open.
    sse_heartbeat_seconds: float = 15.0
    # Target ALB idle timeout (seconds) — document & IaC must match before streaming runs.
    # NOTE: nothing in this codebase reads this; it documents what the load
    # balancer must be configured to, and no IaC in this repo applies it.
    alb_idle_timeout_seconds: int = 600

    # A `running` run whose worker is neither local nor claimed for this long is
    # treated as interrupted; an `awaiting_clarify` / `awaiting_plan_confirm`
    # run untouched for this long is expired. Both exist because neither state
    # self-heals: production kept one prompt "awaiting confirmation" for 30h.
    stale_run_seconds: int = 3600
    abandoned_run_seconds: int = 86400

    managed_storage_bytes_limit: int = 500 * 1024 * 1024

    @property
    def is_local(self) -> bool:
        return self.environment in ("local", "test")

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def trusted_proxy_cidr_list(self) -> list[str]:
        configured = [c.strip() for c in self.trusted_proxy_cidrs.split(",") if c.strip()]
        if configured:
            return configured
        # Default: loopback + RFC1918 (Docker bridge, private ALB, compose Caddy).
        return [
            "127.0.0.0/8",
            "::1/128",
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
        ]

    @property
    def cors_origin_regex(self) -> str:
        # Vite preview + Sites Gateway both use lvh.me (different ports).
        preview = self.preview_public_host.replace(".", r"\.")
        return rf"https?://([a-z0-9-]+\.)?{preview}(:\d+)?"

    def preview_url_for_slug(self, slug: str) -> str:
        port = f":{self.preview_public_port}" if self.preview_public_port else ""
        return f"{self.preview_public_scheme}://{slug}.{self.preview_public_host}{port}"

    def sites_url_for_slug(self, slug: str) -> str:
        scheme = "https" if self.environment in ("staging", "production") else "http"
        return f"{scheme}://{slug}.{self.sites_base_domain}"

    # ── Custom domains (Vercel-style CNAME flow) ────────────────────────────
    # CNAME target shown to users; empty → derived from sites_base_domain.
    custom_domain_cname_target: str = ""
    # AWS provisioning (ACM cert + ALB host rule). Both empty → degraded mode:
    # no ACM record, verify only checks the routing CNAME (local/dev/CI).
    custom_domain_alb_listener_arn: str = ""
    custom_domain_gateway_tg_arn: str = ""

    @property
    def effective_custom_domain_cname_target(self) -> str:
        if self.custom_domain_cname_target.strip():
            return self.custom_domain_cname_target.strip().rstrip(".")
        # Strip any :port — a CNAME target is a bare hostname.
        base = self.sites_base_domain.split(":")[0]
        return f"sites.{base}"

    @property
    def custom_domain_aws_enabled(self) -> bool:
        return bool(self.custom_domain_alb_listener_arn.strip() and self.custom_domain_gateway_tg_arn.strip())

    @property
    def object_store_enabled(self) -> bool:
        access, secret = self.resolved_object_store_credentials()
        bucket = self.bucket_uploads or self.aws_s3_bucket or self.bucket_site_assets
        if access and secret and bucket:
            return True
        # ECS/Fargate: IAM task role when static keys are unset in staging/production.
        return bool(not self.is_local and bucket)

    def resolved_object_store_credentials(self) -> tuple[str, str]:
        """Explicit S3 keys, or empty to use the default AWS credential chain (ECS task role)."""
        access = (self.object_store_access_key or self.aws_access_key_id or "").strip()
        secret = (self.object_store_secret_key or self.aws_secret_access_key or "").strip()
        if not self.is_local and access == "rodiumdev" and secret == "rodiumdev123":
            return "", ""
        return access, secret

    @property
    def s3_enabled(self) -> bool:
        return self.object_store_enabled

    @property
    def projects_path(self) -> Path:
        path = Path(self.projects_root).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def templates_path(self) -> Path:
        path = Path(self.templates_root).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def integrations_path(self) -> Path:
        path = Path(self.integrations_root).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def _rodium_oidc_server_base(self) -> str:
        return (self.rodium_oidc_internal_issuer or self.rodium_oidc_issuer).rstrip("/")

    @property
    def rodium_oidc_authorize_url(self) -> str:
        return self.rodium_oidc_issuer.rstrip("/") + "/api/v1/oauth/authorize"

    @property
    def rodium_oidc_token_url(self) -> str:
        return self._rodium_oidc_server_base + "/api/v1/oauth/token"

    @property
    def rodium_oidc_userinfo_url(self) -> str:
        return self._rodium_oidc_server_base + "/api/v1/oauth/userinfo"

    @property
    def rodium_oidc_api_keys_url(self) -> str:
        return self._rodium_oidc_server_base + "/api/v1/oauth/api-keys"

    @property
    def rodium_oidc_wallet_url(self) -> str:
        return self._rodium_oidc_server_base + "/api/v1/oauth/wallet"

    @property
    def rodium_oidc_revoke_url(self) -> str:
        return self._rodium_oidc_server_base + "/api/v1/oauth/revoke"

    @property
    def rodium_provisioning_url(self) -> str:
        """Nest endpoint that creates a RodiumAi account + generation key.

        Defaults to the same host we already talk OIDC to, so the official
        instance only has to set the token.
        """
        base = (self.rodium_provision_url or self._rodium_oidc_server_base).rstrip("/")
        return base + "/api/v1/internal/provisioning/users"

    @property
    def provisioning_enabled(self) -> bool:
        return bool(self.rodium_provision_token.strip())

    @property
    def rodium_gateway_v1_url(self) -> str:
        return (self.rodium_gateway_url.strip() or self.rodium_base_url).rstrip("/")

    @property
    def forge_cloud_enabled(self) -> bool:
        return bool(
            self.rodium_forge_gateway_token.strip()
            and self.rodium_gateway_internal_url.strip()
            and self.provisioning_enabled
        )

    @property
    def rodium_oidc_scopes_effective(self) -> str:
        scopes = self.rodium_oidc_scopes.strip()
        if self.forge_cloud_enabled and "forge.read" not in scopes.split():
            return f"{scopes} forge.read"
        return scopes

    @property
    def firebase_enabled(self) -> bool:
        return bool(
            self.firebase_project_id.strip()
            and self.firebase_client_email.strip()
            and self.firebase_private_key.strip()
        )

    @property
    def firebase_private_key_pem(self) -> str:
        r"""Env vars cannot hold real newlines, so the key ships with `\n`."""
        return self.firebase_private_key.replace("\\n", "\n")

    def web_url(self, path: str) -> str:
        return self.web_app_url.rstrip("/") + "/" + path.lstrip("/")

    @property
    def effective_default_model(self) -> str:
        from app.services.plan_models import active_plan_model
        from app.services.platform_settings import effective_model

        # Plan default bound to this request (admin "Defaults by plan"), else global.
        return active_plan_model("default_model") or effective_model("default_model", self.default_model)

    @property
    def effective_default_image_model(self) -> str:
        from app.services.plan_models import active_plan_model
        from app.services.platform_settings import effective_model

        # Plan default bound to this request (admin "Defaults by plan"), else global.
        return active_plan_model("default_image_model") or effective_model(
            "default_image_model", self.default_image_model
        )

    @property
    def effective_lite_model(self) -> str:
        from app.services.plan_models import active_plan_model
        from app.services.platform_settings import effective_model

        # Plan default bound to this request (admin "Defaults by plan"), else global.
        return active_plan_model("lite_model") or effective_model("lite_model", self.lite_model)

    @property
    def effective_escalation_model(self) -> str:
        from app.services.plan_models import active_plan_model
        from app.services.platform_settings import effective_model

        # Plan default bound to this request (admin "Defaults by plan"), else global.
        return active_plan_model("escalation_model") or effective_model(
            "escalation_model", self.escalation_model
        )


_DEV_SECRET_KEYS = {"dev-secret-change-me", "dev-secret-forge-web", "", None}
# The .env.example placeholders are 32+ chars and slipped through the length
# check: a production API signing JWTs with a PUBLIC string from the repo lets
# anyone mint a valid token for any user id.
_PLACEHOLDER_SECRET_RE = re.compile(r"(?i)(change[-_ ]?me|placeholder|example|replace[-_ ]?with)")


def _is_placeholder_secret(value: str | None) -> bool:
    return bool(value) and bool(_PLACEHOLDER_SECRET_RE.search(value or ""))


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    # Garde-fous exprimés en `raise` (pas `assert`) pour survivre à `python -O`.
    #
    # Hygiène des secrets sur toute cible exposée (non-locale) : un JWT de session
    # forgeable ou une clé de chiffrement au repos faible est exploitable en
    # staging comme en production, pas seulement en prod.
    if not s.is_local:
        # Le JWT de session ne doit jamais être signé avec une clé de développement.
        if s.secret_key in _DEV_SECRET_KEYS:
            raise RuntimeError("SECRET_KEY de développement interdite hors environnement local")
        if len(s.secret_key) < 32:
            raise RuntimeError("SECRET_KEY doit faire au moins 32 caractères hors local")
        if _is_placeholder_secret(s.secret_key):
            raise RuntimeError(
                "SECRET_KEY ressemble à un placeholder de .env.example — générez une vraie clé aléatoire"
            )
        # ENCRYPTION_KEY doit être présente et distincte : sinon compromettre le JWT
        # compromet aussi les clés API RodiumAi et les refresh tokens chiffrés au repos.
        if not s.encryption_key:
            raise RuntimeError("ENCRYPTION_KEY est obligatoire hors local")
        if s.encryption_key == s.secret_key:
            raise RuntimeError("ENCRYPTION_KEY doit différer de SECRET_KEY")
        if _is_placeholder_secret(s.encryption_key):
            raise RuntimeError("ENCRYPTION_KEY ressemble à un placeholder — générez une vraie clé aléatoire")

    # Durcissement propre à l'infrastructure de production.
    if s.environment == "production":
        if s.key_provider != "kms":
            raise RuntimeError("KEY_PROVIDER doit être kms en production")
        if s.secret_provider != "aws_secrets_manager":
            raise RuntimeError("SECRET_PROVIDER invalide en production")
        if s.dev_master_key is not None:
            raise RuntimeError("DEV_MASTER_KEY doit être absente en production")
        if s.object_store_endpoint and "minio" in s.object_store_endpoint:
            raise RuntimeError("OBJECT_STORE_ENDPOINT MinIO interdit en production")
    return s


def clear_settings_cache() -> None:
    get_settings.cache_clear()
