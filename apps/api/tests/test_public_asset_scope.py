"""`GET /projects/{id}/public/<path>` serves `public/`, plus raster images elsewhere.

The code pane previews images that sit outside `public/` through the same route, so
images outside it stay reachable; no other kind of file is.
"""

from __future__ import annotations

import uuid
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from PIL import Image

from app.routers import files as files_router
from app.services.filesystem import write_bytes, write_file


def _png() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (2, 2), "orange").save(buf, format="PNG")
    return buf.getvalue()


def _get(project_id, path, monkeypatch):
    monkeypatch.setattr(files_router, "_owned", MagicMock())
    return files_router.get_public_asset(
        project_id=project_id,
        asset_path=path,
        request=SimpleNamespace(headers={}),
        user=SimpleNamespace(id=uuid.uuid4()),
        db=MagicMock(),
    )


def test_an_image_in_public_is_served_inline(project, monkeypatch):
    pid = uuid.uuid4()
    write_bytes(str(pid), "public/logo.png", _png())
    response = _get(pid, "logo.png", monkeypatch)
    assert response.media_type == "image/png"


def test_an_image_outside_public_is_still_served_for_the_code_pane(project, monkeypatch):
    pid = uuid.uuid4()
    write_bytes(str(pid), "src/assets/pic.png", _png())
    response = _get(pid, "src/assets/pic.png", monkeypatch)
    assert response.media_type == "image/png"


@pytest.mark.parametrize("path", ["src/App.tsx", "package.json", "notes/secret.md"])
def test_any_other_file_outside_public_is_not_served(path, project, monkeypatch):
    pid = uuid.uuid4()
    write_file(str(pid), path, "secret")
    with pytest.raises(HTTPException) as exc:
        _get(pid, path, monkeypatch)
    assert exc.value.status_code == 404


def test_a_non_image_in_public_keeps_downloading(project, monkeypatch):
    pid = uuid.uuid4()
    write_file(str(pid), "public/robots.txt", "User-agent: *")
    response = _get(pid, "robots.txt", monkeypatch)
    assert response.media_type == "application/octet-stream"
    assert "attachment" in response.headers["content-disposition"]
