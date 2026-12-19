"""Unified audit-trail data access - see app/db/models.py's `AuditLogEntry`."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLogEntry


class AuditLogRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, entry: AuditLogEntry) -> AuditLogEntry:
        self.session.add(entry)
        await self.session.flush()
        return entry

    def _filtered_query(
        self,
        *,
        category: str | None = None,
        action: str | None = None,
        actor_id=None,
        actor_email: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
    ):
        query = select(AuditLogEntry)
        if category:
            query = query.where(AuditLogEntry.category == category)
        if action:
            query = query.where(AuditLogEntry.action == action)
        if actor_id is not None:
            query = query.where(AuditLogEntry.actor_id == actor_id)
        if actor_email:
            query = query.where(AuditLogEntry.actor_email == actor_email)
        if target_type:
            query = query.where(AuditLogEntry.target_type == target_type)
        if target_id:
            query = query.where(AuditLogEntry.target_id == target_id)
        return query

    async def count(self, **filters) -> int:
        subquery = self._filtered_query(**filters).subquery()
        return await self.session.scalar(select(func.count()).select_from(subquery)) or 0

    async def list(self, limit: int = 50, offset: int = 0, **filters) -> Sequence[AuditLogEntry]:
        result = await self.session.scalars(
            self._filtered_query(**filters)
            .order_by(AuditLogEntry.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return result.all()
