from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.kinds import KindId


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    name: str = Field(min_length=1, max_length=200)
    turnstile_token: str | None = Field(default=None, max_length=2048)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str
    turnstile_token: str | None = Field(default=None, max_length=2048)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    #: False right after sign-up. The web app uses it to show the
    #: "confirm your address" banner without an extra round-trip.
    email_verified: bool = True


class UserOut(BaseModel):
    id: UUID
    email: EmailStr
    name: str | None = None
    avatar_url: str | None = None
    rodium_linked: bool = False
    rodium_sub: str | None = None
    email_verified: bool = False
    #: True when this account has a local password, i.e. the settings screen
    #: should offer "change password" rather than "managed by RodiumAi".
    has_password: bool = False
    created_at: datetime
    #: ISO-3166 alpha-2 chosen as the default payment country. Null until the
    #: person picks one; visitors then fall back to the IP country.
    payment_country_iso: str | None = None

    model_config = {"from_attributes": True}


# ── Local account flows ────────────────────────────────────────────────────


class RegistrationResponse(BaseModel):
    """Deliberately carries no session token.

    An account is not usable until its address is confirmed, so registering
    hands back nothing to sign in with — only what the UI needs to tell the
    person where to look and to offer a resend.
    """

    ok: bool = True
    email: EmailStr
    email_verified: bool = False
    message: str | None = None


class VerifyEmailRequest(BaseModel):
    token: str = Field(min_length=8, max_length=512)


class ResendVerificationRequest(BaseModel):
    """Either an email (inbox screen) or the expired link token (verify page)."""

    email: EmailStr | None = None
    token: str | None = Field(default=None, min_length=8, max_length=512)
    turnstile_token: str | None = Field(default=None, max_length=2048)


class ForgotPasswordRequest(BaseModel):
    email: EmailStr
    turnstile_token: str | None = Field(default=None, max_length=2048)


class TeamSeatRemoveCodeRequest(BaseModel):
    member_email: EmailStr
    reason: str = Field(min_length=3, max_length=500)


class TeamSeatRemoveConfirmRequest(BaseModel):
    member_email: EmailStr
    reason: str = Field(min_length=3, max_length=500)
    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=8, max_length=512)
    password: str = Field(min_length=8, max_length=128)


class OAuthFirebaseRequest(BaseModel):
    id_token: str = Field(min_length=16)


class MediaTokenResponse(BaseModel):
    """Short-lived, read-only credential for browser-loaded resources."""

    token: str
    expires_in: int


class SimpleOkResponse(BaseModel):
    ok: bool = True
    message: str | None = None


class OAuthStartResponse(BaseModel):
    authorize_url: str


class OAuthCallbackRequest(BaseModel):
    code: str
    state: str
    #: The one-time secret this browser generated before `/auth/rodium/start`.
    #: Proves the callback is being completed by whoever began the flow.
    state_binding: str | None = Field(default=None, max_length=256)


class RodiumHandoffRequest(BaseModel):
    #: One-time code from the RodiumAi dashboard ("Open Forge"), read from the
    #: landing URL fragment. Redeemed server-side with the OAuth client secret.
    code: str = Field(min_length=16, max_length=256)
    #: The secret this tab kept in sessionStorage while the dashboard minted
    #: the code; only its sha256 was sent there.
    binding: str = Field(pattern=r"^[0-9a-f]{64}$")


class RodiumWalletOut(BaseModel):
    balance_rodi: str | None = None
    reserved_rodi: str | None = None
    provided_total_rodi: str | None = None
    raw: dict = Field(default_factory=dict)


class RodiumApiKeyOut(BaseModel):
    id: str
    name: str
    prefix: str | None = None
    last4: str | None = None
    billing_source: str | None = None
    is_active: bool = True


class RodiumAccountOut(BaseModel):
    linked: bool
    #: Platform user id. Needed client-side to build the top-up link
    #: (`{userApp}/pay?uid=…`), so it must survive a settings refresh.
    rodium_sub: str | None = None
    email: str | None = None
    name: str | None = None
    avatar_url: str | None = None
    wallet: RodiumWalletOut | None = None
    api_keys: list[RodiumApiKeyOut] = Field(default_factory=list)
    selected_api_key_id: str | None = None
    has_generation_key: bool = False
    generation_key_hint: str | None = None
    #: True only on the official instance (provisioning token set) when linked.
    can_generate_key: bool = False


class RodiumSelectKeyRequest(BaseModel):
    api_key_id: str = Field(min_length=1, max_length=128)


class RodiumSelectKeyResponse(BaseModel):
    ok: bool = True
    selected_api_key_id: str
    has_generation_key: bool = True
    generation_key_hint: str | None = None


class RodiumGenerateKeyResponse(BaseModel):
    ok: bool = True
    selected_api_key_id: str
    has_generation_key: bool = True
    generation_key_hint: str | None = None
    api_keys: list[RodiumApiKeyOut] = Field(default_factory=list)
    can_generate_key: bool = True


class ForgeEntitlementsOut(BaseModel):
    """Cached Forge plan entitlements. RodiumAi remains the source of truth.

    Mirrors ``ForgeEntitlementCache``. ``None`` fields (or a ``None`` object on
    the parent) mean the entitlement layer does not apply — open-source clones
    and accounts without a RodiumAi link — in which case the UI shows every
    feature rather than hiding anything behind a plan.
    """

    plan_slug: str
    status: str
    max_projects: int | None = None
    model_selection: bool = False
    custom_domain: bool = False
    export_enabled: bool = False
    history_enabled: bool = False
    history_limit: int | None = None
    priority_generation: bool = False
    allowed_model_tiers: list[str] | None = None
    frodi_balance: int = 0
    # Forge Design rights: exports of decks and codelabs, the "Made with
    # Forge" badge, and sharing a design system with the team.
    export_pdf: bool = False
    export_html: bool = False
    export_pptx: bool = False
    remove_badge: bool = False
    design_system_sharing: bool = False


class ForgeModelChoice(BaseModel):
    slug: str
    label: str


class ForgeModelChoicesOut(BaseModel):
    selectable: bool = False
    #: BYOK account: its own key pays and no plan applies (the list is what that key reaches).
    own_key: bool = False
    models: list[ForgeModelChoice] = Field(default_factory=list)


class PlanTaskCostOut(BaseModel):
    low: float
    high: float


class ForgeStatusOut(BaseModel):
    """Builder-header snapshot: live credit reservoirs plus cached plan.

    ``frodi``/``rodi`` come from the gateway (``fetch_credit_balances``); either
    can be ``None`` when the balance cannot be read or the account is not on
    Forge Cloud. FRODI is the primary reservoir, RODI the fallback.
    """

    frodi: float | None = None
    rodi: float | None = None
    #: Weekly (or monthly, on Free) allotment behind ``frodi``. Used to draw
    #: the usage bar. ``None`` when the gateway did not send it.
    frodi_grant: float | None = None
    #: When the current allotment expires. The composer banner counts down to it.
    frodi_resets_at: datetime | None = None
    plan: str | None = None
    entitlements: ForgeEntitlementsOut | None = None
    #: Typical FRODI cost of one plan task, low and high end. ``None`` off
    #: Forge Cloud (BYOK and self-hosted runs are not billed in FRODI).
    plan_task_frodi: PlanTaskCostOut | None = None


class ProjectCollaboratorOut(BaseModel):
    user_id: UUID | None = None
    email: str
    name: str | None = None
    role: str
    #: ``pending`` until the invitee accepts. ``accepted`` is the only state that
    #: opens the project.
    status: str = "pending"
    frodi_cap_per_cycle: int | None = None
    #: FRODI this collaborator has spent of the owner's balance this cycle
    #: (owner_pays only). None when Cloud is off or the figure is unavailable.
    frodi_used_this_cycle: float | None = None
    invited_at: datetime | None = None
    accepted_at: datetime | None = None

    model_config = {"from_attributes": True}


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8, max_length=128)


class PasswordChangeResponse(BaseModel):
    ok: bool = True
    #: Changing the password revokes every existing session; this re-issues
    #: one for the browser that made the change.
    access_token: str | None = None


class LogoutResponse(BaseModel):
    ok: bool = True


class SettingsOut(BaseModel):
    has_rodium_key: bool
    rodium_key_hint: str | None = None
    default_model: str | None = None


class SettingsUpdate(BaseModel):
    rodium_api_key: str | None = None


class PaymentCountryUpdate(BaseModel):
    iso2: str


class PaymentCountryOut(BaseModel):
    iso2: str | None = None


class EmailPreferencesValues(BaseModel):
    forge_billing: bool = True
    forge_credits: bool = True
    forge_team: bool = True
    forge_product: bool = True
    forge_projects: bool = True


class EmailPreferencesOut(BaseModel):
    #: False when the account has no RodiumAi link or the platform cannot
    #: answer yet. The page then shows `message` instead of the switches.
    available: bool
    reason: str | None = None
    message: str | None = None
    preferences: EmailPreferencesValues | None = None


class EmailPreferencesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    forge_billing: bool | None = None
    forge_credits: bool | None = None
    forge_team: bool | None = None
    forge_product: bool | None = None
    forge_projects: bool | None = None


class RodiumKeyOut(BaseModel):
    configured: bool
    managed: bool = False
    credentials_hint: str | None = None
    supports_test: bool = True


class RodiumKeyUpdate(BaseModel):
    api_key: str | None = None


class RodiumTestRequest(BaseModel):
    rodium_api_key: str | None = None


class RodiumTestResponse(BaseModel):
    ok: bool
    message: str


class RodiumWalletByKeyOut(BaseModel):
    balance_rodi: str | None = None
    provided_total_rodi: str | None = None
    reserved_rodi: str | None = None


class PluginOut(BaseModel):
    id: str
    family: str
    package: str
    version: str | None = None  # patterns-only plugins pin no package
    when_to_use: str
    import_example: str
    forbidden_alternatives: list[str] = Field(default_factory=list)
    installable: bool = True


class PluginFamilyOut(BaseModel):
    id: str
    plugins: list[PluginOut] = Field(default_factory=list)


class PluginsCatalogOut(BaseModel):
    families: list[PluginFamilyOut] = Field(default_factory=list)
    plugins: list[PluginOut] = Field(default_factory=list)


class ProjectCreate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    prompt: str | None = Field(default=None, max_length=8000)
    template_id: str | None = Field(default=None, max_length=64)
    platform: KindId | None = Field(default="web")
    #: Slides only: canvas ratio of the new deck. Absent means 16:9.
    format: Literal["16:9", "4:3", "1:1"] | None = None
    #: A design_system project the caller can open: its tokens dress the new
    #: project (DESIGN.md, and the theme of a deck or codelab).
    design_system_id: UUID | None = None


class ProjectPersonOut(BaseModel):
    name: str | None = None
    email: str
    avatar_url: str | None = None


class ProjectOut(BaseModel):
    id: UUID
    name: str
    slug: str
    status: str
    preview_port: int | None
    preview_running: bool
    public_url: str | None = None
    sites_url: str | None = None
    custom_domain: str | None = None
    custom_domain_status: str | None = None
    template_id: str | None = None
    platform: KindId = "web"
    published_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    has_thumbnail: bool = False
    # mtime of the stored card image (cache buster); None when there is none yet.
    thumbnail_at: int | None = None
    #: ``owner`` for projects you created, otherwise the accepted share role.
    access_role: str = "owner"
    #: Accepted collaborators, for the dashboard avatar stack. Empty when the
    #: project has not been shared.
    collaborators: list[ProjectPersonOut] = Field(default_factory=list)

    model_config = {"from_attributes": True}


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    slug: str | None = Field(default=None, min_length=1, max_length=80)


class ProjectStatsOut(BaseModel):
    slug: str
    status: str
    preview_running: bool
    published: bool
    published_at: datetime | None = None
    sites_url: str | None = None
    created_at: datetime
    updated_at: datetime
    visitors_total: int = 0
    visitors_7d: int = 0
    files_count: int = 0
    messages_count: int = 0
    agent_runs_count: int = 0
    comments_count: int = 0
    storage_bytes: int = 0
    tracking_ready: bool = False


class TemplateOut(BaseModel):
    id: str
    title: str
    description: str
    tags: list[str] = []
    boot_hint: str = ""
    accent: str | None = None
    bg: str | None = None
    preview_url: str | None = None
    # Still image of the card, when the kit ships one; preferred over preview_url.
    preview_image_url: str | None = None
    kind: KindId = "web"
    # Lowest plan that may use the kit on Forge Cloud: None (Free), "starter" or "builder".
    required_plan: Literal["starter", "builder"] | None = None


class KindOut(BaseModel):
    """One project kind and whether this instance offers it (``GET /kinds``)."""

    id: KindId
    engine: str
    editor: str
    exports: list[str] = Field(default_factory=list)
    publish: str
    enabled: bool = False


class IntegrationOut(BaseModel):
    id: str
    name: str
    title: str
    blurb: str
    categories: list[str] = []
    access: Literal["yes"]
    methods: list[str] = []
    docs_url: str | None = None
    badge: str | None = None
    enabled_hint: bool = False
    logo_url: str | None = None
    # Domains of the embed snippet, so the composer can tell the user pasted it.
    embed_hosts: list[str] = []


class IntegrationDetailOut(IntegrationOut):
    guide_md: str = ""
    guide_url: str | None = None


class ChatOut(BaseModel):
    id: UUID
    project_id: UUID
    title: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


class MessageOut(BaseModel):
    id: UUID
    role: str
    content: str
    thinking_text: str | None = None
    steps_json: str | None = None
    file_ops_json: str | None = None
    plan_json: str | None = None
    plan_meta_json: str | None = None
    task_class: str | None = None
    model_slug: str | None = None
    effort_label: str | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class ChatCreate(BaseModel):
    title: str | None = None


DesignSystemSection = Literal[
    "colors", "typography", "spacing", "logo", "iconography", "imagery", "voice", "guidelines", "components"
]


class MessageTarget(BaseModel):
    """What a chat message may change. Absent = the whole project.

    Document kinds (slides): ``slideId`` limits the AI to that slide,
    ``elementId`` to that element. Codelabs: ``stepId`` limits the AI to
    that step.

    React projects (sites, mobile apps): ``route`` is the preview route the
    user is on, ``forgeId`` the ``data-forge-id`` of the selected element
    (``<file>:<line>:<col>``), ``filePath`` an explicit source file. With
    ``restrict`` the server refuses writes outside the selection's files
    (``TARGET_SCOPE`` warnings); the builder resends with ``restrict: false``
    to widen. Unknown keys are ignored.
    """

    model_config = ConfigDict(extra="ignore")

    slideId: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    elementId: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    stepId: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    #: Design system section edited alone (colors, typography, spacing, logo...).
    section: DesignSystemSection | None = None
    route: str | None = Field(default=None, max_length=200)
    forgeId: str | None = Field(default=None, max_length=320)
    filePath: str | None = Field(default=None, max_length=300)
    restrict: bool = False
    #: Pages the user picked in the builder's pages rail: the change applies to
    #: them (a focus for the model, never a write restriction).
    pages: list[str] | None = Field(default=None, max_length=40)

    @field_validator("pages")
    @classmethod
    def _clip_pages(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        out: list[str] = []
        for raw in value:
            item = str(raw or "").strip()[:200]
            if item and item not in out:
                out.append(item)
        return out or None


#: Quick actions of the deck editor (sent with a target) and of the codelab
#: editor (``check_code`` and ``make_files`` need no target).
QuickAction = Literal[
    "shorten", "punchier", "change_layout", "add_visual", "translate", "check_code", "make_files"
]


class SendMessageRequest(BaseModel):
    content: str = Field(min_length=1, max_length=50000)
    mode: str = Field(default="agent", pattern="^(agent|plan)$")
    model: str | None = Field(default=None, max_length=120)
    target: MessageTarget | None = None
    action: QuickAction | None = None
    #: Argument of the action: a layout name for change_layout, a language for translate.
    action_input: str | None = Field(default=None, max_length=64)


class ClarifyAnswersRequest(BaseModel):
    """Answers keyed by question id: a string (option id or free text) for a
    single-choice question, a list of strings for a multiple-choice one.

    Bounded server-side — the payload ends up in LLM prompts, so its size is
    never left to the client.
    """

    answers: dict[str, str | list[str]] = Field(default_factory=dict)

    @field_validator("answers")
    @classmethod
    def _bound_answers(cls, value: dict[str, str | list[str]]) -> dict[str, str | list[str]]:
        if len(value) > 12:
            raise ValueError("too many answers")
        out: dict[str, str | list[str]] = {}
        for key, raw in value.items():
            qid = str(key).strip()[:40]
            if not qid:
                continue
            if isinstance(raw, list):
                if len(raw) > 10:
                    raise ValueError("too many selections")
                items = [str(v).strip()[:500] for v in raw if str(v).strip()]
                if items:
                    out[qid] = items
            else:
                text = str(raw).strip()[:500]
                if text:
                    out[qid] = text
        return out


class ConfirmPlanRequest(BaseModel):
    plan: list[dict] | None = None
    # True = execute only the next pending task, then pause for confirmation.
    step_mode: bool = False


class BranchMessagesRequest(BaseModel):
    from_message_id: UUID
    content: str = Field(min_length=1, max_length=50000)
    mode: str = Field(default="agent", pattern="^(agent|plan)$")
    model: str | None = Field(default=None, max_length=120)
    target: MessageTarget | None = None
    action: QuickAction | None = None
    action_input: str | None = Field(default=None, max_length=64)


class AgentRunOut(BaseModel):
    id: UUID
    status: str
    mode: str
    prompt: str = ""
    plan: list[dict] = Field(default_factory=list)
    plan_meta: dict = Field(default_factory=dict)
    clarify: list[dict] = Field(default_factory=list)

    model_config = {"from_attributes": True}


class FileNode(BaseModel):
    path: str
    type: str  # file | dir
    children: list["FileNode"] | None = None


class FileContent(BaseModel):
    path: str
    content: str
    # Optimistic-concurrency token (short content hash).
    version: str = ""


class PreviewStatus(BaseModel):
    running: bool
    port: int | None = None
    url: str | None = None
    public_url: str | None = None
    mode: str = "babel_runner"
    runner_url: str | None = None
    entry: str = "src/main.tsx"
