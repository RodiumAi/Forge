"""SEO image uploads are judged by their bytes, like the project image upload.

The extension and the Content-Type come from the client; only a real PNG, JPEG or
WebP is processed.
"""

from __future__ import annotations

import asyncio
import uuid
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from PIL import Image

from app.routers import seo as seo_mod


def _image(fmt: str, size=(8, 8)) -> bytes:
    buf = BytesIO()
    mode = "P" if fmt == "GIF" else "RGB"
    Image.new(mode, size).save(buf, format=fmt)
    return buf.getvalue()


class _Upload:
    def __init__(self, body: bytes, filename: str, content_type: str):
        self._body = body
        self.filename = filename
        self.content_type = content_type

    async def read(self, size: int = -1) -> bytes:
        return self._body if size < 0 else self._body[:size]


def _post(project_id, body: bytes, filename: str, content_type: str, monkeypatch, kind: str = "og"):
    monkeypatch.setattr(seo_mod, "_owned", lambda *_a, **_k: SimpleNamespace(id=project_id))
    request = MagicMock()
    request.headers = {}
    return asyncio.run(
        seo_mod.upload_seo_asset(
            project_id=project_id,
            request=request,
            kind=kind,
            file=_Upload(body, filename, content_type),
            user=SimpleNamespace(id=uuid.uuid4()),
            db=MagicMock(),
        )
    )


@pytest.mark.parametrize(
    ("body", "name"),
    [
        (b"<html><script>alert(1)</script></html>", "fake.png"),
        (b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', "logo.png"),
        (b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 10 10\n", "art.png"),
        (b"\x00" * 64, "blank.png"),
    ],
    ids=["html", "svg", "eps", "zeros"],
)
def test_a_file_that_is_not_a_real_image_is_refused_whatever_it_claims(body, name, monkeypatch, project):
    with pytest.raises(HTTPException) as exc:
        _post(uuid.uuid4(), body, name, "image/png", monkeypatch)
    assert exc.value.status_code == 400
    assert "PNG/JPEG/WebP" in str(exc.value.detail)


def test_a_real_image_of_another_format_is_refused(monkeypatch, project):
    with pytest.raises(HTTPException) as exc:
        _post(uuid.uuid4(), _image("GIF"), "anim.png", "image/png", monkeypatch)
    assert exc.value.status_code == 400
    assert "PNG/JPEG/WebP" in str(exc.value.detail)


@pytest.mark.parametrize(
    ("fmt", "name", "mime"),
    [("PNG", "a.png", "image/png"), ("JPEG", "a.jpg", "image/jpeg"), ("WEBP", "a.webp", "image/webp")],
)
def test_real_png_jpeg_and_webp_are_accepted(fmt, name, mime, monkeypatch, project):
    out = _post(uuid.uuid4(), _image(fmt, (64, 40)), name, mime, monkeypatch, kind="og")
    assert out.og_image_path


def test_the_bytes_win_over_a_wrong_extension(monkeypatch, project):
    # A genuine JPEG named .png is fine: what counts is what it is.
    out = _post(uuid.uuid4(), _image("JPEG", (64, 40)), "photo.png", "image/png", monkeypatch, kind="favicon")
    assert out.favicon_path
