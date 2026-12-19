"""Task Management System schemas.

See docs/TASK_MANAGEMENT_DESIGN.md for the full design. `TaskType.stages_json`
is validated through `TaskTypeStage` here - never raw-dict access, the same
discipline `Template.template_json` already follows.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ActionKind = Literal["accept", "return", "hold"]
TaskStatus = Literal["ongoing", "overdue", "on_hold", "returned", "completed", "cancelled"]


class TaskTypeStage(BaseModel):
    """One stage of a workflow template - see `TaskType.stages_json`."""

    model_config = ConfigDict(extra="forbid")

    key: str
    label: str
    responsible_role: str
    sla_hours: int | None = None
    # "Can select multiple SME" (the notes' own phrase) - allow_multiple_
    # assignees gates whether more than one assignee may be selected for
    # this stage at all; require_all_assignees then decides whether EVERY
    # one of them must `accept` before the stage advances, or just the
    # first (confirmed default: first accept closes the stage).
    allow_multiple_assignees: bool = False
    require_all_assignees: bool = False
    # A plain checklist of what must be true before this stage's work can
    # genuinely be accepted - e.g. ["All facts cited", "No placeholder
    # images remain"]. Enforced (not just displayed) in
    # `TaskService.apply_action`: an `accept` must acknowledge every item
    # here via `TaskActionRequest.acknowledged_criteria` before it is
    # allowed. Purely additive (a JSONB key inside `stages_json`, not a
    # migration) - an empty list (the default, and every stage created
    # before this field existed) means "no extra criteria," never blocks.
    acceptance_criteria: list[str] = Field(default_factory=list)


class TaskTypeCreate(BaseModel):
    """Body for `POST /task-types` - SUPER_ADMIN only."""

    model_config = ConfigDict(extra="forbid")

    slug: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    stages: list[TaskTypeStage] = Field(min_length=1)


class TaskType(BaseModel):
    """`GET /task-types` response shape."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    slug: str
    name: str
    description: str
    version: int
    is_current: bool
    is_active: bool
    stages: list[TaskTypeStage]
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class TemplateAccessGrantCreate(BaseModel):
    """Body for `POST /templates/{template_id}/grants`."""

    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID


class TemplateAccessGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    template_id: str
    user_id: uuid.UUID
    user_email: str | None = None
    granted_by: uuid.UUID | None
    granted_at: datetime
    revoked_at: datetime | None


class TaskCreate(BaseModel):
    """Body for `POST /tasks`."""

    model_config = ConfigDict(extra="forbid")

    task_type_id: uuid.UUID
    title: str = Field(min_length=1, max_length=300)
    # Both optional and independent (confirmed: a task need not be course-
    # bound - see design doc §7 Q2).
    course_pk: uuid.UUID | None = None
    # The public course slug (e.g. "doc_abc123"), as the frontend's course
    # picker knows it - resolved to `course_pk` by the router, since callers
    # outside this service never see the internal `courses.id` UUID.
    course_id: str | None = None
    template_id: str | None = None


class TaskUpdate(BaseModel):
    """Body for `PATCH /tasks/{task_id}` - owner-only, `content_creation`
    stage. Deliberately small: the real content lives on the Course/
    Template this task tracks, not on the Task row itself."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=300)


class TaskSubmitRequest(BaseModel):
    """Body for `POST /tasks/{task_id}/submit` - "verify" and advance out of
    `content_creation`, selecting the next stage's assignee(s)."""

    model_config = ConfigDict(extra="forbid")

    assignee_ids: list[uuid.UUID] = Field(min_length=1)
    comment: str = ""


class TaskActionRequest(BaseModel):
    """Body for `POST /tasks/{task_id}/action` - the single endpoint that
    implements Accept/Return/Hold for every stage."""

    model_config = ConfigDict(extra="forbid")

    action: ActionKind
    comment: str = ""
    # For `action="accept"` on a stage whose `TaskTypeStage.acceptance_
    # criteria` is non-empty: every one of those items must appear here
    # (exact string match) or the accept is rejected - see
    # `TaskService.apply_action`. Ignored for return/hold and for a stage
    # with no criteria defined.
    acknowledged_criteria: list[str] = Field(default_factory=list)


class TaskAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    task_id: uuid.UUID
    stage_key: str
    assignee_id: uuid.UUID
    assigned_by: uuid.UUID | None
    assigned_at: datetime
    action: ActionKind | None
    actioned_at: datetime | None
    comment: str | None


class TaskTransition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    task_id: uuid.UUID
    from_stage_key: str | None
    to_stage_key: str | None
    action: str
    actor_id: uuid.UUID | None
    actor_email: str | None
    comment: str | None
    # Completion/action audit metadata - see app.core.request_context.
    # geo_city/geo_country are an IP-based GUESS: render them as
    # "(approximate)", never as a precise or legal location record.
    ip_address: str | None = None
    user_agent: str | None = None
    device_label: str | None = None
    geo_city: str | None = None
    geo_country: str | None = None
    created_at: datetime


class TaskEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    task_id: uuid.UUID
    transition_id: uuid.UUID | None
    uploaded_by: uuid.UUID | None
    file_path: str
    original_filename: str
    mime_type: str
    size_bytes: int
    created_at: datetime


class Task(BaseModel):
    """`GET /tasks` list-item / base shape."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    task_type_id: uuid.UUID
    task_type_name: str
    course_pk: uuid.UUID | None
    title: str
    current_stage_key: str
    # Resolved from the task's own `task_type.stages_json` - lets the UI
    # show a label/responsible_role/SLA without re-deriving stage lists
    # itself, and without the version-mismatch trap of looking the task's
    # `task_type_id` up in a "current versions only" list (`list_active`)
    # after a newer version has since been published under the same slug.
    current_stage: TaskTypeStage
    stages: list[TaskTypeStage]
    status: TaskStatus
    owner_id: uuid.UUID | None
    template_id: str | None
    due_at: datetime | None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None


class TaskDetail(Task):
    """`GET /tasks/{task_id}` - full detail including history."""

    model_config = ConfigDict(extra="forbid")

    assignments: list[TaskAssignment] = Field(default_factory=list)
    transitions: list[TaskTransition] = Field(default_factory=list)
    evidence: list[TaskEvidence] = Field(default_factory=list)


class TaskDeliverToClientRequest(BaseModel):
    """Body for `POST /tasks/{task_id}/deliver-to-client`. No client login
    (confirmed - see design doc §7 Q3): this just triggers the existing
    export pipeline and emails the deliverable via the existing Mailer."""

    model_config = ConfigDict(extra="forbid")

    client_email: str
    note: str = ""


class TaskStageCount(BaseModel):
    """One row of the Tasks dashboard's "by stage" widget."""

    model_config = ConfigDict(extra="forbid")

    task_type_name: str
    stage_key: str
    stage_label: str
    count: int


class TaskAssigneeWorkload(BaseModel):
    """One row of the Tasks dashboard's "by assignee" widget: how many
    tasks are currently waiting on this person's action."""

    model_config = ConfigDict(extra="forbid")

    assignee_id: uuid.UUID
    assignee_email: str | None
    count: int


class TaskStats(BaseModel):
    """`GET /tasks/stats` - aggregate counts for the Tasks dashboard (design
    doc §6). Every number here is derived from the existing `tasks`/
    `task_assignments` tables - no new concept, just a query."""

    model_config = ConfigDict(extra="forbid")

    by_stage: list[TaskStageCount]
    by_assignee: list[TaskAssigneeWorkload]
    overdue_count: int
    total_open: int
