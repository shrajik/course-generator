"""Task Management System: the workflow state machine itself.

See docs/TASK_MANAGEMENT_DESIGN.md for the full design. The single
`apply_action()` method implements Accept/Return/Hold for EVERY stage - one
code path, not one per role, since the stage definition (from
`TaskType.stages_json`) already says who is allowed to act and what happens
next. Role checks (who MAY call these methods at all) are the API layer's
job via `require_roles(...)`, the same division of responsibility
`CourseService`/`TemplateService` already use - this service trusts its
caller's `actor_id`/`assignee_ids` and focuses on the state machine itself.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from app.core.errors import ConflictError, NotFoundError, ValidationFailedError
from app.core.logging import get_logger
from app.core.request_context import RequestContext
from app.db.models import Task, TaskAssignment, TaskEvidence, TaskTransition, TaskType
from app.db.repositories.tasks import (
    TaskAssignmentRepository,
    TaskEvidenceRepository,
    TaskRepository,
    TaskTransitionRepository,
    TaskTypeRepository,
)
from app.db.repositories.users import UserRepository
from app.db.session import get_session_factory
from app.schemas.task import (
    TaskActionRequest,
    TaskCreate,
    TaskDeliverToClientRequest,
    TaskSubmitRequest,
    TaskTypeCreate,
    TaskTypeStage,
    TaskUpdate,
)
from app.services.audit_log_service import record_audit_event
from app.services.notification_service import Mailer, Recipient, get_notification_service
from app.services.role_service import get_user_role_slugs

log = get_logger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _context_fields(context: RequestContext | None) -> dict:
    """The completion/action audit columns every `TaskTransition` gets -
    see app.core.request_context. All `None` (not an error) when `context`
    is absent, e.g. a test or a script calling this service directly with
    no HTTP request in scope."""
    if context is None:
        return {}
    return {
        "ip_address": context.ip_address,
        "user_agent": context.user_agent,
        "device_label": context.device_label,
        "geo_city": context.geo_city,
        "geo_country": context.geo_country,
    }


async def _mirror_transition_to_audit_log(session, transition: TaskTransition, *, actor_email: str | None) -> None:
    """Every `task_transitions` row ALSO becomes one `audit_logs` row
    (category='event') - no new instrumentation, just a second write
    alongside the existing one, so the "Event Audit Trail" is queryable
    from the same place as the Admin/Security categories, without
    duplicating the state machine itself."""
    await record_audit_event(
        category="event",
        action=f"task_{transition.action}",
        actor_id=transition.actor_id,
        actor_email=actor_email,
        target_type="task",
        target_id=str(transition.task_id),
        detail={
            "from_stage": transition.from_stage_key,
            "to_stage": transition.to_stage_key,
            "comment": transition.comment,
        },
        ip_address=transition.ip_address,
        user_agent=transition.user_agent,
        session=session,
    )


def _stage_list(task_type: TaskType) -> list[TaskTypeStage]:
    return [TaskTypeStage.model_validate(s) for s in task_type.stages_json]


def _stage_by_key(stages: list[TaskTypeStage], key: str) -> TaskTypeStage:
    for stage in stages:
        if stage.key == key:
            return stage
    raise ConflictError(f"Stage '{key}' is not part of this task's own task type")


def _next_stage(stages: list[TaskTypeStage], current_key: str) -> TaskTypeStage | None:
    keys = [s.key for s in stages]
    index = keys.index(current_key)
    return stages[index + 1] if index + 1 < len(stages) else None


class TaskService:
    async def create_task_type(
        self, request: TaskTypeCreate, *, created_by: uuid.UUID | None = None
    ) -> TaskType:
        """Create or version a Task Master Table row - the caller (the API
        layer) has already confirmed the actor is ADMIN or SUPER_ADMIN; this
        mirrors `TemplateService.create`/`.update`'s own "new version, flip
        is_current" discipline so an in-flight Task never sees its own
        TaskType's stage list change under it."""
        async with get_session_factory()() as session:
            async with session.begin():
                repo = TaskTypeRepository(session)
                current = await repo.get_current_for_slug(request.slug)
                now = _utc_now()
                version = (current.version + 1) if current else 1
                if current is not None:
                    await repo.clear_current(request.slug)
                row = TaskType(
                    slug=request.slug,
                    name=request.name,
                    description=request.description,
                    version=version,
                    is_current=True,
                    is_active=True,
                    stages_json=[s.model_dump(mode="json") for s in request.stages],
                    created_by=created_by,
                    created_at=now,
                    updated_at=now,
                )
                await repo.create(row)
        log.info("Created task_type %s v%s", request.slug, version)
        return row

    async def list_active_task_types(self) -> list[TaskType]:
        async with get_session_factory()() as session:
            repo = TaskTypeRepository(session)
            return list(await repo.list_active())

    async def create_task(
        self, request: TaskCreate, *, owner_id: uuid.UUID, context: RequestContext | None = None
    ) -> Task:
        async with get_session_factory()() as session:
            async with session.begin():
                type_repo = TaskTypeRepository(session)
                task_type = await type_repo.get_by_id(request.task_type_id)
                if task_type is None or not task_type.is_active:
                    raise NotFoundError("No active task type with that id")
                stages = _stage_list(task_type)
                first_stage = stages[0]
                now = _utc_now()
                due_at = now + timedelta(hours=first_stage.sla_hours) if first_stage.sla_hours else None
                task = Task(
                    task_type_id=task_type.id,
                    course_pk=request.course_pk,
                    title=request.title,
                    current_stage_key=first_stage.key,
                    status="ongoing",
                    owner_id=owner_id,
                    template_id=request.template_id,
                    due_at=due_at,
                    created_at=now,
                    updated_at=now,
                )
                task_repo = TaskRepository(session)
                await task_repo.create(task)
                transition_repo = TaskTransitionRepository(session)
                owner = await UserRepository(session).get_by_id(owner_id)
                transition = await transition_repo.create(
                    TaskTransition(
                        task_id=task.id,
                        from_stage_key=None,
                        to_stage_key=first_stage.key,
                        action="created",
                        actor_id=owner_id,
                        actor_email=owner.email if owner else None,
                        created_at=now,
                        **_context_fields(context),
                    )
                )
                await _mirror_transition_to_audit_log(
                    session, transition, actor_email=owner.email if owner else None
                )
        log.info("Created task %s (type=%s, owner=%s)", task.id, task_type.slug, owner_id)
        return task

    async def update_task(
        self, task_id: uuid.UUID, request: TaskUpdate, *, actor_id: uuid.UUID
    ) -> Task:
        async with get_session_factory()() as session:
            async with session.begin():
                task_repo = TaskRepository(session)
                task = await task_repo.get_by_id(task_id)
                if task is None:
                    raise NotFoundError(f"No task {task_id}")
                if task.owner_id != actor_id:
                    raise ConflictError("Only the task's own owner may update it")
                type_repo = TaskTypeRepository(session)
                task_type = await type_repo.get_by_id(task.task_type_id)
                first_stage = _stage_list(task_type)[0]
                if task.current_stage_key != first_stage.key:
                    raise ConflictError(
                        "A task can only be updated while it is still in its first "
                        "(content creation) stage"
                    )
                if request.title is not None:
                    task.title = request.title
                task.updated_at = _utc_now()
                await task_repo.update(task)
        return task

    async def submit_task(
        self,
        task_id: uuid.UUID,
        request: TaskSubmitRequest,
        *,
        actor_id: uuid.UUID,
        context: RequestContext | None = None,
    ) -> Task:
        """"Verify" - advance out of the first stage, selecting the next
        stage's assignee(s). One `TaskAssignment` row per selected assignee
        (see that model's own docstring on why - it is what makes
        "select multiple SME" work)."""
        async with get_session_factory()() as session:
            async with session.begin():
                task_repo = TaskRepository(session)
                task = await task_repo.get_by_id(task_id)
                if task is None:
                    raise NotFoundError(f"No task {task_id}")
                if task.owner_id != actor_id:
                    raise ConflictError("Only the task's own owner may submit it")
                type_repo = TaskTypeRepository(session)
                task_type = await type_repo.get_by_id(task.task_type_id)
                stages = _stage_list(task_type)
                first_stage = stages[0]
                if task.current_stage_key != first_stage.key:
                    raise ConflictError(f"Task is not in its first stage ('{first_stage.key}')")
                next_stage = _next_stage(stages, first_stage.key)
                if next_stage is None:
                    raise ConflictError("This task type has only one stage - nothing to submit to")
                if not next_stage.allow_multiple_assignees and len(request.assignee_ids) > 1:
                    raise ValidationFailedError(
                        f"Stage '{next_stage.key}' does not allow more than one assignee"
                    )
                now = _utc_now()
                task.current_stage_key = next_stage.key
                task.due_at = now + timedelta(hours=next_stage.sla_hours) if next_stage.sla_hours else None
                task.updated_at = now
                await task_repo.update(task)

                assignment_repo = TaskAssignmentRepository(session)
                for assignee_id in request.assignee_ids:
                    await assignment_repo.create(
                        TaskAssignment(
                            task_id=task.id,
                            stage_key=next_stage.key,
                            assignee_id=assignee_id,
                            assigned_by=actor_id,
                            assigned_at=now,
                        )
                    )

                user_repo = UserRepository(session)
                actor = await user_repo.get_by_id(actor_id)
                transition_repo = TaskTransitionRepository(session)
                transition = await transition_repo.create(
                    TaskTransition(
                        task_id=task.id,
                        from_stage_key=first_stage.key,
                        to_stage_key=next_stage.key,
                        action="submitted",
                        actor_id=actor_id,
                        actor_email=actor.email if actor else None,
                        comment=request.comment or None,
                        created_at=now,
                        **_context_fields(context),
                    )
                )
                await _mirror_transition_to_audit_log(
                    session, transition, actor_email=actor.email if actor else None
                )

                recipients = []
                for assignee_id in request.assignee_ids:
                    user = await user_repo.get_by_id(assignee_id)
                    if user is not None:
                        recipients.append(Recipient(str(user.id), user.email))

        await self._notify(
            recipients,
            "task_assigned",
            f'A task was assigned to you: "{task.title}"',
            request.comment or f"Stage: {next_stage.label}",
            link=f"/tasks/{task.id}",
        )
        return task

    async def apply_action(
        self,
        task_id: uuid.UUID,
        request: TaskActionRequest,
        *,
        actor_id: uuid.UUID,
        context: RequestContext | None = None,
    ) -> Task:
        """Accept / Return / Hold - the single endpoint for every stage.
        Return/Hold always bounce the task back to its own owner (the
        Content Creator), per the notes' own workflow; Accept auto-advances
        to the next stage once this stage's own accept policy
        (`require_all_assignees`) is satisfied, or completes the task if
        this was the last stage."""
        if request.action in ("return", "hold") and not request.comment.strip():
            raise ValidationFailedError("A reason/comment is required to return or hold a task")

        notify_recipients: list[Recipient] = []
        notify_kind = None
        notify_title = ""
        notify_message = ""
        result_task: Task

        async with get_session_factory()() as session:
            async with session.begin():
                task_repo = TaskRepository(session)
                task = await task_repo.get_by_id(task_id)
                if task is None:
                    raise NotFoundError(f"No task {task_id}")

                type_repo = TaskTypeRepository(session)
                task_type = await type_repo.get_by_id(task.task_type_id)
                stages = _stage_list(task_type)
                current_stage = _stage_by_key(stages, task.current_stage_key)
                user_repo = UserRepository(session)
                actor_user = await user_repo.get_by_id(actor_id)

                if request.action == "accept" and current_stage.acceptance_criteria:
                    acknowledged = set(request.acknowledged_criteria)
                    unacknowledged = [
                        item for item in current_stage.acceptance_criteria if item not in acknowledged
                    ]
                    if unacknowledged:
                        raise ValidationFailedError(
                            "Every acceptance criterion must be acknowledged before accepting: "
                            + "; ".join(unacknowledged)
                        )

                assignment_repo = TaskAssignmentRepository(session)
                assignment = await assignment_repo.get_pending_for_assignee(
                    task_id, task.current_stage_key, actor_id
                )
                if assignment is None:
                    # A stage this task's own `accept` just AUTO-advanced
                    # into (e.g. SME accept -> QA, per the notes' own "no
                    # manual hand-off step") has no assignee chosen for it
                    # yet - only `submit_task`'s own explicit selection
                    # creates assignment rows ahead of time. Anyone holding
                    # the stage's own responsible_role may pick it up, same
                    # reasoning a shared review QUEUE works in practice; the
                    # row is still created here (not skipped), so this
                    # claim shows up in the audit trail exactly like an
                    # explicitly-assigned one would.
                    existing_for_stage = await assignment_repo.list_for_stage(
                        task_id, task.current_stage_key
                    )
                    actor_role_slugs = (
                        await get_user_role_slugs(session, actor_user) if actor_user is not None else set()
                    )
                    role_matches = current_stage.responsible_role in actor_role_slugs
                    if existing_for_stage or not role_matches:
                        raise ConflictError(
                            "You are not a pending assignee for this task's current stage"
                        )
                    assignment = await assignment_repo.create(
                        TaskAssignment(
                            task_id=task_id,
                            stage_key=task.current_stage_key,
                            assignee_id=actor_id,
                            assigned_by=None,
                            assigned_at=_utc_now(),
                        )
                    )

                now = _utc_now()
                assignment.action = request.action
                assignment.actioned_at = now
                assignment.comment = request.comment or None

                first_stage = stages[0]

                transition_repo = TaskTransitionRepository(session)
                owner = await user_repo.get_by_id(task.owner_id) if task.owner_id else None

                if request.action in ("return", "hold"):
                    task.status = "returned" if request.action == "return" else "on_hold"
                    from_stage = task.current_stage_key
                    task.current_stage_key = first_stage.key
                    task.due_at = (
                        now + timedelta(hours=first_stage.sla_hours) if first_stage.sla_hours else None
                    )
                    task.updated_at = now
                    await task_repo.update(task)
                    transition = await transition_repo.create(
                        TaskTransition(
                            task_id=task.id,
                            from_stage_key=from_stage,
                            to_stage_key=first_stage.key,
                            action=request.action,
                            actor_id=actor_id,
                            actor_email=actor_user.email if actor_user else None,
                            comment=request.comment,
                            created_at=now,
                            **_context_fields(context),
                        )
                    )
                    await _mirror_transition_to_audit_log(
                        session, transition, actor_email=actor_user.email if actor_user else None
                    )
                    if owner is not None:
                        notify_recipients = [Recipient(str(owner.id), owner.email)]
                    notify_kind = "task_returned" if request.action == "return" else "task_held"
                    notify_title = f'Task {request.action}ed: "{task.title}"'
                    notify_message = request.comment
                else:
                    pending = await assignment_repo.list_for_stage(task_id, task.current_stage_key)
                    # `assignment` itself was already updated above (still in
                    # the same in-memory set `pending` was just queried from,
                    # since nothing has been flushed as "accepted" elsewhere
                    # yet) - require_all_assignees is satisfied once every
                    # row in this stage has action == 'accept'.
                    all_accepted = all(p.action == "accept" for p in pending)
                    if current_stage.require_all_assignees and not all_accepted:
                        task.updated_at = now
                        await task_repo.update(task)
                    else:
                        next_stage = _next_stage(stages, task.current_stage_key)
                        from_stage = task.current_stage_key
                        if next_stage is None:
                            task.status = "completed"
                            task.completed_at = now
                            task.current_stage_key = from_stage
                            task.due_at = None
                            notify_kind = "task_completed"
                            notify_title = f'Task completed: "{task.title}"'
                        else:
                            task.current_stage_key = next_stage.key
                            task.due_at = (
                                now + timedelta(hours=next_stage.sla_hours)
                                if next_stage.sla_hours
                                else None
                            )
                            notify_kind = "task_accepted"
                            notify_title = f'Stage accepted: "{task.title}"'
                        task.updated_at = now
                        await task_repo.update(task)
                        transition = await transition_repo.create(
                            TaskTransition(
                                task_id=task.id,
                                from_stage_key=from_stage,
                                to_stage_key=task.current_stage_key,
                                action="accepted",
                                actor_id=actor_id,
                                actor_email=actor_user.email if actor_user else None,
                                comment=request.comment or None,
                                created_at=now,
                                **_context_fields(context),
                            )
                        )
                        await _mirror_transition_to_audit_log(
                            session, transition, actor_email=actor_user.email if actor_user else None
                        )
                        if owner is not None:
                            notify_recipients = [Recipient(str(owner.id), owner.email)]
                        notify_message = request.comment or current_stage.label

                result_task = task

        if notify_kind is not None and notify_recipients:
            await self._notify(notify_recipients, notify_kind, notify_title, notify_message, link=f"/tasks/{result_task.id}")
        return result_task

    async def add_evidence(
        self,
        task_id: uuid.UUID,
        *,
        uploaded_by: uuid.UUID,
        file_path: str,
        original_filename: str,
        mime_type: str,
        size_bytes: int,
        transition_id: uuid.UUID | None = None,
    ) -> TaskEvidence:
        async with get_session_factory()() as session:
            async with session.begin():
                task_repo = TaskRepository(session)
                if await task_repo.get_by_id(task_id) is None:
                    raise NotFoundError(f"No task {task_id}")
                evidence_repo = TaskEvidenceRepository(session)
                evidence = await evidence_repo.create(
                    TaskEvidence(
                        task_id=task_id,
                        transition_id=transition_id,
                        uploaded_by=uploaded_by,
                        file_path=file_path,
                        original_filename=original_filename,
                        mime_type=mime_type,
                        size_bytes=size_bytes,
                        created_at=_utc_now(),
                    )
                )
        return evidence

    async def deliver_to_client(
        self,
        task_id: uuid.UUID,
        request: TaskDeliverToClientRequest,
        *,
        actor_id: uuid.UUID,
        deliverable_path: str | None = None,
        context: RequestContext | None = None,
    ) -> Task:
        """Final stage close-out. No client login (confirmed - see design
        doc §7 Q3): this is just a terminal status plus a plain email via
        the existing `Mailer`, reusing whatever deliverable the caller
        already exported (PDF/PPTX - the existing export pipeline) rather
        than this service generating one itself."""
        async with get_session_factory()() as session:
            async with session.begin():
                task_repo = TaskRepository(session)
                task = await task_repo.get_by_id(task_id)
                if task is None:
                    raise NotFoundError(f"No task {task_id}")
                if task.owner_id != actor_id:
                    raise ConflictError("Only the task's own owner may deliver it to the client")
                now = _utc_now()
                task.status = "completed"
                task.completed_at = task.completed_at or now
                task.updated_at = now
                await task_repo.update(task)
                actor_user = await UserRepository(session).get_by_id(actor_id)
                transition_repo = TaskTransitionRepository(session)
                transition = await transition_repo.create(
                    TaskTransition(
                        task_id=task.id,
                        from_stage_key=task.current_stage_key,
                        to_stage_key=task.current_stage_key,
                        action="completed",
                        actor_id=actor_id,
                        actor_email=actor_user.email if actor_user else None,
                        comment=request.note or None,
                        created_at=now,
                        **_context_fields(context),
                    )
                )
                await _mirror_transition_to_audit_log(
                    session, transition, actor_email=actor_user.email if actor_user else None
                )
                result_task = task

        mailer = Mailer(get_notification_service().settings)
        note = f"\n\n{request.note}" if request.note else ""
        deliverable_note = (
            f"\n\nDeliverable: {deliverable_path}" if deliverable_path else ""
        )
        await mailer.send(
            request.client_email,
            f'Deliverable ready: "{result_task.title}"',
            f"Your deliverable is ready.{note}{deliverable_note}",
        )
        return result_task

    async def _notify(
        self,
        recipients: list[Recipient],
        kind,
        title: str,
        message: str,
        *,
        link: str = "",
    ) -> None:
        """Never blocks the workflow it's reporting on - same reasoning
        every other call site in this codebase already follows (see
        `CourseService.submit_for_review`'s identical try/except)."""
        if not recipients:
            return
        try:
            await get_notification_service().notify(recipients, kind, title, message, link=link)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not send task notification (%s): %s", kind, exc)


_service: TaskService | None = None


def get_task_service() -> TaskService:
    global _service
    if _service is None:
        _service = TaskService()
    return _service


def reset_task_service() -> None:
    global _service
    _service = None
