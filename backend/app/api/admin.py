"""Admin-only endpoints."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import get_args
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.api.dependencies import get_current_admin, get_current_super_admin
from app.core.config import get_settings
from app.core.errors import ForbiddenError, NotFoundError
from app.core.pricing import MAI_IMAGE_ESTIMATED_USD_PER_IMAGE, USD_TO_INR_RATE, estimate_call_cost_usd, summarize_cost
from app.db.models import Course, User
from app.db.repositories.audit_logs import AuditLogRepository
from app.db.repositories.courses import CourseRepository
from app.db.repositories.roles import PermissionRepository, RolePermissionRepository, RoleRepository
from app.db.repositories.users import UserRepository
from app.db.session import get_session_factory
from app.schemas.admin import (
    AdminCourseListResponse,
    AdminCourseResponse,
    AdminDashboardResponse,
    AdminModelUsageResponse,
    AdminUserListResponse,
    AdminUserResponse,
    MaiImageCostReconciliation,
    ModelUsageRecord,
    UpdateUserStatusRequest,
    UserRole,
)
from app.schemas.audit_trail import AuditLogEntryOut, AuditLogListResponse
from app.schemas.course import CourseStatus
from app.schemas.roles import PermissionOut, RoleCreate, RoleOut, RoleUpdateRequest, UpdateUserRolesRequest
from app.services import azure_cost_reconciliation, role_service
from app.services.audit_log_service import record_audit_event
from app.services.course_service import CourseService, get_course_service
from app.services.role_service import get_user_role_slugs, role_task_stage_counts

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/health")
async def admin_health(current_admin: User = Depends(get_current_admin)) -> dict[str, str]:
    return {"status": "ok"}


@router.get("/dashboard", response_model=AdminDashboardResponse)
async def admin_dashboard(
    current_admin: User = Depends(get_current_admin),
) -> AdminDashboardResponse:
    async with get_session_factory()() as session:
        users = UserRepository(session)
        courses = CourseRepository(session)
        return AdminDashboardResponse(
            total_users=await users.count(),
            total_courses=await courses.count(),
            system_status="ok",
        )


@router.get("/users", response_model=AdminUserListResponse)
async def admin_users(
    search: str | None = Query(default=None, max_length=320),
    role: UserRole | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    is_verified: bool | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_admin: User = Depends(get_current_admin),
) -> AdminUserListResponse:
    async with get_session_factory()() as session:
        users = UserRepository(session)
        filters = {
            "search": search,
            "role": role,
            "is_active": is_active,
            "is_verified": is_verified,
        }
        user_rows = await users.list(limit=limit, offset=offset, **filters)
        return AdminUserListResponse(
            users=[await _to_admin_user_response(session, user) for user in user_rows],
            total=await users.count(**filters),
            limit=limit,
            offset=offset,
        )


@router.get("/users/{user_id}", response_model=AdminUserResponse)
async def admin_user_detail(
    user_id: UUID,
    current_admin: User = Depends(get_current_admin),
) -> AdminUserResponse:
    async with get_session_factory()() as session:
        user = await UserRepository(session).get_by_id(user_id)
        if user is None:
            raise NotFoundError("User not found")
        return await _to_admin_user_response(session, user)


@router.patch("/users/{user_id}/roles", response_model=AdminUserResponse)
async def update_admin_user_roles(
    user_id: UUID,
    request: UpdateUserRolesRequest,
    current_super_admin: User = Depends(get_current_super_admin),
) -> AdminUserResponse:
    """One person, many roles - replaces the old singular `/role` endpoint.
    SUPER_ADMIN only (tightened from ADMIN+SUPER_ADMIN): the client asked
    specifically that only a super admin can change any person's role.
    Records who did it both per-row (`user_roles.assigned_by`) and in the
    unified audit trail (see `role_service.set_user_roles`)."""
    if user_id == current_super_admin.id:
        raise ForbiddenError("Admins cannot change their own role")

    async with get_session_factory()() as session:
        async with session.begin():
            users = UserRepository(session)
            user = await users.get_by_id(user_id)
            if user is None:
                raise NotFoundError("User not found")
            updated = await role_service.set_user_roles(
                session, user, request.role_ids,
                actor_id=current_super_admin.id, actor_email=current_super_admin.email,
            )
            return await _to_admin_user_response(session, updated)


@router.patch("/users/{user_id}/status", response_model=AdminUserResponse)
async def update_admin_user_status(
    user_id: UUID,
    request: UpdateUserStatusRequest,
    current_admin: User = Depends(get_current_admin),
) -> AdminUserResponse:
    if user_id == current_admin.id:
        raise ForbiddenError("Admins cannot deactivate themselves")

    async with get_session_factory()() as session:
        async with session.begin():
            users = UserRepository(session)
            user = await users.get_by_id(user_id)
            if user is None:
                raise NotFoundError("User not found")
            user.is_active = request.is_active
            user.updated_at = datetime.now(timezone.utc)
            updated = await users.update(user)
            await record_audit_event(
                category="admin",
                action="user_activated" if request.is_active else "user_deactivated",
                actor_id=current_admin.id,
                actor_email=current_admin.email,
                target_type="user",
                target_id=str(user_id),
                session=session,
            )
            return await _to_admin_user_response(session, updated)


# --- Dynamic roles/permissions (data-driven RBAC) -----------------------------
# Roles and their permissions are admin-editable from the frontend instead of
# needing a backend redeploy for every change - see app.services.role_service
# and docs/TASK_MANAGEMENT_DESIGN.md. Reading the catalog is ADMIN+; creating
# or editing a role (which changes what every user holding it can do) is
# SUPER_ADMIN only, same tier as changing a single user's roles.


@router.get("/roles", response_model=list[RoleOut])
async def list_roles(current_admin: User = Depends(get_current_admin)) -> list[RoleOut]:
    async with get_session_factory()() as session:
        roles = await RoleRepository(session).list_all()
        stage_counts = await role_task_stage_counts(session)
        result: list[RoleOut] = []
        for role in roles:
            permissions = await RolePermissionRepository(session).list_permission_slugs_for_role(role.id)
            result.append(
                RoleOut(
                    id=role.id,
                    slug=role.slug,
                    name=role.name,
                    description=role.description,
                    is_system=role.is_system,
                    is_active=role.is_active,
                    permissions=sorted(permissions),
                    task_stage_count=stage_counts.get(role.slug, 0),
                    created_at=role.created_at,
                    updated_at=role.updated_at,
                )
            )
        return result


@router.get("/permissions", response_model=list[PermissionOut])
async def list_permissions(current_admin: User = Depends(get_current_admin)) -> list[PermissionOut]:
    async with get_session_factory()() as session:
        permissions = await PermissionRepository(session).list_all()
        return [
            PermissionOut(id=p.id, slug=p.slug, name=p.name, description=p.description)
            for p in permissions
        ]


@router.post("/roles", response_model=RoleOut)
async def create_role(
    request: RoleCreate,
    current_super_admin: User = Depends(get_current_super_admin),
) -> RoleOut:
    async with get_session_factory()() as session:
        async with session.begin():
            role = await role_service.create_role(
                session,
                slug=request.slug,
                name=request.name,
                description=request.description,
                permission_slugs=request.permission_slugs,
                created_by=current_super_admin.id,
                created_by_email=current_super_admin.email,
            )
            return RoleOut(
                id=role.id,
                slug=role.slug,
                name=role.name,
                description=role.description,
                is_system=role.is_system,
                is_active=role.is_active,
                permissions=sorted(request.permission_slugs),
                task_stage_count=0,
                created_at=role.created_at,
                updated_at=role.updated_at,
            )


@router.patch("/roles/{role_id}", response_model=RoleOut)
async def update_role(
    role_id: UUID,
    request: RoleUpdateRequest,
    current_super_admin: User = Depends(get_current_super_admin),
) -> RoleOut:
    async with get_session_factory()() as session:
        async with session.begin():
            role = await role_service.update_role(
                session,
                role_id,
                name=request.name,
                description=request.description,
                is_active=request.is_active,
                permission_slugs=request.permission_slugs,
                actor_id=current_super_admin.id,
                actor_email=current_super_admin.email,
            )
            permissions = await RolePermissionRepository(session).list_permission_slugs_for_role(role.id)
            stage_counts = await role_task_stage_counts(session)
            return RoleOut(
                id=role.id,
                slug=role.slug,
                name=role.name,
                description=role.description,
                is_system=role.is_system,
                is_active=role.is_active,
                permissions=sorted(permissions),
                task_stage_count=stage_counts.get(role.slug, 0),
                created_at=role.created_at,
                updated_at=role.updated_at,
            )


# --- Unified audit trail --------------------------------------------------
# Admin / Event / Access-security categories - see app.services.audit_log_
# service and app.db.models.AuditLogEntry for the full design rationale.
# Viewing is ADMIN+ (transparency/accountability, not itself a mutation).


@router.get("/audit", response_model=AuditLogListResponse)
async def list_audit_log(
    category: str | None = Query(default=None, pattern="^(admin|event|security)$"),
    action: str | None = Query(default=None, max_length=100),
    actor_id: UUID | None = Query(default=None),
    actor_email: str | None = Query(default=None, max_length=320),
    target_type: str | None = Query(default=None, max_length=50),
    target_id: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_admin: User = Depends(get_current_admin),
) -> AuditLogListResponse:
    async with get_session_factory()() as session:
        repo = AuditLogRepository(session)
        filters = {
            "category": category,
            "action": action,
            "actor_id": actor_id,
            "actor_email": actor_email,
            "target_type": target_type,
            "target_id": target_id,
        }
        rows = await repo.list(limit=limit, offset=offset, **filters)
        return AuditLogListResponse(
            entries=[AuditLogEntryOut.model_validate(row, from_attributes=True) for row in rows],
            total=await repo.count(**filters),
            limit=limit,
            offset=offset,
        )


@router.get("/courses", response_model=AdminCourseListResponse)
async def admin_courses(
    search: str | None = Query(default=None, max_length=320),
    status: CourseStatus | None = Query(default=None),
    review_status: str | None = Query(default=None, max_length=32, pattern="^(draft|in_review|changes_requested|approved)$"),
    owner: str | None = Query(default=None, max_length=320),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_admin: User = Depends(get_current_admin),
) -> AdminCourseListResponse:
    async with get_session_factory()() as session:
        courses = CourseRepository(session)
        filters = {
            "search": search,
            "status": status,
            "owner": owner,
            "review_statuses": [review_status] if review_status else None,
        }
        course_rows = await courses.list(limit=limit, offset=offset, **filters)
        statuses = sorted(set(get_args(CourseStatus)) | set(await courses.distinct_statuses()))
        return AdminCourseListResponse(
            courses=[_to_admin_course_response(course) for course in course_rows],
            total=await courses.count(**filters),
            limit=limit,
            offset=offset,
            statuses=statuses,
        )


@router.get("/courses/{course_id}", response_model=AdminCourseResponse)
async def admin_course_detail(
    course_id: UUID,
    current_admin: User = Depends(get_current_admin),
) -> AdminCourseResponse:
    async with get_session_factory()() as session:
        course = await CourseRepository(session).get_by_id(course_id)
        if course is None:
            raise NotFoundError("Course not found")
        return _to_admin_course_response(course)


# --- AI model usage (MOM Phase 2.2/2.3) ---------------------------------------
# Admin-only, enforced here (`get_current_admin`) rather than left to the
# frontend to hide - a non-admin calling this endpoint directly still gets
# 403. Separate from GET /api/courses/{id}/runs (owner-or-admin), which
# deliberately never exposes payload_json internals - see GenerationRunEntry.


@router.get("/courses/{course_id}/model-usage", response_model=AdminModelUsageResponse)
async def admin_course_model_usage(
    course_id: str,
    current_admin: User = Depends(get_current_admin),
    service: CourseService = Depends(get_course_service),
) -> AdminModelUsageResponse:
    """The full per-call AI model usage (provider/model/purpose/tokens/
    retries/fallback) for this course's most recent generation run - see
    CallRecord/CourseService._finalise. `calls` is empty (not missing) when
    a run exists but made no real AI calls (e.g. a resume with nothing left
    to generate); the whole response is still returned with `job_id=None`
    only when NO run has ever been recorded for this course at all."""
    usage = await service.get_latest_model_usage(course_id)
    if usage is None:
        return AdminModelUsageResponse(course_id=course_id)
    raw_calls = usage["model_usage"]
    breakdown = summarize_cost(raw_calls)
    calls: list[ModelUsageRecord] = []
    for call in raw_calls:
        cost = estimate_call_cost_usd(
            model=call.get("model", ""),
            kind=call.get("kind", ""),
            input_tokens=call.get("input_tokens", 0) or 0,
            output_tokens=call.get("output_tokens", 0) or 0,
            megapixels=call.get("megapixels", 0.0) or 0.0,
        )
        calls.append(
            ModelUsageRecord.model_validate(
                {
                    **call,
                    "cost_inr": round(cost.inr, 4) if cost is not None else None,
                    "cost_estimated": cost.estimated if cost is not None else False,
                }
            )
        )
    return AdminModelUsageResponse(
        course_id=course_id,
        job_id=usage["job_id"],
        run_state=usage["state"],
        run_created_at=usage["created_at"],
        calls=calls,
        by_model_inr=breakdown.by_model,
        total_cost_inr=breakdown.total_inr,
        has_unpriced_models=breakdown.has_unpriced_models,
        has_estimated_models=breakdown.has_estimated_models,
    )


@router.get("/cost/mai-image-reconciliation", response_model=MaiImageCostReconciliation)
async def admin_mai_image_cost_reconciliation(
    current_admin: User = Depends(get_current_admin),
    service: CourseService = Depends(get_course_service),
) -> MaiImageCostReconciliation:
    """Real-vs-estimate comparison for MAI-Image-2.6's per-image cost - see
    app.services.azure_cost_reconciliation's own docstring for the full
    methodology (why grouping by Product avoids the shared-resource
    contamination problem, why the window excludes the most recent couple of
    days). Never raises on Azure Cost Management being unreachable/
    unconfigured - reports `available=False` with a reason instead, same
    philosophy as every other cost-estimation path in this app. Calls Azure
    Cost Management at most once per request - see that module's own
    docstring on why this must stay infrequent (a real, tight rate limit,
    confirmed live) rather than something a UI polls."""
    settings = get_settings()
    static_inr = round(MAI_IMAGE_ESTIMATED_USD_PER_IMAGE * USD_TO_INR_RATE, 4)
    window_start, window_end = azure_cost_reconciliation.reconciliation_window()

    outcome = await azure_cost_reconciliation.fetch_mai_image_actual_cost_inr(
        settings=settings, window_start=window_start, window_end=window_end
    )
    if outcome.error is not None or outcome.total_inr is None:
        return MaiImageCostReconciliation(
            available=False,
            unavailable_reason=outcome.error,
            static_estimate_inr_per_image=static_inr,
            static_estimate_usd_per_image=MAI_IMAGE_ESTIMATED_USD_PER_IMAGE,
        )

    image_count = await service.count_model_calls_in_window(
        model="MAI-Image-2.6",
        start=datetime(window_start.year, window_start.month, window_start.day, tzinfo=timezone.utc),
        end=datetime(window_end.year, window_end.month, window_end.day, tzinfo=timezone.utc),
    )
    measured = azure_cost_reconciliation.measured_inr_per_image(outcome.total_inr, image_count)
    return MaiImageCostReconciliation(
        available=True,
        window_start=window_start,
        window_end=window_end,
        real_image_count=image_count,
        actual_total_cost_inr=round(outcome.total_inr, 4),
        measured_inr_per_image=round(measured, 4) if measured is not None else None,
        static_estimate_inr_per_image=static_inr,
        static_estimate_usd_per_image=MAI_IMAGE_ESTIMATED_USD_PER_IMAGE,
    )


async def _to_admin_user_response(session, user: User) -> AdminUserResponse:
    roles = sorted(await get_user_role_slugs(session, user))
    return AdminUserResponse(
        id=user.id,
        email=user.email,
        role=user.role,
        roles=roles,
        is_active=user.is_active,
        is_verified=user.is_verified,
        created_at=user.created_at,
        updated_at=user.updated_at,
    )


def _to_admin_course_response(course: Course) -> AdminCourseResponse:
    metadata = course.metadata_json or {}
    input_data = course.input_json or {}
    owner = None
    raw_owner = metadata.get("owner")
    if isinstance(raw_owner, str) and raw_owner:
        owner = raw_owner
    run = metadata.get("run")
    run_state = run.get("state") if isinstance(run, dict) and isinstance(run.get("state"), str) else None
    chapters = metadata.get("chapters")
    warnings = metadata.get("warnings")
    quality_snapshot = metadata.get("quality_snapshot")
    quality_outcome = (
        quality_snapshot.get("outcome")
        if isinstance(quality_snapshot, dict) and quality_snapshot.get("outcome") in ("passed", "failed")
        else None
    )
    return AdminCourseResponse(
        id=course.id,
        course_id=course.course_id,
        document_id=course.document_id,
        title=course.title,
        status=course.status,
        review_status=course.review_status or "draft",
        template_id=course.template_id,
        owner=owner,
        target_audience=input_data.get("target_audience") if isinstance(input_data, dict) else None,
        language=input_data.get("language") if isinstance(input_data, dict) else None,
        tone=input_data.get("tone") if isinstance(input_data, dict) else None,
        toc_count=len(input_data.get("toc", [])) if isinstance(input_data, dict) else 0,
        chapters_count=len(chapters) if isinstance(chapters, list) else 0,
        has_blueprint=bool(metadata.get("has_blueprint")),
        has_document=bool(metadata.get("has_document")),
        last_error=metadata.get("last_error") if isinstance(metadata.get("last_error"), str) else None,
        warnings=warnings if isinstance(warnings, list) else [],
        quality_outcome=quality_outcome,
        run_state=run_state,
        metadata=metadata,
        created_at=course.created_at,
        updated_at=course.updated_at,
    )
