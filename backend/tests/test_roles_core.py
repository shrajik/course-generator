"""Role/permission plumbing that needs no database: the `Role` enum, the
`require_roles` dependency factory, and the `has_permission` helper.

DB-backed behaviour (login issuing the right role, admin endpoints enforcing
roles, the migration's data transform) lives in test_role_authorization.py,
gated behind TEST_DATABASE_URL like the rest of the Postgres-backed suite.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.errors import ForbiddenError
from app.core.roles import DEFAULT_ROLE, Permission, ROLE_PERMISSIONS, ROLE_VALUES, Role, has_permission

# Only the two tests below need a real DB connection - `require_roles`'s
# rejection path has to check the `user_roles` table for a secondary-role
# match once the cheap primary-role fast path misses (see
# app.api.dependencies.require_roles). Gated individually, not at module
# level, so the rest of this file keeps needing no database.
_TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
_needs_db = pytest.mark.skipif(not _TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not configured")


def test_role_enum_matches_frd_roles():
    # super_admin/sme/qa added for the Task Management System - see
    # docs/TASK_MANAGEMENT_DESIGN.md §3.7 (no "client" role: the client-
    # delivery stage is confirmed email-only, never a platform login).
    assert set(ROLE_VALUES) == {
        "author", "editor_reviewer", "manager", "admin", "super_admin", "sme", "qa",
    }
    assert DEFAULT_ROLE is Role.AUTHOR


def test_every_role_has_at_least_one_permission():
    for role in Role:
        assert ROLE_PERMISSIONS[role], f"{role} has no permissions defined"


def test_author_cannot_approve_or_reject():
    assert has_permission(Role.AUTHOR, Permission.APPROVE_REJECT_CONTENT) is False
    assert has_permission(Role.EDITOR_REVIEWER, Permission.APPROVE_REJECT_CONTENT) is True


def test_manager_cannot_edit_content():
    assert has_permission(Role.MANAGER, Permission.EDIT_CONTENT_UNDER_REVIEW) is False
    assert has_permission(Role.MANAGER, Permission.VIEW_PROJECTS_AND_REPORTS) is True


def test_only_admin_manages_users_and_roles():
    # SUPER_ADMIN sits above ADMIN and holds every ADMIN permission too (see
    # ROLE_PERMISSIONS' own comment) - "only admin" now means "admin or
    # higher", not literally the ADMIN role alone.
    for role in Role:
        expected = role in (Role.ADMIN, Role.SUPER_ADMIN)
        assert has_permission(role, Permission.MANAGE_USERS_AND_ROLES) is expected


def test_has_permission_rejects_unknown_role_string():
    assert has_permission("not-a-role", Permission.VIEW_PUBLISHED_CONTENT) is False


async def test_require_roles_allows_matching_role():
    """The cheap fast path (primary `user.role` already matches) needs no
    DB round trip - see app.api.dependencies.require_roles."""
    from app.api.dependencies import require_roles

    dependency = require_roles(Role.MANAGER, Role.ADMIN)
    fake_manager = SimpleNamespace(role="manager")

    result = await dependency(current_user=fake_manager)

    assert result is fake_manager


@_needs_db
async def test_require_roles_rejects_other_roles(db_schema, monkeypatch):
    """Once the fast path misses, rejection falls through to a real
    `user_roles` lookup (does this user hold the role via a SECONDARY
    grant?) - needs a real DB, unlike the fast-path "allows" case above."""
    monkeypatch.setenv("DATABASE_URL", db_schema)
    from app.api.dependencies import require_roles

    dependency = require_roles(Role.MANAGER, Role.ADMIN)
    fake_author = SimpleNamespace(role="author", id=uuid.uuid4(), email="fake-author@example.com")

    with pytest.raises(ForbiddenError):
        await dependency(current_user=fake_author)


@_needs_db
async def test_get_current_admin_is_admin_only(db_schema, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", db_schema)
    from app.api.dependencies import get_current_admin

    fake_admin = SimpleNamespace(role="admin")
    fake_manager = SimpleNamespace(role="manager", id=uuid.uuid4(), email="fake-manager@example.com")

    assert await get_current_admin(current_user=fake_admin) is fake_admin
    with pytest.raises(ForbiddenError):
        await get_current_admin(current_user=fake_manager)


def test_role_expansion_migration_sql_covers_all_roles():
    """Offline SQL generation needs no live database (mirrors
    test_alembic_initial_migration_generates_sql in test_database_foundation.py)."""
    backend_dir = Path(__file__).parents[1]
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head", "--sql"],
        cwd=backend_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "ck_users_role_valid" in result.stdout
    for role in ROLE_VALUES:
        assert role in result.stdout
