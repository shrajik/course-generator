"""Dynamic roles/permissions - the authorization logic that makes
`User.role` a denormalized cache instead of the source of truth. See
app/db/models.py's `RoleDefinition`/`PermissionDefinition`/`RolePermission`/
`UserRole` docstrings for the full design rationale.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, ValidationFailedError
from app.db.models import PermissionDefinition, RoleDefinition, RolePermission, User
from app.db.repositories.roles import (
    PermissionRepository,
    RolePermissionRepository,
    RoleRepository,
    UserRoleRepository,
)
from app.db.repositories.users import UserRepository
from app.services.audit_log_service import record_audit_event


async def get_user_role_slugs(session: AsyncSession, user: User) -> set[str]:
    """The user's EFFECTIVE role set: their `user_roles` rows (the real,
    multi-role source of truth) UNION with their denormalized `User.role`.

    The union (not just `user_roles` alone) matters for backward
    compatibility: any code or test that creates/updates a `User` by
    setting `.role` directly - without also writing a matching
    `user_roles` row - still authorizes exactly as it did before this
    feature existed, rather than silently losing access."""
    slugs = set(await UserRoleRepository(session).list_role_slugs_for_user(user.id))
    if user.role:
        slugs.add(user.role)
    return slugs


async def get_user_permission_slugs(session: AsyncSession, user: User) -> set[str]:
    """Union of every permission granted by any role in the user's
    effective role set (see `get_user_role_slugs`)."""
    role_slugs = await get_user_role_slugs(session, user)
    if not role_slugs:
        return set()
    result = await session.scalars(
        select(PermissionDefinition.slug)
        .join(RolePermission, RolePermission.permission_id == PermissionDefinition.id)
        .join(RoleDefinition, RoleDefinition.id == RolePermission.role_id)
        .where(RoleDefinition.slug.in_(role_slugs), RoleDefinition.is_active.is_(True))
    )
    return set(result.all())


async def role_task_stage_counts(session: AsyncSession) -> dict[str, int]:
    """How many TaskType stages (across every ACTIVE task type) currently
    name each role slug as `responsible_role` - an informational
    cross-reference for the `/admin/roles` page so an admin can see a role
    with zero task responsibility at a glance. Not a hard constraint - a
    purely organizational role can legitimately have none."""
    from app.db.repositories.tasks import TaskTypeRepository

    task_types = await TaskTypeRepository(session).list_active()
    counts: dict[str, int] = {}
    for task_type in task_types:
        for stage in task_type.stages_json:
            role_slug = stage.get("responsible_role")
            if role_slug:
                counts[role_slug] = counts.get(role_slug, 0) + 1
    return counts


async def create_role(
    session: AsyncSession, *, slug: str, name: str, description: str,
    permission_slugs: list[str], created_by: uuid.UUID | None, created_by_email: str | None = None,
) -> RoleDefinition:
    if await RoleRepository(session).get_by_slug(slug) is not None:
        raise ConflictError(f"A role with slug '{slug}' already exists")
    permissions = await PermissionRepository(session).get_many_by_slug(permission_slugs)
    found_slugs = {p.slug for p in permissions}
    missing = set(permission_slugs) - found_slugs
    if missing:
        raise ValidationFailedError(f"Unknown permission(s): {', '.join(sorted(missing))}")
    now = datetime.now(timezone.utc)
    role = RoleDefinition(
        slug=slug, name=name, description=description, is_system=False, is_active=True,
        created_by=created_by, created_at=now, updated_at=now,
    )
    await RoleRepository(session).create(role)
    await RolePermissionRepository(session).replace_for_role(role.id, [p.id for p in permissions])
    await record_audit_event(
        category="admin", action="role_created", actor_id=created_by, actor_email=created_by_email,
        target_type="role", target_id=str(role.id),
        detail={"slug": role.slug, "permissions": sorted(found_slugs)}, session=session,
    )
    return role


async def update_role(
    session: AsyncSession, role_id: uuid.UUID, *, name: str | None, description: str | None,
    is_active: bool | None, permission_slugs: list[str] | None, actor_id: uuid.UUID | None,
    actor_email: str | None = None,
) -> RoleDefinition:
    role = await RoleRepository(session).get_by_id(role_id)
    if role is None:
        raise NotFoundError(f"No role {role_id}")
    changes: dict[str, list] = {}
    if name is not None and name != role.name:
        changes["name"] = [role.name, name]
        role.name = name
    if description is not None and description != role.description:
        changes["description"] = [role.description, description]
        role.description = description
    if is_active is not None and is_active != role.is_active:
        if role.is_system and not is_active:
            raise ValidationFailedError("A system role cannot be deactivated")
        changes["is_active"] = [role.is_active, is_active]
        role.is_active = is_active
    role.updated_at = datetime.now(timezone.utc)
    await RoleRepository(session).update(role)
    if permission_slugs is not None:
        permissions = await PermissionRepository(session).get_many_by_slug(permission_slugs)
        found_slugs = {p.slug for p in permissions}
        missing = set(permission_slugs) - found_slugs
        if missing:
            raise ValidationFailedError(f"Unknown permission(s): {', '.join(sorted(missing))}")
        await RolePermissionRepository(session).replace_for_role(role.id, [p.id for p in permissions])
        changes["permissions"] = sorted(found_slugs)
    if changes:
        await record_audit_event(
            category="admin", action="role_updated", actor_id=actor_id, actor_email=actor_email,
            target_type="role", target_id=str(role.id), detail={"changes": changes}, session=session,
        )
    return role


async def set_user_roles(
    session: AsyncSession, user: User, role_ids: list[uuid.UUID], *, actor_id: uuid.UUID | None,
    actor_email: str | None = None,
) -> User:
    """Replaces a user's whole role set - one person, many roles. The
    FIRST id in `role_ids` becomes the user's denormalized "primary role"
    (`User.role`), whatever order the caller submits. Records one
    `AuditLogEntry` (category='admin', action='roles_changed') with the
    before/after role slugs - the full-history counterpart to each
    `user_roles` row's own `assigned_by`/`assigned_at`."""
    roles = await RoleRepository(session).get_many_by_id(role_ids)
    found_ids = {r.id for r in roles}
    missing = [rid for rid in role_ids if rid not in found_ids]
    if missing:
        raise ValidationFailedError(f"Unknown role id(s): {', '.join(str(m) for m in missing)}")
    old_slugs = sorted(await get_user_role_slugs(session, user))
    # Preserve the caller's own order (it decides which role is primary),
    # not `roles`' arbitrary DB-fetch order.
    by_id = {r.id: r for r in roles}
    ordered_roles = [by_id[rid] for rid in role_ids]

    await UserRoleRepository(session).replace_for_user(
        user.id, [r.id for r in ordered_roles], assigned_by=actor_id
    )
    user.role = ordered_roles[0].slug
    user.updated_at = datetime.now(timezone.utc)
    await UserRepository(session).update(user)

    new_slugs = sorted({r.slug for r in ordered_roles})
    await record_audit_event(
        category="admin", action="roles_changed", actor_id=actor_id, actor_email=actor_email,
        target_type="user", target_id=str(user.id),
        detail={"old_roles": old_slugs, "new_roles": new_slugs}, session=session,
    )
    return user


async def ensure_user_has_role_slug(
    session: AsyncSession, user_id: uuid.UUID, role_slug: str, *, assigned_by: uuid.UUID | None = None
) -> None:
    """Gives a newly-registered user a real `user_roles` row matching their
    `User.role` at signup, so the multi-role system has something to build
    on from day one rather than relying solely on the `User.role` fallback
    in `get_user_role_slugs`. A no-op (not an error) if `role_slug` doesn't
    match any known `RoleDefinition` - e.g. a DB that hasn't run the
    dynamic-roles migration's backfill yet, or a test fixture that never
    seeded roles; `get_user_role_slugs`'s own fallback still covers that
    user correctly either way."""
    role = await RoleRepository(session).get_by_slug(role_slug)
    if role is None:
        return
    existing = await UserRoleRepository(session).list_role_slugs_for_user(user_id)
    if role_slug in existing:
        return
    now = datetime.now(timezone.utc)
    from app.db.models import UserRole

    session.add(UserRole(user_id=user_id, role_id=role.id, assigned_by=assigned_by, assigned_at=now))
    await session.flush()
