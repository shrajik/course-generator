"""Dynamic roles/permissions and the unified audit trail - against a real
PostgreSQL, the same TEST_DATABASE_URL-gated pattern test_task_service.py
already uses. See docs/TASK_MANAGEMENT_DESIGN.md and
app/services/role_service.py for the full design.

HTTP-level coverage of the SUPER_ADMIN-only `/admin/users/{id}/roles`
endpoint and the `/admin/roles` CRUD routes lives in
test_role_authorization.py; this file covers the underlying data/service
layer: backfill correctness, `get_user_role_slugs`/`get_user_permission_
slugs`, `require_permission`, and the audit trail itself.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text

from app.core.errors import ConflictError, ForbiddenError, ValidationFailedError
from app.core.roles import Permission, ROLE_PERMISSIONS, Role
from app.db.repositories.audit_logs import AuditLogRepository
from app.db.repositories.roles import (
    PermissionRepository,
    RolePermissionRepository,
    RoleRepository,
    UserRoleRepository,
)
from app.db.repositories.users import UserRepository
from app.db.session import get_session_factory
from app.schemas.task import TaskTypeCreate, TaskTypeStage
from app.services import role_service
from app.services.role_service import get_user_permission_slugs, get_user_role_slugs

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL is not configured")


async def _make_user(role: str, *, email_prefix: str = "user") -> uuid.UUID:
    user_id = uuid.uuid4()
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO users (id, email, password_hash, role, is_active, is_verified, "
                "created_at, updated_at) VALUES (:i, :e, 'x', :r, true, true, now(), now())"
            ),
            {"i": user_id, "e": f"{email_prefix}-{user_id}@example.com", "r": role},
        )
    return user_id


@pytest.fixture
async def env(db_schema, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", db_schema)
    monkeypatch.setenv("USE_DATABASE", "true")

    class Env:
        pass

    return Env()


async def test_backfill_matches_role_permissions_exactly(env):
    """The migration's seed data must be byte-identical to today's
    ROLE_PERMISSIONS dict - this is the "behaviour unchanged on day one"
    guarantee the whole feature rests on."""
    async with get_session_factory()() as session:
        roles = await RoleRepository(session).list_all()
        by_slug = {r.slug: r for r in roles}
        for role in Role:
            db_role = by_slug.get(role.value)
            assert db_role is not None, f"role {role.value!r} missing from backfill"
            assert db_role.is_system is True

            db_permissions = set(
                await RolePermissionRepository(session).list_permission_slugs_for_role(db_role.id)
            )
            expected = {p.value for p in ROLE_PERMISSIONS[role]}
            assert db_permissions == expected, f"mismatch for role {role.value!r}"


async def test_get_user_role_slugs_unions_primary_and_secondary_roles(env):
    """One person, many roles: the union of `user_roles` and the
    denormalized `User.role` - not a replacement, so every pre-existing
    test/code path that only ever sets `.role` directly keeps authorizing
    identically (see role_service.get_user_role_slugs's own docstring)."""
    user_id = await _make_user("author", email_prefix="union")
    async with get_session_factory()() as session:
        user = await UserRepository(session).get_by_id(user_id)
        assert await get_user_role_slugs(session, user) == {"author"}

        sme_role = await RoleRepository(session).get_by_slug("sme")
        await UserRoleRepository(session).replace_for_user(user_id, [sme_role.id], assigned_by=None)
        await session.commit()

    async with get_session_factory()() as session:
        user = await UserRepository(session).get_by_id(user_id)
        # `user.role` ("author") still counts even though `user_roles` now
        # says "sme" - the union, not either alone.
        assert await get_user_role_slugs(session, user) == {"author", "sme"}


async def test_require_permission_allows_a_user_whose_only_qualifying_role_is_secondary(env):
    """The actual "no more backend changes" lever: a brand-new custom role,
    created purely as data, grants a permission to a user who holds it only
    as a SECONDARY role - no code change, no deploy."""
    from app.api.dependencies import require_permission

    user_id = await _make_user("author", email_prefix="custom-role")
    async with get_session_factory()() as session:
        async with session.begin():
            custom_role = await role_service.create_role(
                session,
                slug=f"content_ops_lead_{uuid.uuid4().hex[:8]}",
                name="Content Ops Lead",
                description="",
                permission_slugs=[Permission.MANAGE_TASK_TYPES.value],
                created_by=None,
            )
            user = await UserRepository(session).get_by_id(user_id)
            await role_service.set_user_roles(session, user, [custom_role.id], actor_id=None)

    async with get_session_factory()() as session:
        user = await UserRepository(session).get_by_id(user_id)
        dependency = require_permission(Permission.MANAGE_TASK_TYPES)
        # Dependency functions built by require_permission open their own
        # session internally - calling it directly (bypassing FastAPI's
        # Depends) still exercises the real check.
        result = await dependency(current_user=user)
        assert result is user

        denied = require_permission(Permission.MANAGE_USERS_AND_ROLES)
        with pytest.raises(ForbiddenError):
            await denied(current_user=user)


async def test_create_role_rejects_duplicate_slug(env):
    slug = f"dup_role_{uuid.uuid4().hex[:8]}"
    async with get_session_factory()() as session:
        async with session.begin():
            await role_service.create_role(
                session, slug=slug, name="Dup", description="", permission_slugs=[], created_by=None
            )
    async with get_session_factory()() as session:
        async with session.begin():
            with pytest.raises(ConflictError):
                await role_service.create_role(
                    session, slug=slug, name="Dup 2", description="", permission_slugs=[], created_by=None
                )


async def test_create_role_rejects_unknown_permission_slug(env):
    async with get_session_factory()() as session:
        async with session.begin():
            with pytest.raises(ValidationFailedError):
                await role_service.create_role(
                    session,
                    slug=f"bad_perm_role_{uuid.uuid4().hex[:8]}",
                    name="Bad",
                    description="",
                    permission_slugs=["not_a_real_permission"],
                    created_by=None,
                )


async def test_update_role_cannot_deactivate_a_system_role(env):
    async with get_session_factory()() as session:
        async with session.begin():
            author_role = await RoleRepository(session).get_by_slug("author")
            with pytest.raises(ValidationFailedError):
                await role_service.update_role(
                    session, author_role.id, name=None, description=None,
                    is_active=False, permission_slugs=None, actor_id=None,
                )


async def test_set_user_roles_records_assigned_by_and_audit_log_entry(env):
    """The client's explicit "updated by" requirement: both the per-row
    `user_roles.assigned_by` and a durable `AuditLogEntry` (full history,
    not just the latest value)."""
    super_admin_id = await _make_user("super_admin", email_prefix="actor")
    target_id = await _make_user("author", email_prefix="target")

    async with get_session_factory()() as session:
        async with session.begin():
            manager_role = await RoleRepository(session).get_by_slug("manager")
            target = await UserRepository(session).get_by_id(target_id)
            await role_service.set_user_roles(session, target, [manager_role.id], actor_id=super_admin_id)

    async with get_session_factory()() as session:
        user_roles = await UserRoleRepository(session).list_for_user(target_id)
        assert len(user_roles) == 1
        assert user_roles[0].role_id == manager_role.id
        assert user_roles[0].assigned_by == super_admin_id

        entries = await AuditLogRepository(session).list(
            category="admin", action="roles_changed", target_type="user", target_id=str(target_id)
        )
        assert len(entries) == 1
        assert entries[0].actor_id == super_admin_id
        assert entries[0].detail["new_roles"] == ["manager"]


async def test_role_task_stage_counts_reflects_task_type_stages(env):
    from app.services.task_service import TaskService

    service = TaskService()
    await service.create_task_type(
        TaskTypeCreate(
            slug=f"stage-count-{uuid.uuid4().hex[:8]}",
            name="Stage Count Probe",
            stages=[
                TaskTypeStage(key="review", label="Review", responsible_role="sme", sla_hours=24),
            ],
        ),
        created_by=None,
    )

    async with get_session_factory()() as session:
        counts = await role_service.role_task_stage_counts(session)
        assert counts.get("sme", 0) >= 1
