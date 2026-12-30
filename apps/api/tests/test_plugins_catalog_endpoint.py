"""GET /plugins must serve the whole catalog, patterns-only entries included."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.plugins_catalog import PLUGINS
from app.routers import plugins


def test_list_plugins_includes_patterns_only_entries() -> None:
    app = FastAPI()
    app.include_router(plugins.router)

    res = TestClient(app).get("/plugins")

    assert res.status_code == 200
    by_id = {p["id"]: p for p in res.json()["plugins"]}
    assert len(by_id) == len(PLUGINS)
    assert by_id["shadcn-patterns"]["version"] is None
    assert by_id["lucide"]["version"]
