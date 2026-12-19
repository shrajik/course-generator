"""Unified audit-trail writer - see app/db/models.py's `AuditLogEntry` for
the full design rationale (Admin / Event / Access-security categories).

One function, called from a deliberately small set of places (role/
permission changes, user activate/deactivate, task-type create/version,
template-access grant/revoke, every `task_transitions` insert, login
success/failure, logout, 403s) - never a blanket request-logging
middleware, which would be noisy and slow for no benefit (most requests are
not admin/workflow/security-relevant).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import AuditLogEntry
from app.db.repositories.audit_logs import AuditLogRepository
from app.db.session import get_session_factory
from app.schemas.audit_trail import AuditCategory

log = get_logger(__name__)


async def record_audit_event(
    *,
    category: AuditCategory,
    action: str,
    actor_id: uuid.UUID | None = None,
    actor_email: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    detail: dict[str, Any] | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
    session: AsyncSession | None = None,
) -> None:
    """Writes one audit-trail row. Pass `session` to join an already-open
    transaction (e.g. the same `session.begin()` block that's also writing
    the role change / task transition itself, so the audit row can never
    exist without the action it describes, or vice versa); omit it to open
    a short-lived transaction of its own (e.g. a login attempt, which has
    no other DB write to join).

    Never raises past this function for a STANDALONE write (no `session`
    given) - an audit-trail failure must not block the real action it is
    only recording. A write that joins an existing transaction (`session`
    given) is allowed to propagate, the same as any other write in that
    transaction would - if the DB rejects it, the whole transaction should
    roll back along with it, not silently lose the audit trail for an
    action that otherwise appears to have succeeded.
    """
    entry = AuditLogEntry(
        category=category,
        action=action,
        actor_id=actor_id,
        actor_email=actor_email,
        target_type=target_type,
        target_id=target_id,
        ip_address=ip_address,
        user_agent=user_agent,
        detail=detail or {},
        created_at=datetime.now(timezone.utc),
    )
    if session is not None:
        await AuditLogRepository(session).create(entry)
        return
    try:
        async with get_session_factory()() as own_session:
            async with own_session.begin():
                await AuditLogRepository(own_session).create(entry)
    except Exception as exc:  # noqa: BLE001 - never blocks the action it records
        log.warning("Could not record audit event (%s/%s): %s", category, action, exc)
