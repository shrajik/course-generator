"""Dynamic roles/permissions data access - see app/db/models.py's
`RoleDefinition`/`PermissionDefinition`/`RolePermission`/`UserRole`.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PermissionDefinition, RoleDefinition, RolePermission, UserRole


class RoleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_all(self) -> Sequence[RoleDefinition]:
        result = await self.session.scalars(select(RoleDefinition).order_by(RoleDefinition.name))
        return result.all()

    async def get_by_id(self, role_id: uuid.UUID) -> RoleDefinition | None:
        return await self.session.get(RoleDefinition, role_id)

    async def get_by_slug(self, slug: str) -> RoleDefinition | None:
        return await self.session.scalar(select(RoleDefinition).where(RoleDefinition.slug == slug))

    async def get_many_by_id(self, role_ids: Sequence[uuid.UUID]) -> Sequence[RoleDefinition]:
        if not role_ids:
            return []
        result = await self.session.scalars(select(RoleDefinition).where(RoleDefinition.id.in_(role_ids)))
        return result.all()

    async def create(self, role: RoleDefinition) -> RoleDefinition:
        self.session.add(role)
        await self.session.flush()
        return role

    async def update(self, role: RoleDefinition) -> RoleDefinition:
        await self.session.flush()
        return role


class PermissionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_all(self) -> Sequence[PermissionDefinition]:
        result = await self.session.scalars(select(PermissionDefinition).order_by(PermissionDefinition.slug))
        return result.all()

    async def get_many_by_slug(self, slugs: Sequence[str]) -> Sequence[PermissionDefinition]:
        if not slugs:
            return []
        result = await self.session.scalars(
            select(PermissionDefinition).where(PermissionDefinition.slug.in_(slugs))
        )
        return result.all()


class RolePermissionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_permission_slugs_for_role(self, role_id: uuid.UUID) -> Sequence[str]:
        result = await self.session.scalars(
            select(PermissionDefinition.slug)
            .join(RolePermission, RolePermission.permission_id == PermissionDefinition.id)
            .where(RolePermission.role_id == role_id)
        )
        return result.all()

    async def replace_for_role(self, role_id: uuid.UUID, permission_ids: Sequence[uuid.UUID]) -> None:
        """Full replace (not a diff) - the simplest contract for a
        checkbox-grid UI that always submits its current full state."""
        existing = await self.session.scalars(
            select(RolePermission).where(RolePermission.role_id == role_id)
        )
        for row in existing.all():
            await self.session.delete(row)
        await self.session.flush()
        for permission_id in permission_ids:
            self.session.add(RolePermission(role_id=role_id, permission_id=permission_id))
        await self.session.flush()


class UserRoleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_for_user(self, user_id: uuid.UUID) -> Sequence[UserRole]:
        result = await self.session.scalars(select(UserRole).where(UserRole.user_id == user_id))
        return result.all()

    async def list_role_slugs_for_user(self, user_id: uuid.UUID) -> Sequence[str]:
        result = await self.session.scalars(
            select(RoleDefinition.slug)
            .join(UserRole, UserRole.role_id == RoleDefinition.id)
            .where(UserRole.user_id == user_id, RoleDefinition.is_active.is_(True))
        )
        return result.all()

    async def list_user_ids_with_role_slug(self, slug: str) -> Sequence[uuid.UUID]:
        result = await self.session.scalars(
            select(UserRole.user_id)
            .join(RoleDefinition, RoleDefinition.id == UserRole.role_id)
            .where(RoleDefinition.slug == slug)
        )
        return result.all()

    async def replace_for_user(
        self, user_id: uuid.UUID, role_ids: Sequence[uuid.UUID], *, assigned_by: uuid.UUID | None
    ) -> None:
        """Full replace (not a diff): every existing `user_roles` row for
        this user is removed and the given set re-created, each stamped
        with who did it and when (`assigned_by`/`assigned_at`) - the
        per-row "updated by" a role change is tracked with."""
        from datetime import datetime, timezone

        existing = await self.session.scalars(select(UserRole).where(UserRole.user_id == user_id))
        for row in existing.all():
            await self.session.delete(row)
        await self.session.flush()
        now = datetime.now(timezone.utc)
        for role_id in role_ids:
            self.session.add(
                UserRole(user_id=user_id, role_id=role_id, assigned_by=assigned_by, assigned_at=now)
            )
        await self.session.flush()

    async def count_users_for_role(self, role_id: uuid.UUID) -> int:
        return await self.session.scalar(
            select(func.count()).select_from(UserRole).where(UserRole.role_id == role_id)
        ) or 0
