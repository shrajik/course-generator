"""Task Management System data access.

See docs/TASK_MANAGEMENT_DESIGN.md for the full design.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import (
    Task,
    TaskAssignment,
    TaskEvidence,
    TaskTransition,
    TaskType,
    TemplateAccessGrant,
)


class TaskTypeRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, task_type: TaskType) -> TaskType:
        self.session.add(task_type)
        await self.session.flush()
        return task_type

    async def get_by_id(self, pk: uuid.UUID) -> TaskType | None:
        return await self.session.get(TaskType, pk)

    async def get_current_for_slug(self, slug: str) -> TaskType | None:
        return await self.session.scalar(
            select(TaskType).where(TaskType.slug == slug, TaskType.is_current.is_(True))
        )

    async def list_versions(self, slug: str) -> Sequence[TaskType]:
        result = await self.session.scalars(
            select(TaskType).where(TaskType.slug == slug).order_by(TaskType.version.desc())
        )
        return result.all()

    async def clear_current(self, slug: str) -> None:
        rows = await self.list_versions(slug)
        for row in rows:
            row.is_current = False
        if rows:
            await self.session.flush()

    async def list_active(self) -> Sequence[TaskType]:
        result = await self.session.scalars(
            select(TaskType)
            .where(TaskType.is_current.is_(True), TaskType.is_active.is_(True))
            .order_by(TaskType.name)
        )
        return result.all()


class TaskRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, task: Task) -> Task:
        self.session.add(task)
        await self.session.flush()
        return task

    async def get_by_id(self, pk: uuid.UUID) -> Task | None:
        return await self.session.get(Task, pk)

    async def get_with_history(self, pk: uuid.UUID) -> Task | None:
        return await self.session.scalar(
            select(Task)
            .where(Task.id == pk)
            .options(
                selectinload(Task.assignments),
                selectinload(Task.transitions),
                selectinload(Task.evidence),
            )
        )

    async def update(self, task: Task) -> Task:
        await self.session.flush()
        return task

    async def list_filtered(
        self,
        *,
        status: str | None = None,
        assigned_to: uuid.UUID | None = None,
        owner_id: uuid.UUID | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Sequence[Task]:
        """Role-scoped task listing - the Admin Dashboard's own data source
        (see design doc §6: ongoing/overdue/by-stage/by-assignee are all
        plain filters over this one query, never a separate aggregation
        table)."""
        query = select(Task)
        if status is not None:
            query = query.where(Task.status == status)
        if owner_id is not None:
            query = query.where(Task.owner_id == owner_id)
        if assigned_to is not None:
            query = query.join(TaskAssignment, TaskAssignment.task_id == Task.id).where(
                TaskAssignment.assignee_id == assigned_to,
                TaskAssignment.action.is_(None),
            )
        result = await self.session.scalars(
            query.order_by(Task.created_at.desc()).limit(limit).offset(offset)
        )
        return result.all()

    async def list_overdue_candidates(self, *, now: datetime) -> Sequence[Task]:
        """Tasks whose `due_at` has passed but are still flagged `ongoing` -
        `TaskOverdueWorker`'s own scan (see design doc §5): flips them to
        `overdue` and fires exactly one notification per task."""
        result = await self.session.scalars(
            select(Task).where(Task.status == "ongoing", Task.due_at.is_not(None), Task.due_at < now)
        )
        return result.all()


class TaskAssignmentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, assignment: TaskAssignment) -> TaskAssignment:
        self.session.add(assignment)
        await self.session.flush()
        return assignment

    async def list_for_stage(self, task_id: uuid.UUID, stage_key: str) -> Sequence[TaskAssignment]:
        result = await self.session.scalars(
            select(TaskAssignment).where(
                TaskAssignment.task_id == task_id, TaskAssignment.stage_key == stage_key
            )
        )
        return result.all()

    async def get_pending_for_assignee(
        self, task_id: uuid.UUID, stage_key: str, assignee_id: uuid.UUID
    ) -> TaskAssignment | None:
        return await self.session.scalar(
            select(TaskAssignment).where(
                TaskAssignment.task_id == task_id,
                TaskAssignment.stage_key == stage_key,
                TaskAssignment.assignee_id == assignee_id,
                TaskAssignment.action.is_(None),
            )
        )

    async def count_open_by_assignee(self) -> Sequence[tuple[uuid.UUID, int]]:
        """Each assignee's current workload: open (un-actioned) assignment
        rows whose stage is still the task's active stage, on a task that
        hasn't finished - the Tasks dashboard's "by assignee" widget (design
        doc §6), no new table needed."""
        result = await self.session.execute(
            select(TaskAssignment.assignee_id, func.count(TaskAssignment.id))
            .join(Task, Task.id == TaskAssignment.task_id)
            .where(
                TaskAssignment.action.is_(None),
                TaskAssignment.stage_key == Task.current_stage_key,
                Task.status.in_(["ongoing", "overdue", "on_hold", "returned"]),
            )
            .group_by(TaskAssignment.assignee_id)
        )
        return result.all()


class TaskTransitionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, transition: TaskTransition) -> TaskTransition:
        self.session.add(transition)
        await self.session.flush()
        return transition

    async def list_for_task(self, task_id: uuid.UUID) -> Sequence[TaskTransition]:
        result = await self.session.scalars(
            select(TaskTransition)
            .where(TaskTransition.task_id == task_id)
            .order_by(TaskTransition.created_at)
        )
        return result.all()


class TaskEvidenceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, evidence: TaskEvidence) -> TaskEvidence:
        self.session.add(evidence)
        await self.session.flush()
        return evidence

    async def get_by_id(self, pk: uuid.UUID) -> TaskEvidence | None:
        return await self.session.get(TaskEvidence, pk)

    async def list_for_task(self, task_id: uuid.UUID) -> Sequence[TaskEvidence]:
        result = await self.session.scalars(
            select(TaskEvidence).where(TaskEvidence.task_id == task_id).order_by(TaskEvidence.created_at)
        )
        return result.all()


class TemplateAccessGrantRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, grant: TemplateAccessGrant) -> TemplateAccessGrant:
        self.session.add(grant)
        await self.session.flush()
        return grant

    async def get_active(self, template_id: str, user_id: uuid.UUID) -> TemplateAccessGrant | None:
        return await self.session.scalar(
            select(TemplateAccessGrant).where(
                TemplateAccessGrant.template_id == template_id,
                TemplateAccessGrant.user_id == user_id,
                TemplateAccessGrant.revoked_at.is_(None),
            )
        )

    async def list_for_user(self, user_id: uuid.UUID) -> Sequence[TemplateAccessGrant]:
        result = await self.session.scalars(
            select(TemplateAccessGrant).where(
                TemplateAccessGrant.user_id == user_id, TemplateAccessGrant.revoked_at.is_(None)
            )
        )
        return result.all()

    async def list_for_template(self, template_id: str) -> Sequence[TemplateAccessGrant]:
        result = await self.session.scalars(
            select(TemplateAccessGrant)
            .where(TemplateAccessGrant.template_id == template_id, TemplateAccessGrant.revoked_at.is_(None))
            .order_by(TemplateAccessGrant.granted_at.desc())
        )
        return result.all()
