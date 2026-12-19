"""Unified audit-trail schemas - see app/db/models.py's `AuditLogEntry` for
the full design rationale (Admin / Event / Access-security categories).

Named `audit_trail`, not `audit`, to stay clearly separate from
app/schemas/audit.py's `AuditReport`/`AuditFinding` - that module is this
codebase's existing course-CONTENT fact-check audit, an unrelated feature
that predates this one and happens to share the word "audit".
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

AuditCategory = Literal["admin", "event", "security"]


class AuditLogEntryOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    category: AuditCategory
    action: str
    actor_id: uuid.UUID | None
    actor_email: str | None
    target_type: str | None
    target_id: str | None
    ip_address: str | None
    user_agent: str | None
    detail: dict[str, Any]
    created_at: datetime


class AuditLogListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[AuditLogEntryOut]
    total: int
    limit: int
    offset: int
