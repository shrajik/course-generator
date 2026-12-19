"""FastAPI dependency injection for database services."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Coroutine
from uuid import UUID

from fastapi import Cookie, Depends, Header, Request

from app.core.config import get_settings
from app.core.errors import ForbiddenError, UnauthorizedError
from app.core.request_context import RequestContext, capture_request_context
from app.core.roles import Permission, Role
from app.core.security import verify_access_token
from app.db.models import User
from app.db.service import DatabaseService, get_database_service
from app.db.repositories.users import UserRepository
from app.db.session import get_session_factory
from app.services.audit_log_service import record_audit_event
from app.services.role_service import get_user_permission_slugs, get_user_role_slugs


async def get_db_service() -> AsyncIterator[DatabaseService]:
    """Request-scoped DatabaseService, for routes that talk to Postgres directly."""
    async with get_database_service() as db:
        yield db


async def get_current_user(
    access_token: str | None = Cookie(default=None),
    authorization: str | None = Header(default=None),
) -> User:
    """Load the active user authenticated by the access-token cookie."""
    token = access_token or _bearer_token(authorization)
    if not token:
        raise UnauthorizedError("Authentication required")

    payload = verify_access_token(token)
    if payload is None:
        raise UnauthorizedError("Authentication required")

    try:
        user_id = UUID(str(payload["sub"]))
    except (KeyError, TypeError, ValueError):
        raise UnauthorizedError("Authentication required") from None

    async with get_session_factory()() as session:
        user = await UserRepository(session).get_by_id(user_id)
        if user is None or not user.is_active:
            raise UnauthorizedError("Authentication required")
        return user


async def get_current_user_if_db_enabled(
    access_token: str | None = Cookie(default=None),
    authorization: str | None = Header(default=None),
) -> User | None:
    """Like `get_current_user`, but only when Postgres-backed identity exists.

    Course ownership is a database concept (`courses.owner_id -> users.id`).
    With `USE_DATABASE=false` (the offline/filesystem mode used by the mock-AI
    pipeline test suite and DB-less local runs) there is no user table to
    authenticate against, so course/document routes keep their previous
    unauthenticated behaviour there and skip ownership checks entirely.
    """
    if not get_settings().use_database:
        return None
    return await get_current_user(access_token=access_token, authorization=authorization)


def require_roles(*allowed: Role) -> Callable[[User], Coroutine[None, None, User]]:
    """Build a dependency that requires the current user to hold one of `allowed`.

    Centralises role checks so individual routes never compare `user.role`
    strings inline - they just declare `Depends(require_roles(Role.MANAGER, Role.ADMIN))`.

    Checks the user's EFFECTIVE role SET (`role_service.get_user_role_
    slugs` - their `user_roles` rows union their denormalized `User.role`),
    not just a single field - this is what makes "one person, many roles"
    actually work. Every existing call site stays textually unchanged;
    only this one function's internals changed, which is why this
    migration is safe and contained.

    A denied attempt is recorded in the security audit trail here, not in
    a generic exception handler - by the time `ForbiddenError` would reach
    one, `current_user` is no longer in scope, but it already is here.
    """

    async def dependency(current_user: User = Depends(get_current_user)) -> User:
        allowed_slugs = {role.value for role in allowed}
        # Fast path: most users' primary role already decides this, with no
        # extra DB round trip - the `user_roles` lookup below only matters
        # for someone whose qualifying role is a SECONDARY one.
        if current_user.role in allowed_slugs:
            return current_user
        async with get_session_factory()() as session:
            role_slugs = await get_user_role_slugs(session, current_user)
        if not (role_slugs & allowed_slugs):
            await record_audit_event(
                category="security",
                action="permission_denied",
                actor_id=current_user.id,
                actor_email=current_user.email,
                target_type="route",
                detail={"required_roles": sorted(allowed_slugs), "actual_roles": sorted(role_slugs)},
            )
            raise ForbiddenError("You do not have permission to perform this action")
        return current_user

    return dependency


def require_permission(*allowed: Permission) -> Callable[[User], Coroutine[None, None, User]]:
    """Like `require_roles`, but gated by PERMISSION rather than a fixed
    set of role names - the actual "no more backend changes" lever: an
    admin creates a brand new role from `/admin/roles`, grants it one of
    `allowed`, and any route written against `require_permission(...)`
    works for that role immediately, with zero deploy. New Task Management
    routes are written against this going forward; existing routes keep
    `require_roles` unchanged."""

    async def dependency(current_user: User = Depends(get_current_user)) -> User:
        async with get_session_factory()() as session:
            permission_slugs = await get_user_permission_slugs(session, current_user)
        allowed_slugs = {permission.value for permission in allowed}
        if not (permission_slugs & allowed_slugs):
            await record_audit_event(
                category="security",
                action="permission_denied",
                actor_id=current_user.id,
                actor_email=current_user.email,
                target_type="route",
                detail={"required_permissions": sorted(allowed_slugs)},
            )
            raise ForbiddenError("You do not have permission to perform this action")
        return current_user

    return dependency


get_current_admin = require_roles(Role.ADMIN, Role.SUPER_ADMIN)
get_current_super_admin = require_roles(Role.SUPER_ADMIN)


async def get_request_context(request: Request) -> RequestContext:
    """Best-effort IP/user-agent/device/geo capture for a Task Management
    completion/action endpoint - see app.core.request_context."""
    return capture_request_context(request)


def _bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token
