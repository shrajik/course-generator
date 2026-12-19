"""The unified audit-trail's real call sites write what they say they do -
Admin / Event / Access-security - against a real PostgreSQL, the same
TEST_DATABASE_URL-gated pattern test_task_service.py already uses. See
app/db/models.py's `AuditLogEntry` and app/services/audit_log_service.py for
the full design.
"""

from __future__ import annotations

import os
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.config import reset_settings_cache
from app.db.repositories.audit_logs import AuditLogRepository
from app.db.session import get_session_factory
from app.schemas.task import TaskActionRequest, TaskCreate, TaskSubmitRequest, TaskTypeCreate, TaskTypeStage
from app.services.task_service import TaskService

DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL is not configured")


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


@pytest.fixture(scope="module", autouse=True)
def migrated_database(db_schema):
    os.environ["JWT_SECRET"] = "test-access-secret"
    os.environ["JWT_REFRESH_SECRET"] = "test-refresh-secret"
    reset_settings_cache()


@pytest.fixture
def audit_client(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", DATABASE_URL or "")
    monkeypatch.setenv("USE_DATABASE", "true")
    monkeypatch.setenv("JWT_SECRET", "test-access-secret")
    monkeypatch.setenv("JWT_REFRESH_SECRET", "test-refresh-secret")
    monkeypatch.setenv("INITIAL_ADMIN_EMAIL", "")
    reset_settings_cache()

    from app.main import app

    with TestClient(app) as test_client:
        yield test_client

    reset_settings_cache()


def _email(prefix: str) -> str:
    return f"{prefix}.{uuid.uuid4().hex}@example.com"


# --- Event category: every task_transitions insert mirrors into audit_logs ---


async def test_task_transitions_mirror_into_the_event_audit_category(db_schema, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", db_schema)
    monkeypatch.setenv("USE_DATABASE", "true")
    monkeypatch.setenv("NOTIFICATIONS_ENABLED", "false")
    reset_settings_cache()

    author = await _make_user("author", email_prefix="evt-author")
    sme = await _make_user("sme", email_prefix="evt-sme")
    service = TaskService()

    task_type = await service.create_task_type(
        TaskTypeCreate(
            slug=f"audit-evt-{uuid.uuid4().hex[:8]}",
            name="Audit Event Probe",
            stages=[
                TaskTypeStage(key="content_creation", label="Create", responsible_role="author", sla_hours=48),
                TaskTypeStage(key="sme_review", label="SME review", responsible_role="sme", sla_hours=24),
            ],
        ),
        created_by=author,
    )
    task = await service.create_task(
        TaskCreate(task_type_id=task_type.id, title="Audit-logged task"), owner_id=author
    )
    task = await service.submit_task(task.id, TaskSubmitRequest(assignee_ids=[sme]), actor_id=author)
    await service.apply_action(task.id, TaskActionRequest(action="accept"), actor_id=sme)

    async with get_session_factory()() as session:
        entries = await AuditLogRepository(session).list(
            category="event", target_type="task", target_id=str(task.id), limit=50
        )
        actions = {e.action for e in entries}
        assert "task_created" in actions
        assert "task_submitted" in actions
        assert "task_accepted" in actions
        accept_entry = next(e for e in entries if e.action == "task_accepted")
        assert accept_entry.actor_id == sme
        assert accept_entry.detail.get("to_stage") is not None


# --- Security category: login success/failure, logout, permission_denied ---


def test_login_success_and_failure_are_recorded_as_security_events(audit_client):
    email = _email("sec-login")
    password = "CourseTest123!"
    register = audit_client.post("/auth/register", json={"email": email, "password": password})
    assert register.status_code == 201, register.text
    audit_client.post("/auth/logout")

    bad_login = audit_client.post("/auth/login", json={"email": email, "password": "wrong-password"})
    assert bad_login.status_code == 401, bad_login.text

    good_login = audit_client.post("/auth/login", json={"email": email, "password": password})
    assert good_login.status_code == 200, good_login.text

    logout = audit_client.post("/auth/logout")
    assert logout.status_code == 200

    async def _query():
        async with get_session_factory()() as session:
            return await AuditLogRepository(session).list(category="security", actor_email=email, limit=50)

    entries = audit_client.portal.call(_query)
    actions = [e.action for e in entries]
    assert "login_failed" in actions
    assert "login_success" in actions
    assert "logout" in actions


def test_permission_denied_is_recorded_as_a_security_event(audit_client):
    email = _email("sec-403")
    register = audit_client.post("/auth/register", json={"email": email, "password": "CourseTest123!"})
    assert register.status_code == 201, register.text
    user_id = register.json()["user"]["id"]

    forbidden = audit_client.get("/admin/dashboard")
    assert forbidden.status_code == 403, forbidden.text

    async def _query():
        async with get_session_factory()() as session:
            return await AuditLogRepository(session).list(
                category="security", action="permission_denied", actor_id=uuid.UUID(user_id), limit=50
            )

    entries = audit_client.portal.call(_query)
    assert len(entries) >= 1
    assert entries[0].detail.get("required_roles")


# --- Admin category: user activate/deactivate ---


def test_user_deactivation_is_recorded_as_an_admin_event(audit_client, monkeypatch):
    admin_email = _email("sec-admin")
    monkeypatch.setenv("INITIAL_ADMIN_EMAIL", admin_email)
    reset_settings_cache()

    admin = audit_client.post(
        "/auth/register", json={"email": admin_email, "password": "CourseTest123!"}
    ).json()["user"]
    audit_client.post("/auth/logout")

    target_email = _email("sec-target")
    target = audit_client.post(
        "/auth/register", json={"email": target_email, "password": "CourseTest123!"}
    ).json()["user"]
    audit_client.post("/auth/logout")

    audit_client.post("/auth/login", json={"email": admin_email, "password": "CourseTest123!"})
    status_update = audit_client.patch(
        f"/admin/users/{target['id']}/status", json={"is_active": False}
    )
    assert status_update.status_code == 200, status_update.text

    async def _query():
        async with get_session_factory()() as session:
            return await AuditLogRepository(session).list(
                category="admin", action="user_deactivated", target_type="user", target_id=target["id"]
            )

    entries = audit_client.portal.call(_query)
    assert len(entries) == 1
    assert entries[0].actor_id == uuid.UUID(admin["id"])
