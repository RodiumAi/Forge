import logging
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import get_current_user, get_media_user
from app.config import get_settings
from app.db import get_db
from app.errors import SitesError
from app.i18n import resolve_locale, t
from app.models import Project, User
from app.providers.objects import get_object_store
from app.schemas import FileContent, FileNode
from app.services import history
from app.services.asset_storage import (
    asset_display_name,
    get_project_asset,
    get_project_asset_by_public_url,
    is_private_upload_url,
    list_project_assets,
    materialize_asset_to_public,
    sniff_raster,
    upload_project_asset,
)
from app.services.filesystem import (
    BinaryFileError,
    content_version,
    delete_file,
    file_tree,
    read_file,
    rename_path,
    safe_resolve,
    write_file,
)
from app.services.project_access import accessible_project
from app.services.visual_edit import apply_visual_text_edit
from app.services.visual_image import apply_visual_image_replace

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects", tags=["files"])

IMAGE_TYPES = {
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/webp",
    "image/gif",
    # SVG omitted: browsers execute embedded <script> when opened as a document
    # (Stored XSS). Raster formats only — align with SEO upload allowlist.
    "image/x-icon",
    "image/vnd.microsoft.icon",
    "image/ico",
}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico"}

# Canonical, server-derived Content-Type per real (Pillow-decoded) format. The
# client-supplied Content-Type is never trusted for storage or serving: a
# text/html body named `evil.png` would otherwise be stored and re-served as
# text/html, and the browser would render the embedded <script> (Stored XSS).
# Types safe to serve `inline`. Anything else — SVG, text/html, or a stale
# client-supplied type on a row uploaded before byte-validation — is sent as a
# download so the browser never renders it as a document.
_INLINE_SAFE_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
        "image/x-icon",
    }
) | {
    "image/vnd.microsoft.icon",
    "image/ico",
}


def _is_svg_payload(*, name: str = "", content_type: str = "") -> bool:
    ctype = (content_type or "").lower()
    lower = (name or "").lower()
    return "svg" in ctype or lower.endswith(".svg") or ctype == "image/svg+xml"


def _sniff_raster_content_type(body: bytes) -> str | None:
    """Return the canonical Content-Type for `body` iff it is a real raster image.

    Decodes the actual bytes with Pillow and maps the detected format to a fixed
    allowlist. Anything Pillow cannot decode as one of these formats — HTML, SVG,
    a renamed script, a truncated file — returns None, regardless of the
    filename extension or the client-declared Content-Type.
    """
    verified = sniff_raster(body)
    return verified[0] if verified else None


def _download_response_headers(filename: str, *, cache_control: str) -> dict[str, str]:
    """Force a download so the browser never renders the body as a document."""
    safe = (filename or "download").replace('"', "").replace("\n", "").replace("\r", "")
    return {
        "Cache-Control": cache_control,
        "Content-Disposition": f'attachment; filename="{safe}"',
        "X-Content-Type-Options": "nosniff",
    }


class FileWriteRequest(BaseModel):
    path: str = Field(min_length=1, max_length=500)
    content: str = Field(default="", max_length=2_000_000)
    # Version loaded by the client; empty means "force write".
    version: str = Field(default="", max_length=64)


class FileUploadResponse(BaseModel):
    ok: bool = True
    object_id: str
    object_key: str
    public_url: str
    content_type: str
    name: str
    # Legacy fields for older clients
    path: str = ""
    public_path: str = ""


class ProjectAssetOut(BaseModel):
    id: str
    name: str
    public_url: str
    content_type: str
    byte_size: int
    object_key: str
    created_at: str


class VisualEditRequest(BaseModel):
    old_text: str = Field(min_length=1, max_length=4000)
    new_text: str = Field(default="", max_length=4000)
    # data-forge-id of the edited element (`<file>:<line>:<col>`): pins the edit.
    forge_id: str | None = Field(default=None, max_length=320)


class VisualEditResponse(BaseModel):
    ok: bool = True
    path: str
    occurrences: int = 1


class VisualImageRequest(BaseModel):
    old_src: str = Field(min_length=1, max_length=2000)
    new_public_path: str = Field(min_length=1, max_length=2000)
    # Stored-upload id: the API copies the bytes into the project's public/
    # and writes a relative /images/... src instead of an object-store URL.
    object_id: UUID | None = None
    # data-forge-id of the selected <img>: pins the replacement to it.
    forge_id: str | None = Field(default=None, max_length=320)


class VisualImageResponse(BaseModel):
    ok: bool = True
    path: str
    occurrences: int = 1


def _owned(
    db: Session,
    user: User,
    project_id: UUID,
    locale: str = "fr",
    *,
    require_edit: bool = False,
) -> Project:
    return accessible_project(db, user, project_id, locale, require_edit=require_edit)


@router.get("/{project_id}/files", response_model=list[FileNode])
def get_tree(
    project_id: UUID,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[FileNode]:
    _owned(db, user, project_id, resolve_locale(request))
    return file_tree(str(project_id))


@router.get("/{project_id}/files/content", response_model=FileContent)
def get_file_content(
    project_id: UUID,
    path: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> FileContent:
    locale = resolve_locale(request)
    _owned(db, user, project_id, locale)
    try:
        content = read_file(str(project_id), path)
    except BinaryFileError as exc:
        raise HTTPException(
            status_code=415,
            detail=t("file_binary", locale),  # type: ignore[arg-type]
        ) from exc
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=t("file_not_found", locale)) from exc
    return FileContent(
        path=path,
        content=content,
        version=content_version(str(project_id), path),
    )


@router.put("/{project_id}/files/content", response_model=FileContent)
def put_file_content(
    project_id: UUID,
    body: FileWriteRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> FileContent:
    locale = resolve_locale(request)
    _owned(db, user, project_id, locale, require_edit=True)
    path = body.path.strip().lstrip("/")
    if not path or ".." in path.split("/"):
        raise HTTPException(status_code=400, detail=t("file_not_found", locale))

    # Optimistic concurrency: the agent writes to the same files, and the editor
    # holds an in-memory copy. Without this check a save silently discarded
    # whatever was written under it.
    if body.version:
        current = content_version(str(project_id), path)
        if current and current != body.version:
            raise HTTPException(
                status_code=409,
                detail=t("file_conflict", locale),  # type: ignore[arg-type]
            )

    try:
        actor_name = (getattr(user, "name", None) or "").strip() or getattr(user, "email", None)
        history.snapshot(
            str(project_id),
            f"before manual edit: {path}",
            actor=(actor_name, getattr(user, "email", None)),
        )
        write_file(str(project_id), path, body.content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return FileContent(
        path=path,
        content=body.content,
        version=content_version(str(project_id), path),
    )


class FileRenameRequest(BaseModel):
    from_path: str = Field(min_length=1, max_length=500)
    to_path: str = Field(min_length=1, max_length=500)


@router.post("/{project_id}/files/rename", response_model=dict)
def rename_file(
    project_id: UUID,
    body: FileRenameRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    locale = resolve_locale(request)
    _owned(db, user, project_id, locale, require_edit=True)
    src = body.from_path.strip().lstrip("/")
    dst = body.to_path.strip().lstrip("/")
    if not src or not dst or ".." in src.split("/") or ".." in dst.split("/"):
        raise HTTPException(status_code=400, detail=t("file_not_found", locale))
    if src == dst:
        return {"ok": True, "path": dst}
    try:
        history.snapshot(str(project_id), f"before rename: {src} -> {dst}")
        rename_path(str(project_id), src, dst)
    except FileExistsError as exc:
        raise HTTPException(
            status_code=409,
            detail=t("file_exists", locale),  # type: ignore[arg-type]
        ) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=t("file_not_found", locale)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "path": dst}


@router.get("/{project_id}/public/{asset_path:path}", include_in_schema=False)
def get_public_asset(
    project_id: UUID,
    asset_path: str,
    request: Request,
    user: User = Depends(get_media_user),
    db: Session = Depends(get_db),
) -> Response:
    """Serve a file from the project's `public/` folder (favicon, OG image...).

    A verified raster image elsewhere in the project is served too (the code pane
    previews them); any other file outside `public/` is not.

    These used to be reachable through the Vite preview proxy at
    /preview/{id}/<file>; that proxy is gone, so favicon and SEO previews in the
    builder pointed at a dead route. Auth rides the `?access_token=` support so
    the URL works directly in an <img src>.
    """
    locale = resolve_locale(request)
    _owned(db, user, project_id, locale)

    rel = asset_path.strip().lstrip("/")
    if not rel or ".." in rel.split("/"):
        raise HTTPException(status_code=404, detail=t("file_not_found", locale))

    candidates = [f"public/{rel}", rel]
    for candidate in candidates:
        try:
            resolved = safe_resolve(str(project_id), candidate)
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            body = resolved.read_bytes()
            verified = sniff_raster(body)
            if verified is None:
                if candidate == rel and not rel.startswith("public/"):
                    continue  # outside public/: images only, never an arbitrary file
                return Response(
                    content=body,
                    media_type="application/octet-stream",
                    headers=_download_response_headers(resolved.name, cache_control="no-cache"),
                )
            return Response(
                content=body,
                media_type=verified[0],
                headers={
                    "Cache-Control": "no-cache",
                    "X-Content-Type-Options": "nosniff",
                },
            )

    raise HTTPException(status_code=404, detail=t("file_not_found", locale))


@router.delete("/{project_id}/files")
def remove_file(
    project_id: UUID,
    path: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    locale = resolve_locale(request)
    _owned(db, user, project_id, locale, require_edit=True)
    rel = path.strip().lstrip("/")
    try:
        history.snapshot(str(project_id), f"before delete: {rel}")
        delete_file(str(project_id), rel)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "path": rel}


@router.get("/{project_id}/assets", response_model=list[ProjectAssetOut])
def list_assets(
    project_id: UUID,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[ProjectAssetOut]:
    _owned(db, user, project_id, resolve_locale(request))
    rows = list_project_assets(db, project_id)
    return [
        ProjectAssetOut(
            id=str(row.id),
            name=asset_display_name(row.object_key),
            public_url=row.public_url,
            content_type=row.content_type,
            byte_size=int(row.byte_size or 0),
            object_key=row.object_key,
            created_at=row.created_at.isoformat() if row.created_at else "",
        )
        for row in rows
    ]


def _presigned_asset_url(row, *, force_download: bool = False) -> str:
    store = get_object_store()
    bucket = store.bucket_uploads or get_settings().aws_s3_bucket
    if not bucket:
        if force_download:
            raise HTTPException(status_code=503, detail="Safe asset download unavailable")
        return row.public_url
    try:
        return store.presign_get(
            bucket,
            row.object_key,
            expires=3600,
            download_name=asset_display_name(row.object_key) if force_download else None,
        )
    except Exception as exc:
        if force_download:
            # A raw public URL would reflect the object's legacy Content-Type
            # and could render HTML/SVG. Fail closed when response overrides
            # cannot be signed.
            raise HTTPException(
                status_code=503,
                detail="Safe asset download unavailable",
            ) from exc
        return row.public_url


@router.get("/{project_id}/assets/{object_id}")
def redirect_asset(
    project_id: UUID,
    object_id: UUID,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    _owned(db, user, project_id, resolve_locale(request))
    row = get_project_asset(db, project_id, object_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    return RedirectResponse(
        # This endpoint cannot inspect the bytes before redirecting. Always
        # override object metadata so legacy objects that falsely claim a safe
        # raster Content-Type cannot become inline HTML/SVG.
        url=_presigned_asset_url(row, force_download=True),
        status_code=302,
    )


@router.get("/{project_id}/assets/{object_id}/content")
def stream_asset_content(
    project_id: UUID,
    object_id: UUID,
    request: Request,
    user: User = Depends(get_media_user),
    db: Session = Depends(get_db),
) -> Response:
    """Authenticated asset body for <img src> (Bearer or ?access_token=)."""
    _owned(db, user, project_id, resolve_locale(request))
    row = get_project_asset(db, project_id, object_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    store = get_object_store()
    bucket = store.bucket_uploads or get_settings().aws_s3_bucket
    if not bucket:
        raise HTTPException(status_code=503, detail="Object store not configured")
    try:
        obj = store.internal.get_object(Bucket=bucket, Key=row.object_key)
        body = obj["Body"].read()
    except Exception:
        # Without the bytes we cannot verify a legacy object's real format.
        # Signed response overrides make this a download regardless of stored
        # metadata, including rows that falsely claim image/png.
        return RedirectResponse(
            url=_presigned_asset_url(row, force_download=True),
            status_code=302,
        )
    display = asset_display_name(row.object_key)
    verified_type = _sniff_raster_content_type(body)
    if verified_type is None or (row.content_type or "").lower() not in _INLINE_SAFE_TYPES:
        # SVG, or any type we will not render inline. Rows uploaded before
        # byte-validation may still contain attacker-controlled bytes even if
        # their metadata claims image/png.
        return Response(
            content=body,
            media_type="application/octet-stream",
            headers=_download_response_headers(display, cache_control="private, max-age=300"),
        )
    return Response(
        content=body,
        media_type=verified_type,
        headers={
            "Cache-Control": "private, max-age=300",
            "Content-Disposition": f'inline; filename="{display}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


#: Site assets (logo, images placed in the site) keep 8 MB.
MAX_ASSET_UPLOAD_BYTES = 8 * 1024 * 1024
#: Images attached to a chat prompt: larger mockups failed the generation.
MAX_PROMPT_UPLOAD_BYTES = 6 * 1024 * 1024


@router.post("/{project_id}/files/upload", response_model=FileUploadResponse)
async def upload_project_image(
    project_id: UUID,
    request: Request,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    purpose: Annotated[Literal["asset", "prompt"], Query()] = "asset",
) -> FileUploadResponse:
    locale = resolve_locale(request)
    project = _owned(db, user, project_id, locale, require_edit=True)
    filename = (file.filename or "image.png").replace("\\", "/").split("/")[-1]
    # Read one byte past the limit: enough to detect "too large" without ever
    # buffering an attacker-sized body in memory.
    limit = MAX_PROMPT_UPLOAD_BYTES if purpose == "prompt" else MAX_ASSET_UPLOAD_BYTES
    body = await file.read(limit + 1)
    if len(body) > limit:
        raise HTTPException(status_code=400, detail=f"Image too large (max {limit // (1024 * 1024)} MB)")
    # Validate the actual bytes, never the extension or the client-declared
    # Content-Type: both are attacker-controlled, and trusting them let a
    # text/html body dressed as `evil.png` be stored and re-served as text/html
    # (Stored XSS). The stored type is derived from what the bytes really are.
    verified = sniff_raster(body)
    if verified is None:
        raise HTTPException(
            status_code=400,
            detail="Only image files are allowed (PNG, JPEG, WebP, GIF, ICO).",
        )
    verified_type, verified_extension = verified
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    safe_stem = "".join(c if c.isalnum() or c in "-_" else "-" for c in stem).strip("-_")
    safe = f"{safe_stem or 'image'}{verified_extension}"
    try:
        row = upload_project_asset(
            db,
            user=user,
            project=project,
            body=body,
            filename=safe,
            content_type=verified_type,
        )
    except SitesError:
        raise
    except Exception as exc:
        # Storage errors name internal hosts and keys: log them, show a plain sentence.
        logger.exception("project image upload failed", extra={"project_id": str(project.id)})
        raise SitesError(503, "UPLOAD_FAILED", t("upload_failed", locale)) from exc
    name = asset_display_name(row.object_key)
    return FileUploadResponse(
        object_id=str(row.id),
        object_key=row.object_key,
        public_url=row.public_url,
        content_type=row.content_type,
        name=name,
        path=row.object_key,
        public_path=row.public_url,
    )


def _ambiguous_detail(base: str, exc: BaseException) -> str:
    """Append the concrete reason so the user knows why the edit was refused."""
    from app.services.source_edit import AmbiguousMatch

    if not isinstance(exc, AmbiguousMatch):
        return base
    where = ", ".join(exc.candidates[:3])
    if len(exc.candidates) > 3:
        where += f" (+{len(exc.candidates) - 3})"
    return f"{base} — {exc}. {where}" if where else f"{base} — {exc}."


@router.post("/{project_id}/visual-edit", response_model=VisualEditResponse)
def visual_edit_text(
    project_id: UUID,
    body: VisualEditRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> VisualEditResponse:
    locale = resolve_locale(request)
    _owned(db, user, project_id, locale, require_edit=True)
    # Visual edits rewrite source files just like the agent does; without a
    # checkpoint they were the only irreversible mutation in the product.
    history.snapshot(str(project_id), "before visual text edit")
    try:
        result = apply_visual_text_edit(str(project_id), body.old_text, body.new_text, forge_id=body.forge_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=t("visual_edit_invalid", locale)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=t("visual_edit_not_found", locale)) from exc
    except LookupError as exc:
        raise HTTPException(
            status_code=409,
            detail=_ambiguous_detail(t("visual_edit_ambiguous", locale), exc),
        ) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:300]) from exc
    return VisualEditResponse(ok=True, path=result.path, occurrences=result.occurrences)


@router.post("/{project_id}/visual-image", response_model=VisualImageResponse)
def visual_edit_image(
    project_id: UUID,
    body: VisualImageRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> VisualImageResponse:
    locale = resolve_locale(request)
    _owned(db, user, project_id, locale, require_edit=True)
    history.snapshot(str(project_id), "before visual image replace")
    new_path = body.new_public_path
    # The uploads bucket is private: writing its URL into JSX gives AccessDenied
    # in the preview and breaks publish/export. Always materialize into
    # public/images/ and reference with a relative /images/... src.
    object_id = body.object_id
    if object_id is None and is_private_upload_url(body.new_public_path):
        row = get_project_asset_by_public_url(db, project_id, body.new_public_path)
        if row is not None:
            object_id = row.id
    if object_id is not None:
        try:
            new_path = materialize_asset_to_public(db, project_id, object_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Asset not found") from exc
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)[:300]) from exc
    elif is_private_upload_url(body.new_public_path):
        raise HTTPException(
            status_code=400,
            detail="Private upload URL cannot be used as image src — re-upload or pass object_id",
        )
    try:
        result = apply_visual_image_replace(
            str(project_id),
            body.old_src,
            new_path,
            forge_id=body.forge_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)[:200]) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=t("visual_image_not_found", locale)) from exc
    except LookupError as exc:
        raise HTTPException(
            status_code=409,
            detail=_ambiguous_detail(t("visual_image_ambiguous", locale), exc),
        ) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:300]) from exc
    return VisualImageResponse(ok=True, path=result.path, occurrences=result.occurrences)
