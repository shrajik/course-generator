"""Minimum relational models for the hybrid migration."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.roles import DEFAULT_ROLE
from app.db.base import Base

# Must match `Settings.embedding_dimensions` (default: text-embedding-3-small's
# 1536) AND the Vector(...) width the migration creates the column with.
# Changing the embedding model to one with a different width needs a new
# migration (ALTER COLUMN ... TYPE vector(N)) alongside this constant.
EMBEDDING_DIMENSIONS = 1536


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    # A denormalized "primary role" cache, kept only for cheap display and
    # any code not yet migrated to the real source of truth. Once a role
    # exists, THIS column is no longer where authorization reads from -
    # `user_roles` (many-to-many, see app/db/models.py further down) is.
    # Kept wide (no DB check constraint, widened in the migration that added
    # `user_roles`) because a custom role an admin creates from the frontend
    # has no fixed enum member to validate against.
    role: Mapped[str] = mapped_column(String(80), nullable=False, default=DEFAULT_ROLE.value)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    auth_sessions: Mapped[list["AuthSession"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )


class AuthSession(Base):
    __tablename__ = "auth_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    refresh_token_hash: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship(back_populates="auth_sessions")


class PasswordResetToken(Base):
    __tablename__ = "password_reset_tokens"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # SHA-256 of the raw token, NOT `hash_password` - see
    # `app.core.security.hash_reset_token`'s own docstring for why this is
    # deliberately a different, faster hash than `AuthSession.refresh_
    # token_hash` uses: this token carries no embedded user id, so its
    # owner is found by looking the hash up directly (a single indexed
    # query), which a per-call-salted hash like argon2 cannot support.
    token_hash: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Course(Base):
    __tablename__ = "courses"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    course_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    document_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="created")
    # Mirrors CourseRecord.run.state (queued/running/done/failed/cancelled/
    # interrupted) in its own indexed column so a crash-recovery startup scan
    # can find every in-flight run with one query instead of deserializing
    # every course's metadata_json. Nullable: a course that has never been
    # generated (or one saved before this column existed) has no run yet.
    run_state: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    template_id: Mapped[str] = mapped_column(String(100), nullable=False)
    # Nullable: courses created before ownership existed have no owner, and a
    # deleted user's courses fall back to ownerless (admin-only) rather than
    # disappearing - see ON DELETE SET NULL in the migration.
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Human review workflow (separate from `status`, which tracks the AI
    # generation pipeline - "draft" until the author submits it).
    review_status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft", index=True)
    review_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewer_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    input_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    # `passive_deletes=True` on all four: each child's FK already has
    # `ondelete="CASCADE"` at the DB level (see the migrations), and every one
    # of those FK columns is NOT NULL. Without `passive_deletes`, the ORM's
    # default behaviour on `session.delete(course)` is to try to null out
    # each child's FK itself before deleting the parent - which is not
    # cascade-delete, and which fails outright against a NOT NULL column
    # (`IntegrityError: null value in column "course_pk"`). `passive_deletes`
    # tells the ORM to leave deletion of these children to the database's own
    # ON DELETE CASCADE instead.
    document: Mapped["Document | None"] = relationship(
        back_populates="course", uselist=False, passive_deletes=True
    )
    blueprints: Mapped[list["Blueprint"]] = relationship(
        back_populates="course", passive_deletes=True
    )
    generation_runs: Mapped[list["GenerationRun"]] = relationship(
        back_populates="course", passive_deletes=True
    )
    activities: Mapped[list["CourseActivity"]] = relationship(
        back_populates="course", passive_deletes=True
    )


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    course_pk: Mapped[uuid.UUID] = mapped_column(ForeignKey("courses.id", ondelete="CASCADE"), unique=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    document_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    course: Mapped[Course] = relationship(back_populates="document")


class Blueprint(Base):
    __tablename__ = "blueprints"
    __table_args__ = (UniqueConstraint("course_pk", name="uq_blueprints_course_pk"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    course_pk: Mapped[uuid.UUID] = mapped_column(ForeignKey("courses.id", ondelete="CASCADE"), nullable=False)
    blueprint_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    course: Mapped[Course] = relationship(back_populates="blueprints")


class GenerationRun(Base):
    __tablename__ = "generation_runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    course_pk: Mapped[uuid.UUID] = mapped_column(ForeignKey("courses.id", ondelete="CASCADE"), nullable=False, index=True)
    job_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    course: Mapped[Course] = relationship(back_populates="generation_runs")


class Template(Base):
    """A course template. Rows are immutable once created - "editing" a
    template inserts a new row with `version + 1` and flips `is_current` so
    courses that already point at an older `template_id` (`{slug}_v{n}`,
    stored on `Course.template_id`) never see content change under them. See
    app/services/template_service.py.
    """

    __tablename__ = "templates"
    __table_args__ = (UniqueConstraint("slug", "version", name="uq_templates_slug_version"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # The versioned id every course actually stores, e.g. "my_template_v3".
    template_id: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Full CourseTemplate payload (schemas/template.py) - reuses that schema
    # rather than reinventing columns for sections/theme/block_styles/etc.
    template_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    # The version a course picker / `load_template(slug)` resolves to. Only
    # one row per slug may be current at a time (enforced in the service).
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    # Archiving hides a template family from new-course pickers without
    # touching any row a course already references.
    is_archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CourseActivity(Base):
    """Append-only audit log: one row per notable action on a course."""

    __tablename__ = "course_activities"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    course_pk: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("courses.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Nullable + a denormalised email snapshot: the log should still read
    # sensibly ("jane@x.com approved this") even after the user is deleted.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    user_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)

    course: Mapped[Course] = relationship(back_populates="activities")


class CourseTemplateDocument(Base):
    """A user-uploaded course template (DOCX or Markdown).

    At upload the file is processed once (app.course.templates.blueprint)
    into `template_json`: a normalized CourseTemplate with its sections and a
    blueprint of writing rules, visual rules, worked examples and reusable
    pictures. That is what generation and rendering consume, addressed as
    `uploaded:{id}` through the template registry. An upload that cannot be
    processed is rejected, so new rows always have a `template_json`; rows
    from before blueprints may not, and cannot start new courses.

    `markdown_content` is a human-readable rendering of the file, kept for
    preview only. `visibility` is "private" (uploader and admins) or
    "shared" (everyone). Deleting sets `is_active` false and keeps the row,
    because courses already made from it still resolve their template.
    """

    __tablename__ = "course_template_documents"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    template_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    source_format: Mapped[str] = mapped_column(String(16), nullable=False)
    # Constant for now ("markdown") - a distinct column (rather than assuming)
    # so a future non-Markdown normalization target doesn't need a migration.
    content_format: Mapped[str] = mapped_column(String(16), nullable=False, default="markdown")
    markdown_content: Mapped[str] = mapped_column(Text, nullable=False)
    # Course-relative-style path under data/templates/{id}/... - optional,
    # retained only for reference/re-download, never read by the pipeline.
    source_path: Mapped[str | None] = mapped_column(String(400), nullable=True)
    # The normalized CourseTemplate (app.schemas.template.CourseTemplate),
    # blueprint included. Nullable only for rows uploaded before uploads were
    # processed into blueprints.
    template_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # Parse report: what was detected, what could not be reproduced, which
    # placeholders are unsupported. Surfaced by the upload API.
    parse_report_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # docx_parser.PARSER_VERSION at parse time, so a stored parse can be
    # identified as stale and re-run against the retained DOCX.
    parser_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    visibility: Mapped[str] = mapped_column(String(16), nullable=False, default="private", index=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_by_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemoryEmbedding(Base):
    """One embedding vector for one memory source row - a Template or a
    GenerationRun, identified by `(source_type, source_id)`. A dedicated
    table rather than a column on each source table: one repository/service
    instead of duplicated embedding storage and invalidation, and a hybrid
    query can search across types (or just one). `source_id` is a plain UUID
    with no FK constraint - it can point at either table, and a formal
    multi-table FK isn't expressible in SQL.

    No row here does NOT mean "broken" - it just means "not embedded yet"
    (a record created before this feature, or created while embeddings were
    disabled/failing). Retrieval always falls back to keyword search for
    such rows; app/scripts/backfill_embeddings.py fills them in.
    """

    __tablename__ = "memory_embeddings"
    __table_args__ = (UniqueConstraint("source_type", "source_id", name="uq_memory_embeddings_source"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    # sha256 hex of the exact text that was embedded - lets the caller detect
    # "source content changed since this embedding was made" without ever
    # comparing floating-point vectors.
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # The text actually embedded, capped by the caller - useful for the admin
    # "embedding status" view and for debugging retrieval quality.
    embedded_text: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_DIMENSIONS), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


# ---------------------------------------------------------------------------
# Task Management System - see docs/TASK_MANAGEMENT_DESIGN.md for the full
# design (roles, workflow, open questions and their confirmed answers).
# ---------------------------------------------------------------------------


class TaskType(Base):
    """The "Task Master Table": a named, versioned workflow definition - an
    ordered list of stages, each naming the platform `Role` responsible for
    it and an optional SLA. Same create-a-new-version-rather-than-mutate
    discipline as `Template` above (`is_current` flips to the newest row for
    a `slug`); only SUPER_ADMIN may create one (enforced in the service, the
    same way `Template` creation already restricts who may publish a new
    version - see app/services/template_service.py)."""

    __tablename__ = "task_types"
    __table_args__ = (UniqueConstraint("slug", "version", name="uq_task_types_slug_version"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Ordered list of {key, label, responsible_role, sla_hours,
    # allow_multiple_assignees, require_all_assignees} - validated by a
    # Pydantic schema (app/schemas/task.py), never raw-dict access, the same
    # discipline Template.template_json already follows.
    stages_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Task(Base):
    """One running instance of a `TaskType` - the "Task Tracker" row a
    reader actually looks at. `course_pk` is nullable: most tasks will
    review a course, but a task need not be course-bound (confirmed - see
    design doc §7 Q2)."""

    __tablename__ = "tasks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_type_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("task_types.id", ondelete="RESTRICT"), nullable=False
    )
    course_pk: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("courses.id", ondelete="CASCADE"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    # Indexes into task_type.stages_json[].key - which stage this task is
    # currently sitting in.
    current_stage_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # 'ongoing' | 'overdue' | 'on_hold' | 'returned' | 'completed' | 'cancelled'
    # - a small closed state machine kept in its own column (same pattern as
    # Course.review_status), not derived only from due_at, since on_hold/
    # returned/cancelled are not time-based.
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ongoing", index=True)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Which Template this task is producing content for - a soft reference
    # (Template.template_id, the versioned slug), never a hard FK: a task
    # must still read sensibly after that template version is superseded or
    # archived, the same reasoning Course.template_id already follows.
    template_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Computed from the current stage's own sla_hours the moment that stage
    # became current; NULL = that stage has no deadline.
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    assignments: Mapped[list["TaskAssignment"]] = relationship(
        back_populates="task", passive_deletes=True
    )
    transitions: Mapped[list["TaskTransition"]] = relationship(
        back_populates="task", passive_deletes=True
    )
    evidence: Mapped[list["TaskEvidence"]] = relationship(
        back_populates="task", passive_deletes=True
    )


class TaskAssignment(Base):
    """Who is responsible for ONE stage of ONE task, right now - one row per
    (task, stage, assignee). This is what makes "select multiple SME" work:
    a stage with 3 SMEs selected gets 3 rows, each tracked independently;
    `TaskType.stages_json[].require_all_assignees` decides whether the stage
    advances on the first `accept` or needs every row to have one (default
    confirmed: first accept closes the stage - see design doc §7 Q1)."""

    __tablename__ = "task_assignments"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    stage_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    assignee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    assigned_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # 'accept' | 'return' | 'hold', NULL = still pending.
    action: Mapped[str | None] = mapped_column(String(16), nullable=True)
    actioned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)

    task: Mapped[Task] = relationship(back_populates="assignments")


class TaskTransition(Base):
    """Append-only audit trail - the "Task Tracker" in the literal sense,
    same philosophy as CourseActivity (denormalised actor email so the log
    still reads correctly after a user is deleted)."""

    __tablename__ = "task_transitions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    from_stage_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    to_stage_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 'created'|'submitted'|'accepted'|'returned'|'held'|'completed'|'cancelled'
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    actor_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Completion/action audit metadata - who did this, from where, on what
    # device. All nullable and best-effort (see app.core.request_context):
    # a transition created without an HTTP request in scope (a test, a
    # background worker) simply leaves these null, never an error.
    # geo_city/geo_country are an IP-based GUESS, not a precise or legal
    # location record - every surface that renders them must say so.
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, nullable=True)
    device_label: Mapped[str | None] = mapped_column(String(100), nullable=True)
    geo_city: Mapped[str | None] = mapped_column(String(100), nullable=True)
    geo_country: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)

    task: Mapped[Task] = relationship(back_populates="transitions")


class TaskEvidence(Base):
    """"Evidences for SME" - a file an assignee attaches to support one of
    their own actions on a task, stored under data/task_evidence/<task_id>/,
    the same data/ directory convention UploadFile handling already uses
    elsewhere (see app/api/course_templates.py)."""

    __tablename__ = "task_evidence"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    transition_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("task_transitions.id", ondelete="SET NULL"), nullable=True
    )
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    file_path: Mapped[str] = mapped_column(String(500), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    task: Mapped[Task] = relationship(back_populates="evidence")


class TemplateAccessGrant(Base):
    """"Admin ... give access to a particular content creator" - which
    AUTHOR users may create a Task against a given Template. A partial
    unique index (`WHERE revoked_at IS NULL`) rather than a plain unique
    constraint: the same (template, user) pair may legitimately be granted,
    revoked, and re-granted later, and each of those is its own row for the
    audit trail - only ever one ACTIVE grant per pair at a time."""

    __tablename__ = "template_access_grants"
    __table_args__ = (
        Index(
            "uq_template_access_grants_active",
            "template_id",
            "user_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Template.template_id (the versioned slug) - a soft reference, same
    # reasoning as Task.template_id above.
    template_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    granted_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ---------------------------------------------------------------------------
# Dynamic roles/permissions + a unified audit-trail system - see
# docs/TASK_MANAGEMENT_DESIGN.md's follow-up: `app/core/roles.py`'s `Role`/
# `Permission` enums and `ROLE_PERMISSIONS` dict used to be the ONLY source
# of truth for who can do what, and `User.role` was a single string - adding
# a role, changing what a role can do, or giving one person more than one
# role all required a backend code change and redeploy. These tables make
# roles/permissions DATA an admin edits from the frontend instead: `roles`/
# `permissions`/`role_permissions` are seeded (in the migration that adds
# them) from today's enums so behaviour is unchanged on day one, and
# `user_roles` replaces `User.role` as the actual source of truth for
# authorization (`User.role` itself is kept, but only as a denormalized
# "primary role" - see that column's own docstring).
# ---------------------------------------------------------------------------


class RoleDefinition(Base):
    """A platform role - `app/core/roles.py`'s `Role` enum used to be the
    only place these existed. `is_system=True` marks the 7 roles that
    existed before this table did (author/editor_reviewer/manager/admin/
    super_admin/sme/qa) - undeletable (so nothing already relying on that
    exact slug can silently lose it), but their permission set is fully
    editable like any other role, same as a brand new custom role an admin
    creates from the frontend."""

    __tablename__ = "roles"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(80), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_system: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PermissionDefinition(Base):
    """A fixed, code-aware capability - `app/core/roles.py`'s `Permission`
    enum, mirrored here so an admin building a role picks FROM this catalog
    rather than inventing a permission string with no route behind it. This
    table's rows never change without a code change (a permission only
    means something because some route checks for it); `roles`/
    `role_permissions`/`user_roles` are what became admin-editable."""

    __tablename__ = "permissions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(80), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")


class RolePermission(Base):
    """Many-to-many: which permissions a role grants - admin-editable from
    the new `/admin/roles` page, replacing the old hard-coded
    `ROLE_PERMISSIONS` dict as the live source of truth."""

    __tablename__ = "role_permissions"
    __table_args__ = (UniqueConstraint("role_id", "permission_id", name="uq_role_permissions_pair"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    role_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("roles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    permission_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("permissions.id", ondelete="CASCADE"), nullable=False, index=True
    )


class UserRole(Base):
    """Many-to-many: which roles a user holds - the new source of truth for
    authorization, replacing `User.role` (one person, many roles - a real
    client requirement this table exists for). `assigned_by` is the
    "updated by" a role change is tracked with - who most recently changed
    THIS particular (user, role) row; the full history of every change
    (not just the latest) lives in `audit_logs` (category='admin',
    action='roles_changed')."""

    __tablename__ = "user_roles"
    __table_args__ = (UniqueConstraint("user_id", "role_id", name="uq_user_roles_pair"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("roles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    assigned_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AuditLogEntry(Base):
    """One row of the unified audit-trail system - "Admin audit trail",
    "Event audit trail" and "Access management (security) audit trail" (the
    three categories asked for, out of the ~10 a general audit-trail
    reference lists, that are directly applicable to this system) all live
    here under `category`, so the `/admin/audit` page can filter one table
    instead of reading three. Append-only, same posture as `CourseActivity`/
    `task_transitions` - no row here is ever edited or deleted by normal
    application code.

    `target_type`/`target_id` is a soft, polymorphic reference (no FK - the
    same pattern `MemoryEmbedding.source_type`/`source_id` already uses),
    since one log spans many unrelated target kinds (a user, a task, a
    task_type, a template...). `detail` carries whatever structured,
    category-specific payload the call site has (e.g. `{"old_roles": [...],
    "new_roles": [...]}` for a role change) - never free prose alone."""

    __tablename__ = "audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # 'admin' | 'event' | 'security'
    category: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    actor_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    target_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    target_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
