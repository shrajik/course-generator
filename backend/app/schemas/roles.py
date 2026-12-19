"""Dynamic roles/permissions schemas - see app/db/models.py's `RoleDefinition`/
`PermissionDefinition`/`RolePermission`/`UserRole` for the full design
rationale. Permissions stay a fixed, code-aware catalog (seeded from
app/core/roles.py's `Permission` enum); roles are the part an admin can
create and edit from the frontend.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class PermissionOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    slug: str
    name: str
    description: str


class RoleOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    slug: str
    name: str
    description: str
    is_system: bool
    is_active: bool
    permissions: list[str] = Field(default_factory=list)  # permission slugs
    # How many TaskType stages (across every active task type) currently
    # name this role as `responsible_role` - an informational, read-only
    # cross-reference so an admin can see a role with zero task
    # responsibility at a glance (see design note on "every role has a
    # task" - not a hard constraint, a purely organizational role can
    # legitimately have none).
    task_stage_count: int = 0
    created_at: datetime
    updated_at: datetime


class RoleCreate(BaseModel):
    """Body for `POST /admin/roles` - SUPER_ADMIN only."""

    model_config = ConfigDict(extra="forbid")

    slug: str = Field(min_length=1, max_length=80, pattern=r"^[a-z][a-z0-9_]*$")
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    permission_slugs: list[str] = Field(default_factory=list)


class RoleUpdateRequest(BaseModel):
    """Body for `PATCH /admin/roles/{role_id}` - SUPER_ADMIN only. A full
    replace of `permission_slugs` (not a diff) - simplest contract for a
    checkbox-grid UI that always submits its current full state."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    is_active: bool | None = None
    permission_slugs: list[str] | None = None


class UpdateUserRolesRequest(BaseModel):
    """Body for `PATCH /admin/users/{user_id}/roles` - SUPER_ADMIN only.
    Replaces the old single-`role` endpoint: one person, many roles. The
    FIRST id in the list becomes the user's denormalized "primary role"
    (`User.role`) - whatever order the frontend's multi-select submits."""

    model_config = ConfigDict(extra="forbid")

    role_ids: list[uuid.UUID] = Field(min_length=1)
