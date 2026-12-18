"""Platform roles and the high-level permissions the FRD assigns to each.

Centralised here so authorization checks are never duplicated ad hoc across
endpoints - a route depends on `require_roles(...)` (see `api/dependencies.py`)
instead of comparing `user.role` strings inline.

`ROLE_PERMISSIONS` documents the FRD's high-level permission grants per role.
It is descriptive, not yet enforced: this codebase has no draft/review-queue
content model to attach fine-grained content permissions to, so wiring
`has_permission()` into specific endpoints is left for when those features
land, rather than invented here.
"""

from __future__ import annotations

from enum import Enum


class Role(str, Enum):
    AUTHOR = "author"
    EDITOR_REVIEWER = "editor_reviewer"
    MANAGER = "manager"
    ADMIN = "admin"
    # Task Management System roles (see docs/TASK_MANAGEMENT_DESIGN.md).
    # SUPER_ADMIN sits above ADMIN (owns the Task Master Table - only this
    # role may create/version a TaskType); SME and QA are two distinct
    # review stages, not one generic reviewer, matching the notes' own
    # "SME review, then QA validation" two-stage pipeline. No CLIENT role:
    # the client-delivery stage is confirmed as "no login, email only" (the
    # existing Mailer), so it never needs a platform account.
    SUPER_ADMIN = "super_admin"
    SME = "sme"
    QA = "qa"


DEFAULT_ROLE = Role.AUTHOR

ROLE_VALUES: tuple[str, ...] = tuple(role.value for role in Role)


class Permission(str, Enum):
    CREATE_CONTENT = "create_content"
    EDIT_OWN_DRAFT = "edit_own_draft"
    COMMENT_OWN_CONTENT = "comment_own_content"
    EXPORT_OWN_DRAFT = "export_own_draft"

    VIEW_REVIEW_QUEUE = "view_review_queue"
    VIEW_PUBLISHED_CONTENT = "view_published_content"
    EDIT_CONTENT_UNDER_REVIEW = "edit_content_under_review"
    COMMENT_ANY_CONTENT = "comment_any_content"
    APPROVE_REJECT_CONTENT = "approve_reject_content"
    EXPORT_APPROVED_CONTENT = "export_approved_content"

    VIEW_PROJECTS_AND_REPORTS = "view_projects_and_reports"
    COMMENT_FOR_COORDINATION = "comment_for_coordination"
    MANAGE_PROJECT_SCHEDULE = "manage_project_schedule"

    FULL_PLATFORM_VISIBILITY = "full_platform_visibility"
    MANAGE_USERS_AND_ROLES = "manage_users_and_roles"
    MANAGE_TEMPLATES_AND_KNOWLEDGE_BASE = "manage_templates_and_knowledge_base"
    MANAGE_SYSTEM_CONFIGURATION = "manage_system_configuration"
    EXPORT_ANY_CONTENT = "export_any_content"

    # Task Management System (see docs/TASK_MANAGEMENT_DESIGN.md §3.7).
    MANAGE_TASK_TYPES = "manage_task_types"
    GRANT_TEMPLATE_ACCESS = "grant_template_access"
    CREATE_TASK = "create_task"
    SUBMIT_TASK_FOR_REVIEW = "submit_task_for_review"
    REVIEW_AS_SME = "review_as_sme"
    REVIEW_AS_QA = "review_as_qa"
    VIEW_TASK_DASHBOARD = "view_task_dashboard"


ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.AUTHOR: frozenset(
        {
            Permission.CREATE_CONTENT,
            Permission.EDIT_OWN_DRAFT,
            Permission.COMMENT_OWN_CONTENT,
            Permission.EXPORT_OWN_DRAFT,
            # Task Management: AUTHOR is the "Content Creator" of the notes -
            # owns a task end to end (create -> update -> verify -> submit).
            Permission.CREATE_TASK,
            Permission.SUBMIT_TASK_FOR_REVIEW,
        }
    ),
    Role.EDITOR_REVIEWER: frozenset(
        {
            Permission.VIEW_REVIEW_QUEUE,
            Permission.VIEW_PUBLISHED_CONTENT,
            Permission.EDIT_CONTENT_UNDER_REVIEW,
            Permission.COMMENT_ANY_CONTENT,
            Permission.APPROVE_REJECT_CONTENT,
            Permission.EXPORT_APPROVED_CONTENT,
        }
    ),
    Role.MANAGER: frozenset(
        {
            Permission.VIEW_PROJECTS_AND_REPORTS,
            Permission.VIEW_PUBLISHED_CONTENT,
            Permission.COMMENT_FOR_COORDINATION,
            Permission.MANAGE_PROJECT_SCHEDULE,
            # Task Management: MANAGER is the Project Coordinator - dashboard
            # access only, never an action endpoint (see design doc §6).
            Permission.VIEW_TASK_DASHBOARD,
        }
    ),
    Role.ADMIN: frozenset(
        {
            Permission.FULL_PLATFORM_VISIBILITY,
            Permission.MANAGE_USERS_AND_ROLES,
            Permission.MANAGE_TEMPLATES_AND_KNOWLEDGE_BASE,
            Permission.MANAGE_SYSTEM_CONFIGURATION,
            Permission.EXPORT_ANY_CONTENT,
            # Task Management: ADMIN grants template access to content
            # creators and can see the full dashboard, but does not own the
            # Task Master Table itself (that is SUPER_ADMIN-only).
            Permission.GRANT_TEMPLATE_ACCESS,
            Permission.VIEW_TASK_DASHBOARD,
        }
    ),
    Role.SUPER_ADMIN: frozenset(
        {
            # Everything ADMIN has, plus ownership of the Task Master Table -
            # SUPER_ADMIN sits above ADMIN, never a narrower role than it.
            Permission.FULL_PLATFORM_VISIBILITY,
            Permission.MANAGE_USERS_AND_ROLES,
            Permission.MANAGE_TEMPLATES_AND_KNOWLEDGE_BASE,
            Permission.MANAGE_SYSTEM_CONFIGURATION,
            Permission.EXPORT_ANY_CONTENT,
            Permission.GRANT_TEMPLATE_ACCESS,
            Permission.VIEW_TASK_DASHBOARD,
            Permission.MANAGE_TASK_TYPES,
        }
    ),
    Role.SME: frozenset({Permission.REVIEW_AS_SME}),
    Role.QA: frozenset({Permission.REVIEW_AS_QA}),
}


def has_permission(role: str | Role, permission: Permission) -> bool:
    try:
        resolved = Role(role)
    except ValueError:
        return False
    return permission in ROLE_PERMISSIONS.get(resolved, frozenset())
