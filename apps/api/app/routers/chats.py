import json
import logging
import re
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.config import get_settings
from app.db import SessionLocal, get_db
from app.i18n import resolve_locale, t
from app.models import AgentRun, Chat, Message, Project, ProjectCollaborator, User
from app.schemas import (
    AgentRunOut,
    BranchMessagesRequest,
    ClarifyAnswersRequest,
    ConfirmPlanRequest,
    MessageOut,
    SendMessageRequest,
)
from app.services.apply_writes import (
    apply_validated_writes_async,
    brand_change_requested,
    rules_change_requested,
    split_deletes_in_scope,
)
from app.services.attachments import extract_image_urls
from app.services.capabilities import require_rodi_for_paid_capability
from app.services.codelab import chat_entry as codelab_chat
from app.services.deck_ai import chat_entry as deck_chat
from app.services.edit_target import ResolvedTarget, resolve_target, target_instruction
from app.services.filesystem import delete_file, list_files
from app.services.llm import (
    RodiumError,
    error_code_for,
    is_transient_network_error,
    stream_chat_completion,
    stream_with_continuation,
    user_error_message,
)
from app.services.orchestration.cancel import clear_cancelled, is_cancelled, mark_cancelled
from app.services.orchestration.context import build_llm_messages
from app.services.orchestration.dispatcher import edit_failure_findings, notice_sse
from app.services.orchestration.images import generate_project_image
from app.services.orchestration.plan_persist import (
    persist_assistant as _persist_assistant,
)
from app.services.orchestration.plan_persist import (
    record_run_outcome,
)
from app.services.orchestration.plan_worker import iter_run_event_sse, spawn_plan_job
from app.services.orchestration.planner import (
    assess_prompt_clarity,
    build_clarify_questions_llm,
    build_final_brief,
    build_plan,
    clarity_gauge_eligible,
    effort_label,
    format_answers_for_prompt,
    needs_clarify,
)
from app.services.orchestration.router import (
    classify_and_route,
    fallback_model,
    has_reference_attachments,
    strip_attachment_noise,
)
from app.services.orchestration.stale_runs import expire_if_stale
from app.services.plan_models import bind_plan_models
from app.services.rodium_generation import resolve_generation_auth
from app.services.sse import with_sse_heartbeats
from app.services.tags import op_text, parse_forge_tags
from app.services.text_plain import build_run_summary, to_plain_text
from app.services.url_capture import enrich_prompt_with_site_url_captures

router = APIRouter(tags=["chats"])
logger = logging.getLogger(__name__)


def _can_access_project(db: Session, user: User, project: Project, *, require_edit: bool = False) -> bool:
    """Owner, or an invited collaborator on a shared project (Canva-style).

    ``require_edit`` reserves the turns that make the agent write (and bill the
    owner) for the owner and editors; viewers keep read access to the chat.
    """
    if project.user_id == user.id:
        return True
    from app.models import ProjectCollaborator

    row = db.get(ProjectCollaborator, (project.id, user.id))
    if row is None or row.accepted_at is None:
        return False
    return not require_edit or row.role == "editor"


def _apply_tier_entitlements(route, cached):
    """Enforce plan model-tier entitlements on a route.

    The strong-model escalation (Claude) requires ``priority_generation`` and,
    when a tier allowlist is set, membership in it. When not permitted the route
    is downgraded to the platform default (primary) model rather than refused —
    image tasks are never downgraded (that would break generation).
    """
    from dataclasses import replace

    if cached is None or getattr(route, "is_image", False):
        return route
    allowed = None
    if getattr(cached, "allowed_model_tiers", None):
        try:
            parsed = json.loads(cached.allowed_model_tiers)
            allowed = parsed if isinstance(parsed, list) else None
        except Exception:
            allowed = None
    tier_blocked = allowed is not None and route.tier not in allowed
    escalation_blocked = route.tier == "escalation" and not bool(
        getattr(cached, "priority_generation", False)
    )
    if tier_blocked or escalation_blocked:
        # The admin override, not the raw .env value: plain ``default_model``
        # ignores the Default models page and fell back to a hardcoded slug.
        return replace(route, model=get_settings().effective_default_model, tier="primary")
    return route


def _route_for_request(route, db: Session, user: User, requested: str | None):
    """Auto keeps the routed model. An explicit pick is used on plans that allow it, and for a BYOK account."""
    from dataclasses import replace

    from app.models import ModelCatalog
    from app.services.entitlements import get_entitlements
    from app.services.model_choice import can_pick_model

    cached = get_entitlements(db, user)
    slug = (requested or "").strip()
    if (
        slug
        and slug.lower() != "auto"
        and can_pick_model(db, user, cached)
        and not getattr(route, "is_image", False)
    ):
        row = db.get(ModelCatalog, slug)
        if row is not None and row.status == "active" and row.role == "text":
            route = replace(route, model=row.slug, tier=row.tier or route.tier)
    return _apply_tier_entitlements(route, cached)


def _owned_chat(
    db: Session,
    user: User,
    project_id: UUID,
    chat_id: UUID,
    locale: str,
    *,
    require_edit: bool = False,
) -> tuple[Project, Chat]:
    project = db.get(Project, project_id)
    if project is None or not _can_access_project(db, user, project, require_edit=require_edit):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=t("project_not_found", locale),  # type: ignore[arg-type]
        )
    chat = db.get(Chat, chat_id)
    if chat is None or chat.project_id != project.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=t("chat_not_found", locale),  # type: ignore[arg-type]
        )
    return project, chat


def _owned_run(
    db: Session,
    user: User,
    project_id: UUID,
    chat_id: UUID,
    run_id: UUID,
    locale: str,
    *,
    require_edit: bool = False,
) -> tuple[Project, Chat, AgentRun]:
    project, chat = _owned_chat(db, user, project_id, chat_id, locale, require_edit=require_edit)
    run = db.get(AgentRun, run_id)
    if run is None or run.chat_id != chat.id or run.user_id != user.id:
        raise HTTPException(status_code=404, detail=t("run_not_found", locale))  # type: ignore[arg-type]
    return project, chat, run


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _error_sse(exc: BaseException, *, plan: list | None = None) -> str:
    """Terminal error frame carrying a machine-readable `code`.

    The browser maps the code to a translated sentence and, where one exists, a
    button that resolves the situation. Without it, every cause — an empty
    wallet, a dead session, a dropped socket — collapsed into one unhelpful
    "Connection interrupted".
    """
    payload: dict = {
        "type": "error",
        "code": error_code_for(exc),
        "message": user_error_message(exc),
    }
    if plan is not None:
        payload["plan"] = plan
    return _sse(payload)


def _error_sse_code(code: str, message: str) -> str:
    return _sse({"type": "error", "code": code, "message": message[:500]})


def _generation_auth_resolver(user_id: UUID, locale: str, project_id: UUID | None = None):
    """Resolve generation auth lazily, from inside the SSE generator.

    This used to run before the `StreamingResponse` was returned, and it is the
    slowest thing on the request path: it takes a per-user asyncio lock and can
    round-trip the OIDC token endpoint. Until it finished, not one byte had left
    the server — the response was outside `with_sse_heartbeats`, so a proxy or a
    flaky connection could drop it silently. And because the client only learns
    the `run_id` from the first SSE frame, a drop in that window left it with
    nothing to reconnect to: it gave up with "Connection interrupted", even for
    a one-line prompt.

    Deferring it means the first frame goes out in milliseconds and every later
    failure is recoverable. The cost is that an auth failure can no longer be an
    HTTP status, so it is translated into the SSE error taxonomy instead — which
    the client renders as an actionable message rather than a bare status line.
    """

    async def resolve():
        with SessionLocal() as auth_db:
            fresh = auth_db.get(User, user_id)
            if fresh is None:
                raise RodiumError(t("rodium_session_expired", locale), 401, "auth_expired")  # type: ignore[arg-type]
            try:
                auth = await resolve_generation_auth(auth_db, fresh)
                if project_id is not None and auth.billing_uid:
                    project = auth_db.get(Project, project_id)
                    if (
                        project is not None
                        and project.billing_policy == "owner_pays"
                        and project.user_id != fresh.id
                    ):
                        owner = auth_db.get(User, project.user_id)
                        if owner and owner.rodium_sub:
                            auth.billing_uid = owner.rodium_sub
                            # Carry the collaborator identity + per-cycle FRODI
                            # ceiling so the gateway enforces the cap on the
                            # owner's FRODI (F-1). Without this a collaborator
                            # could drain the owner's whole balance.
                            auth.actor_uid = fresh.rodium_sub or str(fresh.id)
                            auth.project_id = str(project.id)
                            collab = auth_db.get(ProjectCollaborator, (project.id, fresh.id))
                            auth.frodi_cap_per_cycle = collab.frodi_cap_per_cycle if collab else None
                return auth
            except HTTPException as exc:
                detail = exc.detail
                message = detail if isinstance(detail, str) else str(detail)
                if exc.status_code in (401, 403):
                    code = "auth_expired"
                elif exc.status_code == 503:
                    # Transient Rodium gateway blip — not a dropped Forge socket.
                    # Mapping this to "network" made the browser reconnect to
                    # /events for single-pass runs (no buffer) and hang on Analyse.
                    code = "upstream"
                else:
                    code = "internal"
                raise RodiumError(message, exc.status_code, code) from exc

    return resolve


def _event_stream(source):
    """SSE response with comment heartbeats (ALB idle timeout target: 600s)."""
    settings = get_settings()
    return StreamingResponse(
        with_sse_heartbeats(source, interval_s=settings.sse_heartbeat_seconds),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _parse_sse_chunk(chunk: str) -> dict | None:
    if not chunk.startswith("data: "):
        return None
    try:
        data = json.loads(chunk[6:].strip())
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _history(db: Session, chat_id: UUID) -> list[tuple[str, str]]:
    rows = db.query(Message).filter(Message.chat_id == chat_id).order_by(Message.created_at.asc()).all()
    return [(m.role, m.content) for m in rows]


def _should_single_pass(task_class: str, user_content: str, mode: str) -> bool:
    """Small edits in agent mode skip multi-task plans."""
    if mode != "agent":
        return False
    if task_class in ("code.edit.small", "text.copy", "text.micro"):
        return True
    clean = strip_attachment_noise(user_content)
    return bool(task_class == "code.edit.medium" and len(clean) < 180)


def _resolve_site_target(project_id: str, body) -> ResolvedTarget | None:
    """Preview target of a React project message (route, selected element)."""
    target = getattr(body, "target", None)
    if target is None:
        return None
    try:
        return resolve_target(target, list_files(project_id))
    except Exception:
        logger.warning("could not resolve message target", exc_info=True)
        return None


def _target_event(resolved: ResolvedTarget | None) -> dict | None:
    """SSE frame telling the builder how the target was understood."""
    if resolved is None:
        return None
    return {
        "type": "target",
        "route": resolved.route,
        "page_file": resolved.page_file,
        "forge_id": resolved.element.forge_id if resolved.element else None,
        "file": resolved.element.path if resolved.element else resolved.file_path,
        "restrict": resolved.scoped,
        "scope": list(resolved.allowed_paths) if resolved.scoped else [],
        "pages": [route for route, _ in resolved.pages],
    }


def _forces_single_pass(resolved: ResolvedTarget | None, mode: str) -> bool:
    """A restricted selection edit is one small direct pass: no clarify, no plan
    (the plan worker cannot enforce the write scope)."""
    return bool(resolved is not None and resolved.scoped and mode == "agent")


def _plan_requires_confirm(mode: str, task_class: str, plan: list) -> bool:
    """Big builds pause after planning so the user can pick run-all vs
    step-by-step; small agent-mode edits (1-3 task plans) run immediately."""
    if mode == "plan":
        return True
    if str(task_class or "").startswith(("code.scaffold", "plan.scaffold")):
        return True
    return len(plan) >= 4


def _brief_block(brief: str | None) -> str:
    """How the final brief is handed to every build task."""
    if not brief:
        return ""
    return "Final brief (the request merged with the user's clarification answers):\n" + brief.strip()


async def _clarity_gate(
    *,
    run_pk: UUID,
    prompt: str,
    locale: str,
    auth,
    build_model: str,
    force_scaffold: bool,
    outcome: dict,
):
    """AI clarity gauge, as SSE. Sets ``outcome['paused'] = True`` when the run
    now waits for the user's answers.

    The AI scores the request 0-100. At or above the threshold the caller goes
    straight to planning; below it the AI's own questions are sent and the run
    parks in ``awaiting_clarify`` (answers → final brief → plan → build). A
    failed gauge never blocks: the caller builds.
    """
    settings = get_settings()
    threshold = max(0, min(100, int(settings.forge_clarity_threshold)))
    gauge_model = (settings.effective_default_model or "").strip() or build_model
    yield _sse({"type": "step", "id": "clarity", "label": t("step_clarity", locale), "status": "running"})
    assessment = await assess_prompt_clarity(
        prompt,
        locale,  # type: ignore[arg-type]
        auth=auth,
        model=gauge_model,
        force_scaffold=force_scaffold,
        threshold=threshold,
    )
    if assessment.score is not None:
        with SessionLocal() as s:
            live = s.get(AgentRun, run_pk)
            if live is not None:
                live.clarity_score = assessment.score
                s.commit()
        label = t("step_clarity_score", locale, score=assessment.score)  # type: ignore[arg-type]
    else:
        label = t("step_clarity", locale)  # type: ignore[arg-type]
    yield _sse({"type": "step", "id": "clarity", "label": label, "status": "done"})
    if not assessment.needs_questions(threshold):
        return

    yield _sse({"type": "step", "id": "clarify", "label": t("step_clarify", locale), "status": "running"})
    questions = assessment.questions
    if not questions:
        questions = await build_clarify_questions_llm(
            prompt,
            locale,  # type: ignore[arg-type]
            auth=auth,
            model=gauge_model,
            force_scaffold=force_scaffold,
        )
    if not questions:
        # Nothing worth asking after all — build rather than stall.
        yield _sse({"type": "step", "id": "clarify", "label": t("step_clarify", locale), "status": "done"})
        return
    with SessionLocal() as s:
        live = s.get(AgentRun, run_pk)
        if live is None:
            return
        live.clarify_json = json.dumps(questions)
        live.status = "awaiting_clarify"
        s.commit()
    yield _sse(
        {
            "type": "clarify",
            "run_id": str(run_pk),
            "questions": questions,
            "clarity": {
                "score": assessment.score,
                "threshold": threshold,
                "missing": assessment.missing,
            },
        }
    )
    yield _sse({"type": "step", "id": "clarify", "label": t("step_clarify", locale), "status": "done"})
    outcome["paused"] = True


async def _image_run_stream(
    *,
    run_pk: UUID,
    user_msg_id: str,
    history: list[tuple[str, str]],
    user_id: UUID,
    project_id: str,
    user_content: str,
    route,
    route_effort: str,
    resolve_gen_auth,
    locale: str,
):
    """One pass for an image request: generate it, then wire it in with the text model.

    Shared by new messages and edited ones, in agent and plan mode alike:
    there is nothing to plan, and the planner would otherwise run on the
    image model, which the chat endpoint refuses.
    """
    steps: list[dict] = []
    thinking_parts: list[str] = []
    full: list[str] = []
    applied: list[dict] = []

    def push_step(step_id: str, label: str, st: str) -> str:
        existing = next((s for s in steps if s["id"] == step_id), None)
        if existing:
            existing["status"] = st
            existing["label"] = label
        else:
            steps.append({"id": step_id, "label": label, "status": st})
        return _sse({"type": "step", "id": step_id, "label": label, "status": st})

    yield _sse({"type": "user_message", "id": user_msg_id, "run_id": str(run_pk)})
    yield push_step("classify", t("step_classify", locale), "running")
    yield _sse(
        {
            "type": "route",
            "task_class": route.task_class,
            "effort_label": route_effort,
            "tier": route.tier,
        }
    )
    yield push_step("classify", t("step_classify", locale), "done")
    try:
        gen_auth = await resolve_gen_auth()
        yield push_step("generate_image", t("step_generate_image", locale), "running")
        image_info = await generate_project_image(
            auth=gen_auth,
            project_id=project_id,
            prompt=user_content,
            model=route.model,
            locale=locale,
        )
        applied.append({"op": "write", "path": image_info["path"]})
        yield _sse({"type": "file_write", "path": image_info["path"]})
        yield push_step("generate_image", t("step_generate_image", locale), "done")

        srcset = ", ".join(f"{p} {w}w" for p, w in image_info.get("srcset") or [])
        wire_prompt = (
            f"An image was generated at `{image_info['path']}` "
            f"(URL in the app: `{image_info['public_path']}`, "
            f"{image_info.get('width')}x{image_info.get('height')}"
            + (f", srcset: {srcset}" if srcset else "")
            + ").\n"
            f"User request: {user_content}\n"
            "Update the UI to showcase this image where appropriate, with its real "
            "width/height and srcset. Use forge-edit / forge-write tags."
        )
        yield push_step("select_files", t("step_select_files", locale), "running")
        with SessionLocal() as stream_db:
            llm_messages = await build_llm_messages(
                project_id=project_id,
                history=[*history, ("user", wire_prompt)],
                user_query=wire_prompt,
                db=stream_db,
                user_id=user_id,
                locale=locale,
                auth=gen_auth,
                model=get_settings().effective_default_model,
            )
            stream_db.commit()
        yield push_step("select_files", t("step_select_files", locale), "done")
        yield push_step("generate", t("step_generate_code", locale), "running")
        async for chunk in stream_with_continuation(
            auth=gen_auth,
            model=get_settings().effective_default_model,
            messages=llm_messages,
            locale=locale,  # type: ignore[arg-type]
            stream_fn=stream_chat_completion,
        ):
            if chunk.kind == "thinking":
                thinking_parts.append(chunk.content)
                yield _sse({"type": "thinking", "delta": chunk.content})
            elif chunk.kind == "notice":
                frame = notice_sse(chunk, locale)  # type: ignore[arg-type]
                if frame:
                    yield frame
            else:
                full.append(chunk.content)
                yield _sse({"type": "token", "content": chunk.content})
        yield push_step("generate", t("step_generate_code", locale), "done")
        yield push_step("apply_writes", t("step_apply_writes", locale), "running")
        writes, deletes = parse_forge_tags("".join(full))
        written, violations = await apply_validated_writes_async(
            project_id, writes, snapshot_label="before edit"
        )
        applied.extend(written)
        for item in written:
            yield _sse({"type": "file_write", "path": item["path"]})
        for v in violations:
            yield _sse(
                {
                    "type": "warning",
                    "message": f"{v.get('code')}: {v.get('message')}",
                    "violation": v,
                }
            )
        for op in deletes:
            delete_file(project_id, op.path)
            applied.append({"op": "delete", "path": op.path})
            yield _sse({"type": "file_delete", "path": op.path})
        yield push_step("apply_writes", t("step_apply_writes", locale), "done")
        if applied:
            yield _sse({"type": "preview_refresh"})
        yield push_step("done", t("step_done", locale), "done")
        summary = "Image générée et intégrée." if locale == "fr" else "Image generated and wired into the UI."
        payload = {
            "summary": summary,
            "assistant_content": "".join(full),
            "thinking_text": "".join(thinking_parts) or None,
            "steps": steps,
            "applied": applied,
        }
        with SessionLocal() as stream_db:
            live = stream_db.get(AgentRun, run_pk)
            if live is not None:
                _persist_assistant(stream_db, live, payload, locale)
                live.status = "done"
                stream_db.commit()
        yield _sse({"type": "done", **payload, "effort_label": route_effort})
    except RodiumError as exc:
        with SessionLocal() as stream_db:
            live = stream_db.get(AgentRun, run_pk)
            if live is not None:
                live.status = "error"
                record_run_outcome(live, code=error_code_for(exc), message=str(exc))
                stream_db.commit()
        yield _error_sse(exc)


async def _iter_single_pass(
    *,
    db: Session,
    run_pk: UUID,
    project_id_str: str,
    chat_id_pk: UUID,
    user_content: str,
    model: str,
    auth,
    locale: str,
    route_effort: str,
    user_id: UUID | None = None,
    surgical_edit: bool = False,
    carry_references: bool = True,
    target: ResolvedTarget | None = None,
):
    """Yield SSE for a direct code edit (no plan panel).

    ``carry_references``: a follow-up about a design reproduced from a
    screenshot is answered WITH that screenshot (off for text-only lite models).

    ``target``: preview selection / route. Its files lead the context, the
    model gets the element's location and source, and when it is scoped every
    write or delete outside ``target.allowed_paths`` is refused (TARGET_SCOPE).
    """
    steps: list[dict] = []
    thinking_parts: list[str] = []
    full: list[str] = []
    applied: list[dict] = []
    run_id_str = str(run_pk)

    def push_step(step_id: str, label: str, st: str) -> str:
        existing = next((s for s in steps if s["id"] == step_id), None)
        if existing:
            existing["status"] = st
            existing["label"] = label
        else:
            steps.append({"id": step_id, "label": label, "status": st})
        return _sse({"type": "step", "id": step_id, "label": label, "status": st})

    target_focus = list(target.focus_paths) if target is not None else None
    target_hint = target_instruction(target)
    allowed_paths = list(target.allowed_paths) if target is not None and target.scoped else None
    target_frame = _target_event(target)
    if target_frame:
        yield _sse(target_frame)

    yield push_step("select_files", t("step_select_files", locale), "running")
    history = _history(db, chat_id_pk)
    llm_messages = await build_llm_messages(
        project_id=project_id_str,
        history=history,
        user_query=user_content,
        db=db,
        user_id=user_id,
        locale=locale,
        auth=auth,
        model=model,
        surgical_edit=surgical_edit,
        focus_paths=target_focus,
        carry_references=carry_references,
        target_hint=target_hint,
    )
    # End the read transaction: the LLM stream below can run for minutes and
    # must not pin a pooled DB connection the whole time.
    db.commit()
    yield push_step("select_files", t("step_select_files", locale), "done")
    yield push_step("generate", t("step_generate_code", locale), "running")

    # Retry budget, mirroring the dispatcher's. `_stream_with_retries` in llm.py
    # deliberately refuses to retry once a token has been emitted (it would
    # duplicate output), so without this a single upstream blip after the first
    # token ended the run — the 21s and 31s failures in production were all on
    # this path, which had no retry of its own at all.
    stream_model = model
    network_retries = 0
    model_retried = False
    failure: Exception | None = None
    cancelled = False
    while True:
        try:
            async for chunk in stream_with_continuation(
                auth=auth,
                model=stream_model,
                messages=llm_messages,
                locale=locale,  # type: ignore[arg-type]
                stream_fn=stream_chat_completion,
            ):
                if is_cancelled(run_id_str):
                    cancelled = True
                    break
                if chunk.kind == "thinking":
                    thinking_parts.append(chunk.content)
                    yield _sse({"type": "thinking", "delta": chunk.content})
                elif chunk.kind == "notice":
                    frame = notice_sse(chunk, locale)  # type: ignore[arg-type]
                    if frame:
                        yield frame
                else:
                    full.append(chunk.content)
                    yield _sse({"type": "token", "content": chunk.content})
            break
        except Exception as exc:
            code = error_code_for(exc)
            retry = False
            if network_retries < 2 and is_transient_network_error(exc):
                network_retries += 1
                retry = True
            elif not model_retried:
                alternate = fallback_model(stream_model)
                if alternate:
                    model_retried = True
                    stream_model = alternate
                    retry = True
            if not retry:
                failure = exc
                break
            # Tell the browser to discard the half-answer before we replace it.
            full.clear()
            yield _sse({"type": "stream_reset", "reason": code})
            yield push_step("generate", t("step_generate_code", locale), "running")

    if cancelled:
        yield push_step("generate", t("step_generate_code", locale), "error")
        yield _sse({"type": "error", "code": "cancelled", "message": "cancelled"})
        live = db.get(AgentRun, run_pk)
        if live is not None:
            live.status = "cancelled"
            db.commit()
        clear_cancelled(run_id_str)
        return

    if failure is not None:
        code = error_code_for(failure)
        yield push_step("generate", t("step_generate_code", locale), "error")
        yield _sse({"type": "error", "code": code, "message": str(failure)[:500]})
        live = db.get(AgentRun, run_pk)
        if live is not None:
            live.status = "error"
            record_run_outcome(live, code=code, message=str(failure))
            db.commit()
        return

    yield push_step("generate", t("step_generate_code", locale), "done")
    yield push_step("apply_writes", t("step_apply_writes", locale), "running")
    writes, deletes = parse_forge_tags("".join(full))

    # Empty/near-empty model response (transient upstream hiccup): retry once,
    # then fail HONESTLY. Reporting "Here is what was put in place" with zero
    # writes made users believe the edit happened.
    if not writes and not deletes and len("".join(full).strip()) < 40:
        yield push_step("generate", t("step_generate_code", locale), "running")
        nudge = (
            "Your previous response was empty. Implement the user's request NOW "
            "using forge-edit / forge-write tags. Do not answer with prose only.\n\n"
            f"User request:\n{user_content}"
        )
        empty_retry_messages = await build_llm_messages(
            project_id=project_id_str,
            history=[*history, ("user", user_content), ("user", nudge)],
            user_query=nudge,
            db=db,
            user_id=user_id,
            locale=locale,
            auth=auth,
            model=model,
            surgical_edit=surgical_edit,
            focus_paths=target_focus,
            carry_references=carry_references,
            target_hint=target_hint,
        )
        db.commit()
        empty_retry_full: list[str] = []
        try:
            async for chunk in stream_with_continuation(
                auth=auth,
                model=model,
                messages=empty_retry_messages,
                locale=locale,  # type: ignore[arg-type]
                stream_fn=stream_chat_completion,
            ):
                if is_cancelled(run_id_str):
                    yield push_step("generate", t("step_generate_code", locale), "error")
                    yield _error_sse_code("cancelled", "cancelled")
                    return
                if chunk.kind == "thinking":
                    thinking_parts.append(chunk.content)
                    yield _sse({"type": "thinking", "delta": chunk.content})
                elif chunk.kind == "notice":
                    frame = notice_sse(chunk, locale)  # type: ignore[arg-type]
                    if frame:
                        yield frame
                else:
                    empty_retry_full.append(chunk.content)
                    yield _sse({"type": "token", "content": chunk.content})
        except RodiumError as exc:
            yield push_step("generate", t("step_generate_code", locale), "error")
            yield _error_sse(exc)
            return
        if empty_retry_full:
            full = empty_retry_full
            writes, deletes = parse_forge_tags("".join(full))
        yield push_step("generate", t("step_generate_code", locale), "done")
        if not writes and not deletes and len("".join(full).strip()) < 40:
            yield push_step("apply_writes", t("step_apply_writes", locale), "error")
            yield _error_sse_code("empty_response", t("empty_model_response", locale))
            live = db.get(AgentRun, run_pk)
            if live is not None:
                live.status = "error"
                db.commit()
            return

    required_urls = [img.url for img in extract_image_urls(user_content) if img.url.startswith("http")]
    if required_urls and not any(any(url in op_text(op) for op in writes) for url in required_urls):
        retry_prompt = (
            "CRITICAL: The user's uploaded asset URL(s) must appear verbatim in your forge-write output "
            '(e.g. <img src="..."> or background-image: url(...)). Do not use placeholders.\n'
            + "\n".join(f"- {u}" for u in required_urls)
            + f"\n\nOriginal request:\n{user_content}"
        )
        yield push_step("generate", t("step_generate_code", locale), "running")
        retry_messages = await build_llm_messages(
            project_id=project_id_str,
            history=[*history, ("user", user_content), ("assistant", "".join(full)), ("user", retry_prompt)],
            user_query=retry_prompt,
            db=db,
            user_id=user_id,
            locale=locale,
            auth=auth,
            model=model,
            surgical_edit=surgical_edit,
            focus_paths=target_focus,
            carry_references=carry_references,
            target_hint=target_hint,
        )
        db.commit()
        retry_full: list[str] = []
        try:
            async for chunk in stream_with_continuation(
                auth=auth,
                model=model,
                messages=retry_messages,
                locale=locale,  # type: ignore[arg-type]
                stream_fn=stream_chat_completion,
            ):
                if is_cancelled(run_id_str):
                    yield push_step("generate", t("step_generate_code", locale), "error")
                    yield _error_sse_code("cancelled", "cancelled")
                    return
                if chunk.kind == "thinking":
                    thinking_parts.append(chunk.content)
                    yield _sse({"type": "thinking", "delta": chunk.content})
                elif chunk.kind == "notice":
                    frame = notice_sse(chunk, locale)  # type: ignore[arg-type]
                    if frame:
                        yield frame
                else:
                    retry_full.append(chunk.content)
                    yield _sse({"type": "token", "content": chunk.content})
        except RodiumError as exc:
            yield push_step("generate", t("step_generate_code", locale), "error")
            yield _error_sse(exc)
            return
        if retry_full:
            full = retry_full
            writes, deletes = parse_forge_tags("".join(full))
        yield push_step("generate", t("step_generate_code", locale), "done")

    allow_brand = brand_change_requested(user_content)
    allow_rules = rules_change_requested(user_content)
    written, violations = await apply_validated_writes_async(
        project_id_str,
        writes,
        snapshot_label="before edit",
        allow_brand_writes=allow_brand,
        allow_rules_writes=allow_rules,
        allowed_paths=allowed_paths,
    )
    deletes, scope_refused = split_deletes_in_scope(deletes, allowed_paths)
    violations = [*violations, *scope_refused]
    applied.extend(written)
    for item in written:
        yield _sse({"type": "file_write", "path": item["path"]})
    for v in violations:
        yield _sse(
            {
                "type": "warning",
                "message": f"{v.get('code')}: {v.get('message')}",
                "violation": v,
            }
        )
    for op in deletes:
        delete_file(project_id_str, op.path)
        applied.append({"op": "delete", "path": op.path})
        yield _sse({"type": "file_delete", "path": op.path})

    # A forge-edit that did not match gets one focused retry against the
    # current content of its file, instead of being reported and dropped.
    failed_edits = edit_failure_findings(violations)
    if failed_edits:
        yield push_step("edit_retry", t("step_edit_retry", locale), "running")
        retry_prompt = (
            "Some forge-edit blocks of your previous answer did not match the files and were "
            "NOT applied:\n"
            + "\n".join(f"- {f.path}: {f.message}" for f in failed_edits)
            + "\nThe current content of those files is shown above. Redo only those changes, "
            "with SEARCH blocks copied exactly from it (or forge-write the whole file).\n\n"
            f"Original request:\n{user_content}"
        )
        fix_messages = await build_llm_messages(
            project_id=project_id_str,
            history=[*history, ("user", user_content), ("assistant", "".join(full)), ("user", retry_prompt)],
            user_query=retry_prompt,
            db=db,
            user_id=user_id,
            locale=locale,
            auth=auth,
            model=stream_model,
            surgical_edit=surgical_edit,
            focus_paths=[f.path for f in failed_edits],
            carry_references=carry_references,
            target_hint=target_hint,
        )
        db.commit()
        fix_buf: list[str] = []
        try:
            async for chunk in stream_with_continuation(
                auth=auth,
                model=stream_model,
                messages=fix_messages,
                locale=locale,  # type: ignore[arg-type]
                stream_fn=stream_chat_completion,
            ):
                if is_cancelled(run_id_str):
                    fix_buf = []  # stop here; the edits already applied stay
                    break
                if chunk.kind == "thinking":
                    thinking_parts.append(chunk.content)
                    yield _sse({"type": "thinking", "delta": chunk.content})
                elif chunk.kind == "token":
                    fix_buf.append(chunk.content)
                    full.append(chunk.content)
                    yield _sse({"type": "token", "content": chunk.content})
            fix_writes, _fix_deletes = parse_forge_tags("".join(fix_buf))
            fixed, fix_violations = await apply_validated_writes_async(
                project_id_str,
                fix_writes,
                snapshot_label="before edit retry",
                allow_brand_writes=allow_brand,
                allow_rules_writes=allow_rules,
                allowed_paths=allowed_paths,
            )
            applied.extend(fixed)
            for item in fixed:
                yield _sse({"type": "file_write", "path": item["path"]})
            for v in fix_violations:
                yield _sse(
                    {"type": "warning", "message": f"{v.get('code')}: {v.get('message')}", "violation": v}
                )
            yield push_step("edit_retry", t("step_edit_retry", locale), "done")
        except Exception:
            # Best effort: the first answer's writes are applied, the run must
            # still close normally (any lane can raise, not only RodiumError).
            logger.warning("edit retry failed", exc_info=True)
            yield push_step("edit_retry", t("step_edit_retry", locale), "error")
    yield push_step("apply_writes", t("step_apply_writes", locale), "done")
    if applied:
        yield _sse({"type": "preview_refresh"})
    yield push_step("done", t("step_done", locale), "done")

    summary = to_plain_text(
        build_run_summary(tasks=None, applied=applied, locale=locale if locale in ("en", "fr") else "fr")  # type: ignore[arg-type]
    )
    payload = {
        "summary": summary,
        "assistant_content": "".join(full),
        "thinking_text": "".join(thinking_parts) or None,
        "steps": steps,
        "applied": applied,
    }
    live = db.get(AgentRun, run_pk)
    if live is not None:
        _persist_assistant(db, live, payload, locale)
        live.status = "done"
        db.commit()
    yield _sse({"type": "done", **payload, "effort_label": route_effort})


@router.get("/projects/{project_id}/chats/{chat_id}/messages", response_model=list[MessageOut])
def list_messages(
    project_id: UUID,
    chat_id: UUID,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[Message]:
    locale = resolve_locale(request)
    _, chat = _owned_chat(db, user, project_id, chat_id, locale)
    return db.query(Message).filter(Message.chat_id == chat.id).order_by(Message.created_at.asc()).all()


def _parse_plan_meta(raw: str | None) -> dict:
    """Tolerant parse of ``plan_meta_json`` ({"title","summary"})."""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


@router.get(
    "/projects/{project_id}/chats/{chat_id}/runs/active",
    response_model=AgentRunOut | None,
)
def get_active_run(
    project_id: UUID,
    chat_id: UUID,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AgentRunOut | None:
    """Restore HITL plan/clarify state after a page refresh."""
    locale = resolve_locale(request)
    _, chat = _owned_chat(db, user, project_id, chat_id, locale)
    # The most recent run of the chat, full stop — not the most recent among
    # resumable statuses. A `partial` run from an old attempt used to keep
    # resurfacing its Resume button forever, even after a later run finished
    # cleanly and superseded it.
    run = db.query(AgentRun).filter(AgentRun.chat_id == chat.id).order_by(AgentRun.created_at.desc()).first()
    if run is None or run.status not in (
        "awaiting_plan_confirm",
        "awaiting_clarify",
        "running",
        "error",
        "partial",
    ):
        return None

    # An abandoned run is worse than no run: production had one sitting in
    # `awaiting_plan_confirm` for thirty hours, offering the user a "resume"
    # button for work whose context was long gone.
    if expire_if_stale(db, run):
        return None

    def _plan_all_done(items: list) -> bool:
        if not items:
            return False
        return all(isinstance(t, dict) and t.get("status") == "done" for t in items)

    plan: list[dict] = []
    clarify: list[dict] = []
    try:
        plan = json.loads(run.plan_json) if run.plan_json else []
        if not isinstance(plan, list):
            plan = []
    except Exception:
        plan = []
    try:
        clarify = json.loads(run.clarify_json) if run.clarify_json else []
        if not isinstance(clarify, list):
            clarify = []
    except Exception:
        clarify = []

    # Plan finished but worker never emitted the final done checkpoint — close the run
    # so refresh shows the persisted assistant message instead of a stale live panel.
    if _plan_all_done(plan):
        run.status = "done"
        run.plan_json = json.dumps(plan)
        db.commit()
        return None

    # A bare "running" stream without checkpointed plan cannot be resumed after refresh.
    # Plan-mode / checkpointed runs resurface for confirm or resume.
    if run.status == "running":
        if plan:
            # Keep as running if background worker may still be active; UI will subscribe.
            # If no live worker (legacy SSE), treat as resumable confirm.
            for task in plan:
                if isinstance(task, dict) and task.get("status") == "running":
                    task["status"] = "pending"
            run.plan_json = json.dumps(plan)
            # Prefer resume UX unless still actively claimed by worker (phase 3).
            from app.services.orchestration.run_queue import is_run_claimed

            if not is_run_claimed(str(run.id)):
                run.status = (
                    "error"
                    if any(isinstance(t, dict) and t.get("status") == "done" for t in plan)
                    else "awaiting_plan_confirm"
                )
            db.commit()
        else:
            run.status = "interrupted"
            db.commit()
            return None

    return AgentRunOut(
        id=run.id,
        status=run.status,
        mode=run.mode,
        prompt=run.prompt or "",
        plan=plan,
        plan_meta=_parse_plan_meta(run.plan_meta_json),
        clarify=clarify,
    )


@router.post("/projects/{project_id}/chats/{chat_id}/messages", dependencies=[Depends(bind_plan_models)])
async def send_message(
    project_id: UUID,
    chat_id: UUID,
    body: SendMessageRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    locale = resolve_locale(request)
    project, chat = _owned_chat(db, user, project_id, chat_id, locale, require_edit=True)
    # Ownership and wallet stay here: both are fast reads, and both need to be a
    # real HTTP status (404 / 402) so the client can act on them before a stream
    # even exists. Generation auth does NOT — see `_generation_auth_resolver`.
    require_rodi_for_paid_capability(user, db)
    resolve_gen_auth = _generation_auth_resolver(user.id, locale, project.id)

    user_content = body.content.strip()
    mode = (body.mode or "agent").strip().lower()
    if mode not in ("agent", "plan"):
        mode = "agent"

    try:
        user_content = await enrich_prompt_with_site_url_captures(
            project_id=str(project.id),
            user_content=user_content,
            locale=locale,
        )
    except RodiumError as exc:
        raise HTTPException(
            status_code=502,
            detail={"code": getattr(exc, "code", None) or "upstream", "message": str(exc)[:500]},
        ) from exc

    # Documents (slides, codelab, design system) have their own flows; the
    # React site pipeline below only ever sees React projects.
    if deck_chat.is_document_project(project):
        return deck_chat.start_document_message(
            db=db,
            user=user,
            project=project,
            chat=chat,
            body=body,
            content=user_content,
            mode=mode,
            locale=locale,
            route_for_request=_route_for_request,
            effort_label=effort_label,
            resolve_gen_auth=resolve_gen_auth,
            event_stream=_event_stream,
        )

    prior_count = db.query(Message).filter(Message.chat_id == chat.id).count()
    force_scaffold = prior_count == 0
    site_target = _resolve_site_target(str(project.id), body)
    route = classify_and_route(user_content, force_scaffold=force_scaffold)
    route = _route_for_request(route, db, user, getattr(body, "model", None))
    from app.services.history import bind_history_actor

    bind_history_actor(getattr(user, "name", None), user.email)
    has_atts = has_reference_attachments(user_content)
    route_effort = (
        t("effort_attachments", locale)  # type: ignore[arg-type]
        if has_atts and not route.is_image
        else effort_label(route.tier, locale)  # type: ignore[arg-type]
    )

    user_msg = Message(chat_id=chat.id, role="user", content=user_content)
    db.add(user_msg)
    db.flush()

    run = AgentRun(
        chat_id=chat.id,
        project_id=project.id,
        user_id=user.id,
        mode=mode,
        status="running",
        prompt=user_content,
        task_class=route.task_class,
        model_slug=route.model,
    )
    db.add(run)
    db.commit()
    db.refresh(user_msg)
    db.refresh(run)

    project_id_str = str(project.id)
    user_msg_id = str(user_msg.id)
    chat_id_pk = chat.id
    run_pk = run.id
    use_single_pass = _should_single_pass(route.task_class, user_content, mode) or _forces_single_pass(
        site_target, mode
    )
    clarify = (
        False
        if use_single_pass
        else needs_clarify(
            user_content,
            force_scaffold=force_scaffold,
            task_class=route.task_class,
        )
    )
    # Not obviously vague → let the AI clarity gauge decide (builds only).
    clarity_gauge = (
        not use_single_pass
        and not clarify
        and get_settings().forge_clarity_gauge_enabled
        and clarity_gauge_eligible(user_content, force_scaffold=force_scaffold, task_class=route.task_class)
    )

    # Prototype mode (FE-only): no connector clarify gate (Resend/Firebase/…).
    # RodiumAi generation auth remains via resolve_generation_auth / Settings.

    # Image requests run in one pass in both modes (see `_image_run_stream`).
    if route.is_image:
        history = _history(db, chat.id)
        user_id = user.id
        db.close()
        return _event_stream(
            _image_run_stream(
                run_pk=run_pk,
                user_msg_id=user_msg_id,
                history=history,
                user_id=user_id,
                project_id=project_id_str,
                user_content=user_content,
                route=route,
                route_effort=route_effort,
                resolve_gen_auth=resolve_gen_auth,
                locale=locale,
            )
        )

    # Clarify gate — stream the first SSE frames IMMEDIATELY, then call the
    # LLM. Previously `await build_clarify_questions_llm(...)` ran before any
    # byte left the server: short first prompts stayed on "Starting build…"
    # until the proxy/browser dropped the silent connection → "Connection
    # interrupted" even for a one-line request.
    if clarify:
        run_model = route.model
        db.close()

        async def clarify_stream():
            yield _sse({"type": "user_message", "id": user_msg_id, "run_id": str(run_pk)})
            yield _sse(
                {
                    "type": "route",
                    "task_class": route.task_class,
                    "effort_label": route_effort,
                    "tier": route.tier,
                }
            )
            yield _sse(
                {
                    "type": "step",
                    "id": "clarify",
                    "label": t("step_clarify", locale),
                    "status": "running",
                }
            )
            try:
                questions = await build_clarify_questions_llm(
                    user_content,
                    locale,  # type: ignore[arg-type]
                    auth=await resolve_gen_auth(),
                    model=run_model,
                    force_scaffold=force_scaffold,
                )
            except Exception as exc:
                with SessionLocal() as err_db:
                    live = err_db.get(AgentRun, run_pk)
                    if live is not None:
                        live.status = "error"
                        err_db.commit()
                yield _error_sse(exc)
                return

            with SessionLocal() as s:
                live = s.get(AgentRun, run_pk)
                if live is None:
                    yield _error_sse_code("internal", t("run_invalid_state", locale))
                    return
                live.clarify_json = json.dumps(questions)
                live.status = "awaiting_clarify"
                s.commit()

            yield _sse(
                {
                    "type": "clarify",
                    "run_id": str(run_pk),
                    "questions": questions,
                }
            )
            yield _sse(
                {
                    "type": "step",
                    "id": "clarify",
                    "label": t("step_clarify", locale),
                    "status": "done",
                }
            )

        return _event_stream(clarify_stream())

    def _attachment_steps():
        """Yield SSE steps for reading/parsing user attachments (not image gen)."""
        if not has_atts:
            return
        lower = user_content.lower()
        has_image = bool(
            re.search(
                r"\[(?:reference screenshot|capture de référence|image attached|image jointe):|"
                r"\.(?:png|jpe?g|gif|webp|svg)\b",
                lower,
            )
        )
        has_doc = bool(
            re.search(
                r"###\s+(?:markdown file|fichier markdown|pdf content|contenu pdf|text file|fichier texte)|"
                r"\[(?:pdf attached|pdf joint)",
                lower,
            )
        )
        yield _sse(
            {
                "type": "step",
                "id": "read_attachments",
                "label": t("step_read_attachments", locale),
                "status": "running",
            }
        )
        if has_image:
            yield _sse(
                {
                    "type": "step",
                    "id": "parse_image",
                    "label": t("step_parse_image", locale),
                    "status": "running",
                }
            )
            yield _sse(
                {
                    "type": "step",
                    "id": "parse_image",
                    "label": t("step_parse_image", locale),
                    "status": "done",
                }
            )
        if has_doc:
            yield _sse(
                {
                    "type": "step",
                    "id": "parse_document",
                    "label": t("step_parse_document", locale),
                    "status": "running",
                }
            )
            yield _sse(
                {
                    "type": "step",
                    "id": "parse_document",
                    "label": t("step_parse_document", locale),
                    "status": "done",
                }
            )
        yield _sse(
            {
                "type": "step",
                "id": "read_attachments",
                "label": t("step_read_attachments", locale),
                "status": "done",
            }
        )

    # Build plan (and auto-exec for agent mode)
    stream_user_id = user.id
    route_model = route.model
    route_task_class = route.task_class
    route_tier = route.tier
    # Release the request-scoped session before the long SSE generator runs.
    db.close()

    async def plan_stream():
        try:
            yield _sse({"type": "user_message", "id": user_msg_id, "run_id": str(run_pk)})
            yield _sse(
                {
                    "type": "step",
                    "id": "classify",
                    "label": t("step_classify", locale),
                    "status": "done",
                }
            )
            yield _sse(
                {
                    "type": "route",
                    "task_class": route_task_class,
                    "effort_label": route_effort,
                    "tier": route_tier,
                }
            )
            for step_evt in _attachment_steps():
                yield step_evt

            # First frames are out; now the slow part can safely fail.
            gen_auth = await resolve_gen_auth()

            if clarity_gauge:
                outcome = {"paused": False}
                async for evt in _clarity_gate(
                    run_pk=run_pk,
                    prompt=user_content,
                    locale=locale,
                    auth=gen_auth,
                    build_model=route_model,
                    force_scaffold=force_scaffold,
                    outcome=outcome,
                ):
                    yield evt
                if outcome["paused"]:
                    return

            if use_single_pass:
                with SessionLocal() as stream_db:
                    async for chunk in _iter_single_pass(
                        db=stream_db,
                        run_pk=run_pk,
                        project_id_str=project_id_str,
                        chat_id_pk=chat_id_pk,
                        user_content=user_content,
                        model=route_model,
                        auth=gen_auth,
                        locale=locale,  # type: ignore[arg-type]
                        route_effort=route_effort,
                        user_id=stream_user_id,
                        surgical_edit=_forces_single_pass(site_target, mode)
                        or route_task_class
                        in ("code.edit.small", "text.copy", "text.micro", "code.edit.medium"),
                        carry_references=route_tier != "lite",
                        target=site_target,
                    ):
                        yield chunk
                return

            yield _sse(
                {
                    "type": "step",
                    "id": "plan",
                    "label": t("step_plan", locale),
                    "status": "running",
                }
            )
            conversation = None
            if not force_scaffold:
                # A follow-up is planned as a continuation of this chat.
                with SessionLocal() as ctx_db:
                    conversation = _history(ctx_db, chat_id_pk)
            plan, plan_meta = await build_plan(
                prompt=user_content,
                answers=None,
                task_class=route_task_class,
                auth=gen_auth,
                model=route_model,
                locale=locale,  # type: ignore[arg-type]
                project_id=project_id_str,
                conversation=conversation,
            )
            with SessionLocal() as stream_db:
                live = stream_db.get(AgentRun, run_pk)
                if live is None:
                    yield _error_sse_code("internal", t("run_invalid_state", locale))
                    return
                live.plan_json = json.dumps(plan)
                live.plan_meta_json = json.dumps(plan_meta, ensure_ascii=False) if plan_meta else None
                # Multi-step plans always pause after planning: the user chooses
                # between running the whole pipeline or step-by-step execution.
                needs_confirm = _plan_requires_confirm(mode, route_task_class, plan)
                live.status = "awaiting_plan_confirm" if needs_confirm else "running"
                stream_db.commit()
                history = _history(stream_db, chat_id_pk) if not needs_confirm else []
            yield _sse(
                {
                    "type": "step",
                    "id": "plan",
                    "label": t("step_plan", locale),
                    "status": "done",
                }
            )
            yield _sse(
                {
                    "type": "plan",
                    "run_id": str(run_pk),
                    "tasks": plan,
                    "meta": plan_meta,
                    "needs_confirm": needs_confirm,
                }
            )
            if needs_confirm:
                return
            spawn_plan_job(
                run_id=run_pk,
                user_id=stream_user_id,
                project_id=project_id_str,
                history=history,
                user_prompt=user_content,
                answers_block="",
                tasks=plan,
                model=route_model,
                locale=locale,  # type: ignore[arg-type]
            )
            async for chunk in iter_run_event_sse(str(run_pk)):
                yield chunk
        except Exception as exc:
            try:
                with SessionLocal() as err_db:
                    err_row = err_db.get(AgentRun, run_pk)
                    if err_row is not None:
                        err_row.status = "error"
                        record_run_outcome(
                            err_row,
                            code=error_code_for(exc),
                            message=str(exc),
                        )
                        err_db.commit()
            except Exception:
                pass
            yield _error_sse(exc)

    return _event_stream(plan_stream())


@router.post(
    "/projects/{project_id}/chats/{chat_id}/runs/{run_id}/clarify", dependencies=[Depends(bind_plan_models)]
)
async def submit_clarify(
    project_id: UUID,
    chat_id: UUID,
    run_id: UUID,
    body: ClarifyAnswersRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    locale = resolve_locale(request)
    project, chat, run = _owned_run(db, user, project_id, chat_id, run_id, locale, require_edit=True)
    if run.status != "awaiting_clarify":
        raise HTTPException(status_code=400, detail=t("run_invalid_state", locale))  # type: ignore[arg-type]
    require_rodi_for_paid_capability(user, db)
    resolve_gen_auth = _generation_auth_resolver(user.id, locale, project.id)

    # Snapshot before commit — StreamingResponse runs after ORM instances expire.
    run_pk = run.id
    run_id_str = str(run.id)
    run_prompt = run.prompt or ""
    run_task_class = run.task_class or "code.edit.medium"
    run_model = run.model_slug or get_settings().effective_default_model
    clarify_json = run.clarify_json
    answers = body.answers or {}
    auto_exec = (run.mode or "agent") == "agent"
    project_id_str = str(project.id)
    chat_id_pk = chat.id

    run.answers_json = json.dumps(answers)
    db.commit()

    async def stream():
        try:
            yield _sse(
                {
                    "type": "step",
                    "id": "clarify",
                    "label": t("step_clarify", locale),
                    "status": "done",
                }
            )
            gen_auth = await resolve_gen_auth()
            questions = json.loads(clarify_json) if clarify_json else None
            # Answers + request → ONE final brief the planner and every task read.
            yield _sse({"type": "step", "id": "brief", "label": t("step_brief", locale), "status": "running"})
            brief = await build_final_brief(
                run_prompt,
                questions=questions,
                answers=answers,
                locale=locale,  # type: ignore[arg-type]
                auth=gen_auth,
                model=run_model,
            )
            brief_row = db.get(AgentRun, run_pk)
            if brief_row is not None:
                brief_row.brief = brief
                db.commit()
            yield _sse({"type": "step", "id": "brief", "label": t("step_brief", locale), "status": "done"})

            yield _sse(
                {
                    "type": "step",
                    "id": "plan",
                    "label": t("step_plan", locale),
                    "status": "running",
                }
            )
            history_now = _history(db, chat_id_pk)
            plan, plan_meta = await build_plan(
                prompt=run_prompt,
                answers=answers,
                task_class=run_task_class,
                auth=gen_auth,
                model=run_model,
                locale=locale,  # type: ignore[arg-type]
                project_id=project_id_str,
                conversation=history_now if len(history_now) > 1 else None,
                brief=brief,
            )
            run_row = db.get(AgentRun, run_pk)
            if run_row is None:
                yield _error_sse_code("internal", t("run_invalid_state", locale))
                return
            run_row.plan_json = json.dumps(plan)
            run_row.plan_meta_json = json.dumps(plan_meta, ensure_ascii=False) if plan_meta else None
            needs_confirm = _plan_requires_confirm("agent" if auto_exec else "plan", run_task_class, plan)
            run_row.status = "awaiting_plan_confirm" if needs_confirm else "running"
            db.commit()
            yield _sse(
                {
                    "type": "step",
                    "id": "plan",
                    "label": t("step_plan", locale),
                    "status": "done",
                }
            )
            yield _sse(
                {
                    "type": "plan",
                    "run_id": run_id_str,
                    "tasks": plan,
                    "meta": plan_meta,
                    "needs_confirm": needs_confirm,
                }
            )
            if needs_confirm:
                return

            history = _history(db, chat_id_pk)
            answers_block = _brief_block(brief) or format_answers_for_prompt(answers, questions)
            # Release the DB connection before relaying the whole run.
            db.commit()
            spawn_plan_job(
                run_id=run_pk,
                user_id=user.id,
                project_id=project_id_str,
                history=history,
                user_prompt=run_prompt,
                answers_block=answers_block,
                tasks=plan,
                model=run_model,
                locale=locale,  # type: ignore[arg-type]
            )
            async for chunk in iter_run_event_sse(str(run_pk)):
                yield chunk
        except Exception as exc:
            live = db.get(AgentRun, run_pk)
            if live is not None:
                live.status = "error"
                db.commit()
            yield _error_sse(exc)

    return _event_stream(stream())


@router.post(
    "/projects/{project_id}/chats/{chat_id}/runs/{run_id}/confirm-plan",
    dependencies=[Depends(bind_plan_models)],
)
async def confirm_plan(
    project_id: UUID,
    chat_id: UUID,
    run_id: UUID,
    body: ConfirmPlanRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    locale = resolve_locale(request)
    project, chat, run = _owned_run(db, user, project_id, chat_id, run_id, locale, require_edit=True)
    if codelab_chat.is_codelab_outline_run(run):
        await resolve_generation_auth(db, user)
        return codelab_chat.confirm_codelab_outline(
            db=db,
            run=run,
            project=project,
            plan=body.plan,
            locale=locale,
            resolve_gen_auth=_generation_auth_resolver(user.id, locale, project.id),
            event_stream=_event_stream,
        )
    if deck_chat.is_deck_outline_run(run):
        # Paid-capability checks stay real HTTP statuses, as below.
        await resolve_generation_auth(db, user)
        return deck_chat.confirm_deck_outline(
            db=db,
            run=run,
            project=project,
            plan=body.plan,
            locale=locale,
            resolve_gen_auth=_generation_auth_resolver(user.id, locale, project.id),
            event_stream=_event_stream,
        )
    # "partial" is a plan that ran to the end with some steps skipped — exactly
    # the case the Resume button exists for, so it has to be resumable too.
    if run.status not in ("awaiting_plan_confirm", "error", "partial"):
        raise HTTPException(status_code=400, detail=t("run_invalid_state", locale))  # type: ignore[arg-type]
    # Resolve eagerly before mutating the run so wallet/key failures remain real
    # HTTP statuses; paid RODI enforcement is centralized in this resolver.
    await resolve_generation_auth(db, user)

    plan = body.plan if body.plan else (json.loads(run.plan_json) if run.plan_json else [])
    if not plan:
        raise HTTPException(status_code=400, detail=t("plan_empty", locale))  # type: ignore[arg-type]
    # Everything not already finished goes back in the queue — which, on a
    # resume, is exactly the steps that failed.
    for task in plan:
        if isinstance(task, dict) and task.get("status") != "done":
            task["status"] = "pending"

    run_pk = run.id
    run_prompt = run.prompt or ""
    answers = json.loads(run.answers_json) if run.answers_json else None
    questions = json.loads(run.clarify_json) if run.clarify_json else None
    answers_block = _brief_block(run.brief) or format_answers_for_prompt(answers, questions)
    model = run.model_slug or get_settings().effective_default_model
    project_id_str = str(project.id)
    chat_id_pk = chat.id

    run.plan_json = json.dumps(plan)
    run.status = "running"
    db.commit()

    history = _history(db, chat_id_pk)
    user_id = user.id
    # End the implicit read transaction and release the connection: the SSE
    # relay below runs for the whole plan and must not pin the pool.
    db.close()

    spawn_plan_job(
        run_id=run_pk,
        user_id=user_id,
        project_id=project_id_str,
        history=history,
        user_prompt=run_prompt,
        answers_block=answers_block,
        tasks=plan,
        model=model,
        locale=locale,  # type: ignore[arg-type]
        step_mode=bool(body.step_mode),
    )

    async def stream():
        async for chunk in iter_run_event_sse(str(run_pk)):
            yield chunk

    return _event_stream(stream())


@router.get("/projects/{project_id}/chats/{chat_id}/runs/{run_id}/events")
async def stream_run_events(
    project_id: UUID,
    chat_id: UUID,
    run_id: UUID,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Replay + live SSE for a background plan run (reconnect after refresh)."""
    locale = resolve_locale(request)
    _owned_run(db, user, project_id, chat_id, run_id, locale)
    # The stream below can live for the whole run: release the DB connection
    # NOW or every reconnect pins one until the pool is exhausted.
    db.close()
    after = 0
    try:
        after = max(0, int(request.query_params.get("after") or 0))
    except Exception:
        after = 0

    async def stream():
        async for chunk in iter_run_event_sse(str(run_id), start_after=after):
            yield chunk

    return _event_stream(stream())


@router.post("/projects/{project_id}/chats/{chat_id}/runs/{run_id}/cancel")
def cancel_run(
    project_id: UUID,
    chat_id: UUID,
    run_id: UUID,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    locale = resolve_locale(request)
    _, _, run = _owned_run(db, user, project_id, chat_id, run_id, locale)
    if run.status not in ("running", "awaiting_plan_confirm", "awaiting_clarify"):
        raise HTTPException(status_code=400, detail=t("run_invalid_state", locale))  # type: ignore[arg-type]
    mark_cancelled(str(run.id))
    run.status = "cancelled"
    db.commit()
    return {"ok": True}


@router.post(
    "/projects/{project_id}/chats/{chat_id}/messages/branch", dependencies=[Depends(bind_plan_models)]
)
async def branch_messages(
    project_id: UUID,
    chat_id: UUID,
    body: BranchMessagesRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Truncate chat after a message and send a revised prompt."""
    locale = resolve_locale(request)
    project, chat = _owned_chat(db, user, project_id, chat_id, locale, require_edit=True)
    require_rodi_for_paid_capability(user, db)

    anchor = db.get(Message, body.from_message_id)
    if anchor is None or anchor.chat_id != chat.id or anchor.role != "user":
        raise HTTPException(status_code=404, detail=t("run_not_found", locale))  # type: ignore[arg-type]

    db.query(Message).filter(
        Message.chat_id == chat.id,
        Message.created_at > anchor.created_at,
    ).delete(synchronize_session=False)

    user_content = body.content.strip()
    mode = (body.mode or "agent").strip().lower()
    if mode not in ("agent", "plan"):
        mode = "agent"

    try:
        user_content = await enrich_prompt_with_site_url_captures(
            project_id=str(project.id),
            user_content=user_content,
            locale=locale,
        )
    except RodiumError as exc:
        raise HTTPException(
            status_code=502,
            detail={"code": getattr(exc, "code", None) or "upstream", "message": str(exc)[:500]},
        ) from exc

    anchor.content = user_content
    db.flush()

    resolve_gen_auth = _generation_auth_resolver(user.id, locale)
    if deck_chat.is_document_project(project):
        return deck_chat.start_document_message(
            db=db,
            user=user,
            project=project,
            chat=chat,
            body=body,
            content=user_content,
            mode=mode,
            locale=locale,
            route_for_request=_route_for_request,
            effort_label=effort_label,
            resolve_gen_auth=_generation_auth_resolver(user.id, locale, project.id),
            event_stream=_event_stream,
            anchor=anchor,
        )
    # Messages BEFORE the edited one: editing the very first prompt is still a
    # fresh build (the anchor itself survives the truncation, so counting the
    # whole chat always gave >= 1 and never took the new-project path).
    prior_count = (
        db.query(Message).filter(Message.chat_id == chat.id, Message.created_at < anchor.created_at).count()
    )
    force_scaffold = prior_count == 0
    site_target = _resolve_site_target(str(project.id), body)
    route = classify_and_route(user_content, force_scaffold=force_scaffold)
    route = _route_for_request(route, db, user, getattr(body, "model", None))
    from app.services.history import bind_history_actor

    bind_history_actor(getattr(user, "name", None), user.email)
    route_effort = (
        t("effort_attachments", locale)  # type: ignore[arg-type]
        if has_reference_attachments(user_content) and not route.is_image
        else effort_label(route.tier, locale)  # type: ignore[arg-type]
    )

    run = AgentRun(
        chat_id=chat.id,
        project_id=project.id,
        user_id=user.id,
        mode=mode,
        status="running",
        prompt=user_content,
        task_class=route.task_class,
        model_slug=route.model,
    )
    db.add(run)
    db.commit()
    db.refresh(anchor)
    db.refresh(run)

    user_msg_id = str(anchor.id)
    project_id_str = str(project.id)
    chat_id_pk = chat.id
    run_pk = run.id
    use_single_pass = _should_single_pass(route.task_class, user_content, mode) or _forces_single_pass(
        site_target, mode
    )
    clarify = (
        False
        if use_single_pass
        else needs_clarify(
            user_content,
            force_scaffold=force_scaffold,
            task_class=route.task_class,
        )
    )
    clarity_gauge = (
        not use_single_pass
        and not clarify
        and get_settings().forge_clarity_gauge_enabled
        and clarity_gauge_eligible(user_content, force_scaffold=force_scaffold, task_class=route.task_class)
    )

    # Image requests run in one pass in both modes (see `_image_run_stream`).
    if route.is_image:
        history = _history(db, chat.id)
        user_id = user.id
        db.close()
        return _event_stream(
            _image_run_stream(
                run_pk=run_pk,
                user_msg_id=user_msg_id,
                history=history,
                user_id=user_id,
                project_id=project_id_str,
                user_content=user_content,
                route=route,
                route_effort=route_effort,
                resolve_gen_auth=resolve_gen_auth,
                locale=locale,
            )
        )

    if clarify:

        async def clarify_stream():
            # Same rule as `send_message`: identify the run before doing any
            # slow work, so a drop is reconnectable rather than terminal.
            yield _sse({"type": "user_message", "id": user_msg_id, "run_id": str(run_pk)})
            yield _sse(
                {
                    "type": "route",
                    "task_class": route.task_class,
                    "effort_label": route_effort,
                    "tier": route.tier,
                }
            )
            yield _sse(
                {
                    "type": "step",
                    "id": "clarify",
                    "label": t("step_clarify", locale),
                    "status": "running",
                }
            )
            try:
                questions = await build_clarify_questions_llm(
                    user_content,
                    locale,  # type: ignore[arg-type]
                    auth=await resolve_gen_auth(),
                    model=route.model,
                    force_scaffold=force_scaffold,
                )
            except Exception as exc:
                live = db.get(AgentRun, run_pk)
                if live is not None:
                    live.status = "error"
                    record_run_outcome(live, code=error_code_for(exc), message=str(exc))
                    db.commit()
                yield _error_sse(exc)
                return

            live = db.get(AgentRun, run_pk)
            if live is None:
                yield _error_sse_code("internal", t("run_invalid_state", locale))
                return
            live.clarify_json = json.dumps(questions)
            live.status = "awaiting_clarify"
            db.commit()

            yield _sse(
                {
                    "type": "clarify",
                    "run_id": str(run_pk),
                    "questions": questions,
                }
            )
            yield _sse(
                {
                    "type": "step",
                    "id": "clarify",
                    "label": t("step_clarify", locale),
                    "status": "done",
                }
            )

        return _event_stream(clarify_stream())

    async def branch_stream():
        try:
            yield _sse({"type": "user_message", "id": user_msg_id, "run_id": str(run_pk)})
            yield _sse(
                {
                    "type": "route",
                    "task_class": route.task_class,
                    "effort_label": route_effort,
                    "tier": route.tier,
                }
            )
            gen_auth = await resolve_gen_auth()
            if clarity_gauge:
                outcome = {"paused": False}
                async for evt in _clarity_gate(
                    run_pk=run_pk,
                    prompt=user_content,
                    locale=locale,
                    auth=gen_auth,
                    build_model=route.model,
                    force_scaffold=force_scaffold,
                    outcome=outcome,
                ):
                    yield evt
                if outcome["paused"]:
                    return
            if use_single_pass:
                async for chunk in _iter_single_pass(
                    db=db,
                    run_pk=run_pk,
                    project_id_str=project_id_str,
                    chat_id_pk=chat_id_pk,
                    user_content=user_content,
                    model=route.model,
                    auth=gen_auth,
                    locale=locale,  # type: ignore[arg-type]
                    route_effort=route_effort,
                    user_id=user.id,
                    surgical_edit=_forces_single_pass(site_target, mode)
                    or route.task_class in ("code.edit.small", "text.copy", "text.micro", "code.edit.medium"),
                    carry_references=route.tier != "lite",
                    target=site_target,
                ):
                    yield chunk
                return

            yield _sse(
                {
                    "type": "step",
                    "id": "plan",
                    "label": t("step_plan", locale),
                    "status": "running",
                }
            )
            plan, plan_meta = await build_plan(
                prompt=user_content,
                answers=None,
                task_class=route.task_class,
                auth=gen_auth,
                model=route.model,
                locale=locale,  # type: ignore[arg-type]
                project_id=project_id_str,
                conversation=None if force_scaffold else _history(db, chat_id_pk),
            )
            live = db.get(AgentRun, run_pk)
            if live is None:
                yield _error_sse_code("internal", t("run_invalid_state", locale))
                return
            live.plan_json = json.dumps(plan)
            live.plan_meta_json = json.dumps(plan_meta, ensure_ascii=False) if plan_meta else None
            needs_confirm = _plan_requires_confirm(mode, route.task_class, plan)
            live.status = "awaiting_plan_confirm" if needs_confirm else "running"
            db.commit()
            yield _sse(
                {
                    "type": "step",
                    "id": "plan",
                    "label": t("step_plan", locale),
                    "status": "done",
                }
            )
            yield _sse(
                {
                    "type": "plan",
                    "run_id": str(run_pk),
                    "tasks": plan,
                    "meta": plan_meta,
                    "needs_confirm": needs_confirm,
                }
            )
            if needs_confirm:
                return
            history = _history(db, chat_id_pk)
            # Release the DB connection before relaying the whole run.
            db.commit()
            spawn_plan_job(
                run_id=run_pk,
                user_id=user.id,
                project_id=project_id_str,
                history=history,
                user_prompt=user_content,
                answers_block="",
                tasks=plan,
                model=route.model,
                locale=locale,  # type: ignore[arg-type]
            )
            async for chunk in iter_run_event_sse(str(run_pk)):
                yield chunk
        except Exception as exc:
            err_row = db.get(AgentRun, run_pk)
            if err_row is not None:
                err_row.status = "error"
                db.commit()
            yield _error_sse(exc)

    return _event_stream(branch_stream())
