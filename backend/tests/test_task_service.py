"""Task Management System state machine: every stage transition, both
multi-assignee accept policies, and overdue flagging - against a real
PostgreSQL, the same TEST_DATABASE_URL-gated pattern test_artifact_memory.py
already uses. See docs/TASK_MANAGEMENT_DESIGN.md for the full design.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.core.config import get_settings, reset_settings_cache
from app.core.errors import ConflictError, ValidationFailedError
from app.core.request_context import RequestContext
from app.db.session import get_session_factory
from app.schemas.task import (
    TaskActionRequest,
    TaskCreate,
    TaskDeliverToClientRequest,
    TaskSubmitRequest,
    TaskTypeCreate,
    TaskTypeStage,
)
from app.services.notification_service import Mailer, reset_notification_service
from app.services.task_overdue_worker import TaskOverdueWorker
from app.services.task_service import TaskService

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


def _three_stage_type(
    *, require_all: bool = False, allow_multiple: bool = True, sla_hours: int | None = 24
) -> TaskTypeCreate:
    return TaskTypeCreate(
        slug=f"pipeline-{uuid.uuid4().hex[:8]}",
        name="Course Review Pipeline",
        stages=[
            TaskTypeStage(key="content_creation", label="Create", responsible_role="author", sla_hours=48),
            TaskTypeStage(
                key="sme_review", label="SME review", responsible_role="sme",
                sla_hours=sla_hours, allow_multiple_assignees=allow_multiple,
                require_all_assignees=require_all,
            ),
            TaskTypeStage(key="qa_review", label="QA validation", responsible_role="qa", sla_hours=24),
        ],
    )


@pytest.fixture
async def env(db_schema, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", db_schema)
    monkeypatch.setenv("USE_DATABASE", "true")
    monkeypatch.setenv("NOTIFICATIONS_ENABLED", "false")  # no SMTP/inbox noise in this test
    reset_settings_cache()

    class Env:
        pass

    e = Env()
    e.service = TaskService()
    e.author = await _make_user("author", email_prefix="author")
    e.sme = await _make_user("sme", email_prefix="sme")
    e.sme2 = await _make_user("sme", email_prefix="sme2")
    e.qa = await _make_user("qa", email_prefix="qa")
    yield e


async def test_full_happy_path_sme_accept_auto_advances_to_qa_then_completes(env):
    task_type = await env.service.create_task_type(_three_stage_type(), created_by=env.author)
    task = await env.service.create_task(
        TaskCreate(task_type_id=task_type.id, title="Review Chapter 1"), owner_id=env.author
    )
    assert task.current_stage_key == "content_creation"
    assert task.status == "ongoing"

    task = await env.service.submit_task(
        task.id, TaskSubmitRequest(assignee_ids=[env.sme]), actor_id=env.author
    )
    assert task.current_stage_key == "sme_review"

    task = await env.service.apply_action(
        task.id, TaskActionRequest(action="accept", comment="looks good"), actor_id=env.sme
    )
    assert task.current_stage_key == "qa_review", "a single SME accept should auto-advance to QA"
    assert task.status == "ongoing"

    task = await env.service.apply_action(
        task.id, TaskActionRequest(action="accept"), actor_id=env.qa
    )
    assert task.status == "completed"
    assert task.completed_at is not None


async def test_deliver_to_client_marks_the_task_complete_and_actually_emails_the_deliverable(env, monkeypatch):
    """A real, confirmed verification gap: an earlier manual end-to-end run
    of this flow through the editor UI confirmed the task reaches
    `status == "completed"` after "Deliver to Client", but never verified
    the SMTP email `deliver_to_client` also sends (see its own docstring) -
    the local test backend used for that run had no SMTP host configured,
    and `Mailer.enabled` (notification_service.py) silently no-ops without
    one, so a broken email would have passed unnoticed. This mocks only the
    socket-level `Mailer._send` (never touches a real SMTP server) to prove
    an email is genuinely attempted, with the right recipient and content."""
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    reset_settings_cache()
    reset_notification_service()
    sent: list[tuple[str, str, str]] = []
    monkeypatch.setattr(Mailer, "_send", lambda self, to, subject, body: sent.append((to, subject, body)))

    try:
        task_type = await env.service.create_task_type(_three_stage_type(), created_by=env.author)
        task = await env.service.create_task(
            TaskCreate(task_type_id=task_type.id, title="Review Chapter 1"), owner_id=env.author
        )

        task = await env.service.deliver_to_client(
            task.id,
            TaskDeliverToClientRequest(client_email="client@example.com", note="Final cut, ready to ship."),
            actor_id=env.author,
            deliverable_path="exports/chapter_1.pdf",
        )
        assert task.status == "completed"
        assert task.completed_at is not None

        assert len(sent) == 1, "deliver_to_client must actually attempt to send exactly one email"
        to, subject, body = sent[0]
        assert to == "client@example.com"
        assert "Review Chapter 1" in subject
        assert "Final cut, ready to ship." in body
        assert "exports/chapter_1.pdf" in body
    finally:
        reset_notification_service()


async def test_return_bounces_back_to_content_creation_with_a_mandatory_comment(env):
    task_type = await env.service.create_task_type(_three_stage_type(), created_by=env.author)
    task = await env.service.create_task(
        TaskCreate(task_type_id=task_type.id, title="Review Chapter 2"), owner_id=env.author
    )
    task = await env.service.submit_task(
        task.id, TaskSubmitRequest(assignee_ids=[env.sme]), actor_id=env.author
    )

    with pytest.raises(ValidationFailedError):
        await env.service.apply_action(
            task.id, TaskActionRequest(action="return", comment=""), actor_id=env.sme
        )

    task = await env.service.apply_action(
        task.id, TaskActionRequest(action="return", comment="missing citations"), actor_id=env.sme
    )
    assert task.current_stage_key == "content_creation"
    assert task.status == "returned"


async def test_hold_also_bounces_back_to_content_creation(env):
    task_type = await env.service.create_task_type(_three_stage_type(), created_by=env.author)
    task = await env.service.create_task(
        TaskCreate(task_type_id=task_type.id, title="Review Chapter 3"), owner_id=env.author
    )
    task = await env.service.submit_task(
        task.id, TaskSubmitRequest(assignee_ids=[env.sme]), actor_id=env.author
    )
    task = await env.service.apply_action(
        task.id, TaskActionRequest(action="hold", comment="waiting on SME availability"),
        actor_id=env.sme,
    )
    assert task.current_stage_key == "content_creation"
    assert task.status == "on_hold"


async def test_default_any_one_sme_accept_closes_the_stage(env):
    """Confirmed default (design doc §7 Q1): require_all_assignees=False -
    the FIRST SME to accept advances the stage even though a second SME is
    still pending."""
    task_type = await env.service.create_task_type(
        _three_stage_type(require_all=False), created_by=env.author
    )
    task = await env.service.create_task(
        TaskCreate(task_type_id=task_type.id, title="Review Chapter 4"), owner_id=env.author
    )
    task = await env.service.submit_task(
        task.id, TaskSubmitRequest(assignee_ids=[env.sme, env.sme2]), actor_id=env.author
    )
    task = await env.service.apply_action(
        task.id, TaskActionRequest(action="accept"), actor_id=env.sme
    )
    assert task.current_stage_key == "qa_review", "the first accept alone should close the stage"


async def test_require_all_assignees_waits_for_every_sme(env):
    task_type = await env.service.create_task_type(
        _three_stage_type(require_all=True), created_by=env.author
    )
    task = await env.service.create_task(
        TaskCreate(task_type_id=task_type.id, title="Review Chapter 5"), owner_id=env.author
    )
    task = await env.service.submit_task(
        task.id, TaskSubmitRequest(assignee_ids=[env.sme, env.sme2]), actor_id=env.author
    )
    task = await env.service.apply_action(
        task.id, TaskActionRequest(action="accept"), actor_id=env.sme
    )
    assert task.current_stage_key == "sme_review", "stage must not advance until every SME accepts"

    task = await env.service.apply_action(
        task.id, TaskActionRequest(action="accept"), actor_id=env.sme2
    )
    assert task.current_stage_key == "qa_review", "stage should advance once the LAST SME accepts"


async def test_a_non_assignee_cannot_act_on_a_stage(env):
    task_type = await env.service.create_task_type(_three_stage_type(), created_by=env.author)
    task = await env.service.create_task(
        TaskCreate(task_type_id=task_type.id, title="Review Chapter 6"), owner_id=env.author
    )
    task = await env.service.submit_task(
        task.id, TaskSubmitRequest(assignee_ids=[env.sme]), actor_id=env.author
    )
    with pytest.raises(ConflictError):
        # env.qa was never assigned to the sme_review stage
        await env.service.apply_action(
            task.id, TaskActionRequest(action="accept"), actor_id=env.qa
        )


async def test_only_the_owner_may_submit_or_update_a_task(env):
    task_type = await env.service.create_task_type(_three_stage_type(), created_by=env.author)
    task = await env.service.create_task(
        TaskCreate(task_type_id=task_type.id, title="Review Chapter 7"), owner_id=env.author
    )
    with pytest.raises(ConflictError):
        await env.service.submit_task(
            task.id, TaskSubmitRequest(assignee_ids=[env.sme]), actor_id=env.sme
        )


async def test_overdue_worker_flags_only_tasks_past_their_own_due_at(env):
    task_type = await env.service.create_task_type(
        _three_stage_type(sla_hours=1), created_by=env.author
    )
    overdue_task = await env.service.create_task(
        TaskCreate(task_type_id=task_type.id, title="Already overdue"), owner_id=env.author
    )
    not_yet_task = await env.service.create_task(
        TaskCreate(task_type_id=task_type.id, title="Not due yet"), owner_id=env.author
    )
    # Backdate one task's own due_at into the past directly - create_task
    # always computes it relative to "now", so this is the only way to get
    # a genuinely overdue row without sleeping in the test.
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            text("UPDATE tasks SET due_at = :due WHERE id = :id"),
            {"due": datetime.now(timezone.utc) - timedelta(hours=1), "id": overdue_task.id},
        )

    flagged = await TaskOverdueWorker().run_once()
    assert flagged >= 1

    async with get_session_factory()() as session:
        overdue_status = await session.scalar(
            text("SELECT status FROM tasks WHERE id = :id"), {"id": overdue_task.id}
        )
        not_yet_status = await session.scalar(
            text("SELECT status FROM tasks WHERE id = :id"), {"id": not_yet_task.id}
        )
    assert overdue_status == "overdue"
    assert not_yet_status == "ongoing", "a task not yet past its own due_at must be left alone"


async def test_accept_is_blocked_until_every_acceptance_criterion_is_acknowledged(env):
    task_type = await env.service.create_task_type(
        TaskTypeCreate(
            slug=f"criteria-{uuid.uuid4().hex[:8]}",
            name="Course Review Pipeline",
            stages=[
                TaskTypeStage(
                    key="content_creation", label="Create", responsible_role="author", sla_hours=48,
                ),
                TaskTypeStage(
                    key="sme_review", label="SME review", responsible_role="sme", sla_hours=24,
                    acceptance_criteria=["Facts verified", "No plagiarism", "Tone matches brief"],
                ),
                TaskTypeStage(key="qa_review", label="QA validation", responsible_role="qa", sla_hours=24),
            ],
        ),
        created_by=env.author,
    )
    task = await env.service.create_task(
        TaskCreate(task_type_id=task_type.id, title="Needs acceptance checklist"), owner_id=env.author
    )
    task = await env.service.submit_task(
        task.id, TaskSubmitRequest(assignee_ids=[env.sme]), actor_id=env.author
    )
    assert task.current_stage_key == "sme_review"

    with pytest.raises(ValidationFailedError):
        await env.service.apply_action(
            task.id,
            TaskActionRequest(action="accept", acknowledged_criteria=["Facts verified"]),
            actor_id=env.sme,
        )

    task = await env.service.apply_action(
        task.id,
        TaskActionRequest(
            action="accept",
            acknowledged_criteria=["Facts verified", "No plagiarism", "Tone matches brief"],
        ),
        actor_id=env.sme,
    )
    assert task.current_stage_key == "qa_review"


async def test_completion_audit_metadata_is_captured_and_safely_null_without_it(env):
    """The client's explicit "who/how/where/device/IP" completion-audit
    requirement - captured when a RequestContext is supplied, and never an
    error (just all-None fields) when it isn't, e.g. a script/worker call
    with no real HTTP request behind it."""
    task_type = await env.service.create_task_type(_three_stage_type(), created_by=env.author)
    task = await env.service.create_task(
        TaskCreate(task_type_id=task_type.id, title="Audited completion"), owner_id=env.author
    )

    context = RequestContext(
        ip_address="203.0.113.7",
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0 Safari/537.36",
        device_label="Chrome on Windows",
        geo_city="Mumbai",
        geo_country="India",
    )
    task = await env.service.submit_task(
        task.id, TaskSubmitRequest(assignee_ids=[env.sme]), actor_id=env.author, context=context
    )

    async with get_session_factory()() as session:
        row = await session.execute(
            text(
                "SELECT ip_address, user_agent, device_label, geo_city, geo_country "
                "FROM task_transitions WHERE task_id = :id AND action = 'submitted'"
            ),
            {"id": task.id},
        )
        ip_address, user_agent, device_label, geo_city, geo_country = row.one()
    assert ip_address == "203.0.113.7"
    assert device_label == "Chrome on Windows"
    assert geo_city == "Mumbai"
    assert geo_country == "India"

    # No context at all (the create_task call above never passed one) -
    # every field stays safely None, never an error.
    async with get_session_factory()() as session:
        row = await session.execute(
            text(
                "SELECT ip_address, user_agent, device_label, geo_city, geo_country "
                "FROM task_transitions WHERE task_id = :id AND action = 'created'"
            ),
            {"id": task.id},
        )
        fields = row.one()
    assert all(field is None for field in fields)
