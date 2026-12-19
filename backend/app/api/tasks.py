"""Task Management System API - see docs/TASK_MANAGEMENT_DESIGN.md §4.

`POST /tasks/{id}/action` is the single endpoint that implements Accept/
Return/Hold for every stage (see `TaskService.apply_action`'s own
docstring) - no per-role endpoint, since the stage definition already says
who may act. Every endpoint below leaves domain errors (`NotFoundError`,
`ConflictError`, `ValidationFailedError`) to propagate - `app/main.py`'s
global `CourseCreatorError` handler converts them to the right HTTP status,
the same convention every other router in this codebase already follows.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import FileResponse

from datetime import datetime, timezone

from app.api.dependencies import get_current_user, get_request_context, require_roles
from app.core.config import get_settings
from app.core.errors import NotFoundError, ValidationFailedError
from app.core.request_context import RequestContext
from app.core.roles import Role
from app.services.role_service import get_user_role_slugs
from app.db.models import TemplateAccessGrant as TemplateAccessGrantRow
from app.db.models import User
from app.db.repositories.tasks import (
    TaskAssignmentRepository,
    TaskEvidenceRepository,
    TaskRepository,
    TaskTypeRepository,
    TemplateAccessGrantRepository,
)
from app.db.repositories.courses import CourseRepository
from app.db.repositories.roles import UserRoleRepository
from app.db.repositories.users import UserRepository
from app.db.session import get_session_factory
from app.schemas.task import (
    Task,
    TaskActionRequest,
    TaskCreate,
    TaskDeliverToClientRequest,
    TaskDetail,
    TaskAssigneeWorkload,
    TaskStageCount,
    TaskStats,
    TaskSubmitRequest,
    TaskType,
    TaskTypeCreate,
    TaskTypeStage,
    TaskUpdate,
    TemplateAccessGrant,
    TemplateAccessGrantCreate,
)
from app.services.task_service import TaskService, get_task_service

router = APIRouter(prefix="/api", tags=["tasks"])

_MAX_EVIDENCE_BYTES = 25 * 1024 * 1024  # 25MB, same ceiling the course-template upload already uses


def _service() -> TaskService:
    return get_task_service()


def _to_task_type(row) -> TaskType:
    return TaskType(
        id=row.id,
        slug=row.slug,
        name=row.name,
        description=row.description,
        version=row.version,
        is_current=row.is_current,
        is_active=row.is_active,
        stages=row.stages_json,
        created_by=row.created_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _to_task(row) -> Task:
    async with get_session_factory()() as session:
        task_type = await TaskTypeRepository(session).get_by_id(row.task_type_id)
    stages = [TaskTypeStage(**stage) for stage in (task_type.stages_json if task_type else [])]
    current_stage = next((stage for stage in stages if stage.key == row.current_stage_key), None)
    if current_stage is None:
        # Defensive only - a task's own current_stage_key always comes from
        # its task_type's own stages_json, so this should never trigger.
        current_stage = TaskTypeStage(key=row.current_stage_key, label=row.current_stage_key, responsible_role="author")
    return Task(
        id=row.id,
        task_type_id=row.task_type_id,
        task_type_name=task_type.name if task_type else "",
        course_pk=row.course_pk,
        title=row.title,
        current_stage_key=row.current_stage_key,
        current_stage=current_stage,
        stages=stages,
        status=row.status,
        owner_id=row.owner_id,
        template_id=row.template_id,
        due_at=row.due_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        completed_at=row.completed_at,
    )


async def _to_task_detail(row) -> TaskDetail:
    base = (await _to_task(row)).model_dump()
    return TaskDetail(
        **base,
        assignments=[
            {
                "id": a.id,
                "task_id": a.task_id,
                "stage_key": a.stage_key,
                "assignee_id": a.assignee_id,
                "assigned_by": a.assigned_by,
                "assigned_at": a.assigned_at,
                "action": a.action,
                "actioned_at": a.actioned_at,
                "comment": a.comment,
            }
            for a in row.assignments
        ],
        transitions=[
            {
                "id": t.id,
                "task_id": t.task_id,
                "from_stage_key": t.from_stage_key,
                "to_stage_key": t.to_stage_key,
                "action": t.action,
                "actor_id": t.actor_id,
                "actor_email": t.actor_email,
                "comment": t.comment,
                "ip_address": t.ip_address,
                "user_agent": t.user_agent,
                "device_label": t.device_label,
                "geo_city": t.geo_city,
                "geo_country": t.geo_country,
                "created_at": t.created_at,
            }
            for t in row.transitions
        ],
        evidence=[
            {
                "id": e.id,
                "task_id": e.task_id,
                "transition_id": e.transition_id,
                "uploaded_by": e.uploaded_by,
                "file_path": e.file_path,
                "original_filename": e.original_filename,
                "mime_type": e.mime_type,
                "size_bytes": e.size_bytes,
                "created_at": e.created_at,
            }
            for e in row.evidence
        ],
    )


@router.post("/task-types", status_code=201, response_model=TaskType)
async def create_task_type(
    request: TaskTypeCreate,
    service: TaskService = Depends(_service),
    current_user: User = Depends(require_roles(Role.ADMIN, Role.SUPER_ADMIN)),
) -> TaskType:
    row = await service.create_task_type(request, created_by=current_user.id)
    return _to_task_type(row)


@router.get("/task-types", response_model=list[TaskType])
async def list_task_types(
    service: TaskService = Depends(_service),
    current_user: User = Depends(get_current_user),
) -> list[TaskType]:
    rows = await service.list_active_task_types()
    return [_to_task_type(row) for row in rows]


@router.get("/templates/{template_id}/grants", response_model=list[TemplateAccessGrant])
async def list_template_access_grants(
    template_id: str,
    current_user: User = Depends(require_roles(Role.ADMIN, Role.SUPER_ADMIN)),
) -> list[TemplateAccessGrant]:
    async with get_session_factory()() as session:
        repo = TemplateAccessGrantRepository(session)
        rows = await repo.list_for_template(template_id)
        users = UserRepository(session)
        result = []
        for row in rows:
            user = await users.get_by_id(row.user_id)
            result.append(
                TemplateAccessGrant(
                    id=row.id,
                    template_id=row.template_id,
                    user_id=row.user_id,
                    user_email=user.email if user else None,
                    granted_by=row.granted_by,
                    granted_at=row.granted_at,
                    revoked_at=row.revoked_at,
                )
            )
        return result


@router.post("/templates/{template_id}/grants", status_code=201, response_model=TemplateAccessGrant)
async def grant_template_access(
    template_id: str,
    request: TemplateAccessGrantCreate,
    current_user: User = Depends(require_roles(Role.ADMIN, Role.SUPER_ADMIN)),
) -> TemplateAccessGrant:
    async with get_session_factory()() as session:
        async with session.begin():
            repo = TemplateAccessGrantRepository(session)
            now = datetime.now(timezone.utc)
            row = TemplateAccessGrantRow(
                template_id=template_id,
                user_id=request.user_id,
                granted_by=current_user.id,
                granted_at=now,
            )
            await repo.create(row)
            granted_user = await UserRepository(session).get_by_id(request.user_id)
    return TemplateAccessGrant(
        id=row.id,
        template_id=row.template_id,
        user_id=row.user_id,
        user_email=granted_user.email if granted_user else None,
        granted_by=row.granted_by,
        granted_at=row.granted_at,
        revoked_at=row.revoked_at,
    )


@router.delete("/templates/{template_id}/grants/{user_id}", status_code=204)
async def revoke_template_access(
    template_id: str,
    user_id: uuid.UUID,
    current_user: User = Depends(require_roles(Role.ADMIN, Role.SUPER_ADMIN)),
) -> None:
    async with get_session_factory()() as session:
        async with session.begin():
            repo = TemplateAccessGrantRepository(session)
            grant = await repo.get_active(template_id, user_id)
            if grant is not None:
                grant.revoked_at = datetime.now(timezone.utc)
                await session.flush()


@router.get("/users/by-role")
async def list_users_by_role(
    role: Role = Query(...),
    current_user: User = Depends(
        require_roles(Role.AUTHOR, Role.MANAGER, Role.ADMIN, Role.SUPER_ADMIN)
    ),
) -> list[dict]:
    """A minimal assignee picker for `submit_task` - just enough (id, email)
    to populate a dropdown, never the full admin user record. Looks at a
    user's EFFECTIVE role set (primary `User.role` union their
    `user_roles` rows), not just the primary field - a person whose only
    SME-ness is a secondary role must still show up here (one person, many
    roles)."""
    async with get_session_factory()() as session:
        primary_rows = await UserRepository(session).list(limit=200, role=role.value, is_active=True)
        seen = {row.id for row in primary_rows}
        result = [{"id": str(row.id), "email": row.email} for row in primary_rows]
        secondary_ids = await UserRoleRepository(session).list_user_ids_with_role_slug(role.value)
        for user_id in secondary_ids:
            if user_id in seen:
                continue
            user = await UserRepository(session).get_by_id(user_id)
            if user is not None and user.is_active:
                seen.add(user_id)
                result.append({"id": str(user.id), "email": user.email})
        return result


@router.post("/tasks", status_code=201, response_model=Task)
async def create_task(
    request: TaskCreate,
    service: TaskService = Depends(_service),
    current_user: User = Depends(require_roles(Role.AUTHOR)),
    context: RequestContext = Depends(get_request_context),
) -> Task:
    if request.course_id and not request.course_pk:
        async with get_session_factory()() as session:
            course = await CourseRepository(session).get_by_course_id(request.course_id)
        if course is None:
            raise NotFoundError("No course with that id")
        request = request.model_copy(update={"course_pk": course.id})
    row = await service.create_task(request, owner_id=current_user.id, context=context)
    return await _to_task(row)


@router.patch("/tasks/{task_id}", response_model=Task)
async def update_task(
    task_id: uuid.UUID,
    request: TaskUpdate,
    service: TaskService = Depends(_service),
    current_user: User = Depends(require_roles(Role.AUTHOR)),
) -> Task:
    row = await service.update_task(task_id, request, actor_id=current_user.id)
    return await _to_task(row)


@router.post("/tasks/{task_id}/submit", response_model=Task)
async def submit_task(
    task_id: uuid.UUID,
    request: TaskSubmitRequest,
    service: TaskService = Depends(_service),
    current_user: User = Depends(require_roles(Role.AUTHOR)),
    context: RequestContext = Depends(get_request_context),
) -> Task:
    row = await service.submit_task(task_id, request, actor_id=current_user.id, context=context)
    return await _to_task(row)


@router.post("/tasks/{task_id}/action", response_model=Task)
async def act_on_task(
    task_id: uuid.UUID,
    request: TaskActionRequest,
    service: TaskService = Depends(_service),
    current_user: User = Depends(require_roles(Role.SME, Role.QA)),
    context: RequestContext = Depends(get_request_context),
) -> Task:
    row = await service.apply_action(task_id, request, actor_id=current_user.id, context=context)
    return await _to_task(row)


@router.post("/tasks/{task_id}/evidence", status_code=201)
async def upload_task_evidence(
    task_id: uuid.UUID,
    file: UploadFile = File(...),
    service: TaskService = Depends(_service),
    current_user: User = Depends(require_roles(Role.SME, Role.QA)),
) -> dict:
    data = await file.read()
    if len(data) > _MAX_EVIDENCE_BYTES:
        raise ValidationFailedError(
            f"Evidence file is too large ({len(data)} bytes, max {_MAX_EVIDENCE_BYTES})"
        )
    directory = get_settings().data_dir / "task_evidence" / str(task_id)
    directory.mkdir(parents=True, exist_ok=True)
    stored_name = f"{uuid.uuid4()}_{file.filename or 'upload'}"
    dest = directory / stored_name
    dest.write_bytes(data)
    evidence = await service.add_evidence(
        task_id,
        uploaded_by=current_user.id,
        file_path=str(dest.relative_to(get_settings().data_dir)),
        original_filename=file.filename or stored_name,
        mime_type=file.content_type or "application/octet-stream",
        size_bytes=len(data),
    )
    return {
        "id": str(evidence.id),
        "original_filename": evidence.original_filename,
        "size_bytes": evidence.size_bytes,
    }


@router.get("/tasks/{task_id}/evidence/{evidence_id}/download")
async def download_task_evidence(
    task_id: uuid.UUID,
    evidence_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
) -> FileResponse:
    async with get_session_factory()() as session:
        evidence = await TaskEvidenceRepository(session).get_by_id(evidence_id)
        if evidence is None or evidence.task_id != task_id:
            raise NotFoundError(f"No evidence {evidence_id} on task {task_id}")
        path = get_settings().data_dir / evidence.file_path
        return FileResponse(
            path,
            media_type=evidence.mime_type,
            filename=evidence.original_filename,
        )


@router.get("/tasks/stats", response_model=TaskStats)
async def get_task_stats(
    current_user: User = Depends(require_roles(Role.MANAGER, Role.ADMIN, Role.SUPER_ADMIN)),
) -> TaskStats:
    """Aggregate counts for the Tasks dashboard (design doc §6): how many
    open tasks sit at each stage, how many are overdue, and how loaded each
    reviewer currently is. Privileged roles only, same as `list_tasks`'s
    unfiltered view - an individual contributor's own queue is already
    visible via `GET /tasks`."""
    async with get_session_factory()() as session:
        task_repo = TaskRepository(session)
        open_rows = await task_repo.list_filtered(limit=10_000)
        open_rows = [row for row in open_rows if row.status not in ("completed", "cancelled")]

        type_repo = TaskTypeRepository(session)
        by_stage_counts: dict[tuple[str, str, str], int] = {}
        for row in open_rows:
            task_type = await type_repo.get_by_id(row.task_type_id)
            stages = [TaskTypeStage(**stage) for stage in (task_type.stages_json if task_type else [])]
            stage = next((s for s in stages if s.key == row.current_stage_key), None)
            key = (
                task_type.name if task_type else "Unknown",
                row.current_stage_key,
                stage.label if stage else row.current_stage_key,
            )
            by_stage_counts[key] = by_stage_counts.get(key, 0) + 1

        workload_rows = await TaskAssignmentRepository(session).count_open_by_assignee()
        users = UserRepository(session)
        by_assignee = []
        for assignee_id, count in workload_rows:
            user = await users.get_by_id(assignee_id)
            by_assignee.append(
                TaskAssigneeWorkload(assignee_id=assignee_id, assignee_email=user.email if user else None, count=count)
            )
        by_assignee.sort(key=lambda row: row.count, reverse=True)

        return TaskStats(
            by_stage=[
                TaskStageCount(task_type_name=name, stage_key=stage_key, stage_label=label, count=count)
                for (name, stage_key, label), count in sorted(by_stage_counts.items(), key=lambda kv: -kv[1])
            ],
            by_assignee=by_assignee,
            overdue_count=sum(1 for row in open_rows if row.status == "overdue"),
            total_open=len(open_rows),
        )


@router.get("/tasks/{task_id}", response_model=TaskDetail)
async def get_task(
    task_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
) -> TaskDetail:
    async with get_session_factory()() as session:
        repo = TaskRepository(session)
        row = await repo.get_with_history(task_id)
        if row is None:
            raise NotFoundError(f"No task {task_id}")
        return await _to_task_detail(row)


@router.get("/tasks", response_model=list[Task])
async def list_tasks(
    status: str | None = Query(default=None),
    assigned_to_me: bool = Query(default=False),
    current_user: User = Depends(get_current_user),
) -> list[Task]:
    """The Admin Dashboard's own data source (design doc §6) - `MANAGER`
    (Project Coordinator) and above get every task by default; anyone else
    only ever sees tasks they own (e.g. an AUTHOR's own created tasks) or
    are assigned to (e.g. an SME/QA's review queue), enforced here rather
    than at the repository layer so the filter logic stays in one visible
    place."""
    async with get_session_factory()() as session:
        role_slugs = await get_user_role_slugs(session, current_user)
        is_privileged = bool(
            role_slugs & {Role.MANAGER.value, Role.ADMIN.value, Role.SUPER_ADMIN.value}
        )
        repo = TaskRepository(session)
        if is_privileged and not assigned_to_me:
            rows = await repo.list_filtered(status=status)
        else:
            assigned = await repo.list_filtered(status=status, assigned_to=current_user.id)
            owned = (
                []
                if assigned_to_me
                else await repo.list_filtered(status=status, owner_id=current_user.id)
            )
            rows = list({r.id: r for r in [*assigned, *owned]}.values())
        return [await _to_task(row) for row in rows]


@router.post("/tasks/{task_id}/deliver-to-client", response_model=Task)
async def deliver_to_client(
    task_id: uuid.UUID,
    request: TaskDeliverToClientRequest,
    service: TaskService = Depends(_service),
    current_user: User = Depends(require_roles(Role.AUTHOR)),
    context: RequestContext = Depends(get_request_context),
) -> Task:
    row = await service.deliver_to_client(task_id, request, actor_id=current_user.id, context=context)
    return await _to_task(row)
