"""Who may pick the model of a message, and which models they are offered.

Forge Cloud: the plan decides. BYOK (no plan, the user's own key pays): the list is
what the key reaches, narrowed to the Forge catalogue.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import httpx
import pytest

from app.models import ModelCatalog, UserSettings
from app.routers import chats
from app.services import model_choice, rodium
from app.services.llm import RodiumError
from app.services.orchestration.router import Route


class FakeQuery:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, *_a, **_k):
        return self

    def order_by(self, *_a, **_k):
        return self

    def all(self):
        return list(self.rows)


class FakeDb:
    """`get` answers by model class, `query` returns the catalogue rows it was given."""

    def __init__(self, *, key: str | None = None, catalogue=()):
        self.settings = SimpleNamespace(rodium_api_key_encrypted=key) if key is not None else None
        self.catalogue = list(catalogue)

    def get(self, model, key):
        if model is UserSettings:
            return self.settings
        if model is ModelCatalog:
            return next((row for row in self.catalogue if row.slug == key), None)
        return None

    def query(self, _model):
        return FakeQuery(self.catalogue)


def _row(slug: str, tier: str = "primary", status: str = "active", role: str = "text"):
    return SimpleNamespace(slug=slug, tier=tier, status=status, role=role)


USER = SimpleNamespace(id=uuid.uuid4())

CATALOGUE = [
    _row("anthropic/claude-sonnet-5-5", "escalation"),
    _row("google/gemini-3-7-flash", "primary"),
    _row("openai/gpt-6-luna", "primary"),
]


def _lane(monkeypatch, *, cloud: bool, plan=None, reachable=None, key_error: RodiumError | None = None):
    monkeypatch.setattr(model_choice, "entitlements_apply", lambda _user: cloud)
    monkeypatch.setattr(model_choice, "get_entitlements", lambda _db, _user: plan)
    monkeypatch.setattr(model_choice, "decrypt_secret", lambda token: f"key-{token}")

    async def fake_fetch(api_key, locale="fr"):
        fake_fetch.keys.append(api_key)
        if key_error is not None:
            raise key_error
        return frozenset(reachable or ())

    fake_fetch.keys = []
    monkeypatch.setattr(model_choice, "fetch_accessible_model_slugs", fake_fetch)
    return fake_fetch


def _run(coro):
    return asyncio.run(coro)


# -- who may pick ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        (SimpleNamespace(model_selection=True), True),
        (SimpleNamespace(model_selection=False), False),
        (None, False),
    ],
)
def test_on_forge_cloud_the_plan_decides(monkeypatch, plan, expected):
    _lane(monkeypatch, cloud=True, plan=plan)
    # A pasted key never opens model choice for an account Forge bills.
    db = FakeDb(key="pasted")
    assert model_choice.can_pick_model(db, USER, plan) is expected


def test_a_known_plan_decides_without_looking_at_the_account(monkeypatch):
    # A plan row only exists for a Cloud account: the user object is not read at all.
    monkeypatch.setattr(
        model_choice, "entitlements_apply", lambda _user: (_ for _ in ()).throw(AssertionError("not asked"))
    )
    assert model_choice.can_pick_model(FakeDb(), object(), SimpleNamespace(model_selection=True)) is True
    assert model_choice.can_pick_model(FakeDb(), object(), SimpleNamespace(model_selection=False)) is False


def test_a_byok_account_may_pick_without_a_plan(monkeypatch):
    _lane(monkeypatch, cloud=False)
    assert model_choice.can_pick_model(FakeDb(key="pasted"), USER, None) is True


def test_without_a_plan_and_without_a_key_nobody_picks(monkeypatch):
    _lane(monkeypatch, cloud=False)
    assert model_choice.can_pick_model(FakeDb(), USER, None) is False
    assert model_choice.can_pick_model(FakeDb(key=""), USER, None) is False


# -- what they are offered --------------------------------------------------------


def test_a_plan_lists_the_catalogue_models_of_its_tiers(monkeypatch):
    plan = SimpleNamespace(model_selection=True, allowed_model_tiers='["primary"]')
    _lane(monkeypatch, cloud=True, plan=plan)
    out = _run(model_choice.selectable_models(FakeDb(catalogue=CATALOGUE), USER, "fr"))
    assert out.selectable is True and out.own_key is False
    assert out.slugs == ["google/gemini-3-7-flash", "openai/gpt-6-luna"]


def test_a_plan_without_model_choice_gets_auto_only(monkeypatch):
    _lane(monkeypatch, cloud=True, plan=SimpleNamespace(model_selection=False))
    out = _run(model_choice.selectable_models(FakeDb(catalogue=CATALOGUE), USER, "fr"))
    assert out.selectable is False and out.slugs == []


def test_a_byok_account_gets_what_its_key_reaches_within_the_forge_catalogue(monkeypatch):
    # The gateway also lists a model Forge does not allow; the Forge catalogue narrows it.
    fetch = _lane(
        monkeypatch,
        cloud=False,
        reachable={"google/gemini-3-7-flash", "mistral/not-in-forge", "anthropic/claude-sonnet-5-5"},
    )
    out = _run(model_choice.selectable_models(FakeDb(key="tok", catalogue=CATALOGUE), USER, "fr"))
    assert out.selectable is True and out.own_key is True
    assert out.slugs == ["anthropic/claude-sonnet-5-5", "google/gemini-3-7-flash"]
    assert fetch.keys == ["key-tok"]


def test_a_provided_credit_key_sees_fewer_models(monkeypatch):
    _lane(monkeypatch, cloud=False, reachable={"google/gemini-3-7-flash"})
    out = _run(model_choice.selectable_models(FakeDb(key="tok", catalogue=CATALOGUE), USER, "fr"))
    assert out.slugs == ["google/gemini-3-7-flash"]


def test_no_tier_allowlist_applies_to_a_byok_account(monkeypatch):
    _lane(monkeypatch, cloud=False, reachable={row.slug for row in CATALOGUE})
    out = _run(model_choice.selectable_models(FakeDb(key="tok", catalogue=CATALOGUE), USER, "fr"))
    assert len(out.slugs) == 3


def test_a_rejected_key_gets_auto_only(monkeypatch):
    _lane(monkeypatch, cloud=False, key_error=RodiumError("bad key", 401))
    out = _run(model_choice.selectable_models(FakeDb(key="tok", catalogue=CATALOGUE), USER, "fr"))
    assert out.selectable is False and out.slugs == [] and out.own_key is True


def test_a_gateway_failure_is_raised_so_the_browser_keeps_its_choice(monkeypatch):
    _lane(monkeypatch, cloud=False, key_error=RodiumError("down", 503))
    with pytest.raises(RodiumError):
        _run(model_choice.selectable_models(FakeDb(key="tok", catalogue=CATALOGUE), USER, "fr"))


def test_no_key_means_nothing_to_offer(monkeypatch):
    fetch = _lane(monkeypatch, cloud=False, reachable={"google/gemini-3-7-flash"})
    out = _run(model_choice.selectable_models(FakeDb(catalogue=CATALOGUE), USER, "fr"))
    assert out.selectable is False and out.slugs == []
    assert fetch.keys == []


# -- the model of a message --------------------------------------------------------


def _route(model: str = "google/gemini-3-7-flash", tier: str = "primary") -> Route:
    return Route("deck.generate", model, tier, "effort")


def _message_route(monkeypatch, db, requested, *, cloud: bool, plan=None, route=None):
    import app.services.entitlements as entitlements

    monkeypatch.setattr(model_choice, "entitlements_apply", lambda _user: cloud)
    monkeypatch.setattr(entitlements, "get_entitlements", lambda _db, _user: plan)
    return chats._route_for_request(route or _route(), db, USER, requested)


def test_a_byok_pick_is_used_in_every_kind_of_project(monkeypatch):
    db = FakeDb(key="tok", catalogue=CATALOGUE)
    routed = _message_route(monkeypatch, db, "anthropic/claude-sonnet-5-5", cloud=False)
    assert routed.model == "anthropic/claude-sonnet-5-5"


def test_a_pick_outside_the_forge_catalogue_is_ignored_for_byok(monkeypatch):
    db = FakeDb(key="tok", catalogue=CATALOGUE)
    routed = _message_route(monkeypatch, db, "mistral/not-in-forge", cloud=False)
    assert routed.model == "google/gemini-3-7-flash"


def test_an_inactive_catalogue_model_is_ignored(monkeypatch):
    db = FakeDb(key="tok", catalogue=[_row("openai/old", status="retired")])
    routed = _message_route(monkeypatch, db, "openai/old", cloud=False)
    assert routed.model == "google/gemini-3-7-flash"


def test_auto_keeps_the_routed_model(monkeypatch):
    db = FakeDb(key="tok", catalogue=CATALOGUE)
    for requested in (None, "", "auto", "AUTO"):
        assert _message_route(monkeypatch, db, requested, cloud=False).model == "google/gemini-3-7-flash"


def test_a_plan_without_model_choice_ignores_the_pick_even_with_a_pasted_key(monkeypatch):
    db = FakeDb(key="tok", catalogue=CATALOGUE)
    plan = SimpleNamespace(model_selection=False, allowed_model_tiers=None, priority_generation=True)
    routed = _message_route(monkeypatch, db, "anthropic/claude-sonnet-5-5", cloud=True, plan=plan)
    assert routed.model == "google/gemini-3-7-flash"


def test_a_plan_with_model_choice_still_picks(monkeypatch):
    db = FakeDb(catalogue=CATALOGUE)
    plan = SimpleNamespace(model_selection=True, allowed_model_tiers=None, priority_generation=True)
    routed = _message_route(monkeypatch, db, "anthropic/claude-sonnet-5-5", cloud=True, plan=plan)
    assert routed.model == "anthropic/claude-sonnet-5-5"


def test_image_routes_are_never_swapped(monkeypatch):
    db = FakeDb(key="tok", catalogue=CATALOGUE)
    image = Route("image.generate", "openai/gpt-image-2", "primary", "effort", is_image=True)
    routed = _message_route(monkeypatch, db, "anthropic/claude-sonnet-5-5", cloud=False, route=image)
    assert routed.model == "openai/gpt-image-2"


# -- the key's model list ------------------------------------------------------------


def test_the_gateway_list_drops_models_that_are_switched_off():
    payload = {
        "data": [
            {"id": "google/gemini-3-7-flash", "rodiumai_status": "available"},
            {"id": "openai/old", "rodiumai_status": "unavailable"},
            {"id": "openai/gpt-6-luna"},
            {"id": ""},
            {"object": "model"},
            "junk",
        ]
    }
    assert rodium.accessible_slugs_from_payload(payload) == {"google/gemini-3-7-flash", "openai/gpt-6-luna"}


@pytest.mark.parametrize("payload", [None, [], {}, {"data": "nope"}])
def test_a_malformed_list_offers_nothing(payload):
    assert rodium.accessible_slugs_from_payload(payload) == frozenset()


class _FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = str(body)

    def json(self):
        return self._body


def _gateway(monkeypatch, response: _FakeResponse | Exception):
    calls: list[dict] = []

    class FakeClient:
        def __init__(self, *_a, **_k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def get(self, url, headers=None):
            calls.append({"url": url, "headers": headers})
            if isinstance(response, Exception):
                raise response
            return response

    monkeypatch.setattr(rodium.httpx, "AsyncClient", FakeClient)
    rodium._accessible_cache.clear()
    return calls


def test_the_list_is_asked_with_the_users_key_and_reused_for_a_minute(monkeypatch):
    calls = _gateway(monkeypatch, _FakeResponse(200, {"data": [{"id": "google/gemini-3-7-flash"}]}))
    first = _run(rodium.fetch_accessible_model_slugs("rd_sk_abc"))
    second = _run(rodium.fetch_accessible_model_slugs("rd_sk_abc"))
    assert first == second == {"google/gemini-3-7-flash"}
    assert len(calls) == 1
    assert calls[0]["headers"] == {"Authorization": "Bearer rd_sk_abc"}
    # Another key is another list.
    _run(rodium.fetch_accessible_model_slugs("rd_sk_other"))
    assert len(calls) == 2


@pytest.mark.parametrize("status", [401, 403])
def test_a_bad_key_raises_with_its_status(monkeypatch, status):
    _gateway(monkeypatch, _FakeResponse(status, {}))
    with pytest.raises(RodiumError) as err:
        _run(rodium.fetch_accessible_model_slugs("rd_sk_abc"))
    assert err.value.status_code == status


def test_a_gateway_error_is_not_cached(monkeypatch):
    calls = _gateway(monkeypatch, _FakeResponse(503, {}))
    for _ in range(2):
        with pytest.raises(RodiumError):
            _run(rodium.fetch_accessible_model_slugs("rd_sk_abc"))
    assert len(calls) == 2


def test_a_network_error_becomes_a_502(monkeypatch):
    _gateway(monkeypatch, httpx.ConnectTimeout("slow"))
    with pytest.raises(RodiumError) as err:
        _run(rodium.fetch_accessible_model_slugs("rd_sk_abc"))
    assert err.value.status_code == 502
