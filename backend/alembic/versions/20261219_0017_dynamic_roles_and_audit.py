"""Dynamic roles/permissions and a unified audit-trail system.

Adds `roles`, `permissions`, `role_permissions`, `user_roles`, `audit_logs`;
backfills them from today's `app/core/roles.py` enums (`Role`,
`Permission`, `ROLE_PERMISSIONS`) and every existing `users.role` value, so
behaviour is unchanged on day one - only now it is admin-editable data, not
a backend code change. Also widens `users.role` (dropping its old fixed-set
check constraint - it becomes a denormalized "primary role" cache that can
hold a brand new custom role slug, not just one of the original 7) and adds
completion/action audit columns to `task_transitions` (ip/user-agent/
device/geo - see app.core.request_context).

See docs/TASK_MANAGEMENT_DESIGN.md for the Task Management System this
builds on.

Revision ID: 20261219_0017
Revises: 20261218_0016
"""

import uuid
from datetime import datetime, timezone

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261219_0017"
down_revision = "20261218_0016"
branch_labels = None
depends_on = None

# Mirrors app/core/roles.py exactly, at the moment this migration was
# written - a literal, frozen snapshot (not an import of app code), the
# same convention 20261218_0016's own `_VALID_ROLES` already follows.
_ROLES = (
    ("author", "Author"),
    ("editor_reviewer", "Editor / Reviewer"),
    ("manager", "Manager"),
    ("admin", "Admin"),
    ("super_admin", "Super Admin"),
    ("sme", "SME"),
    ("qa", "QA"),
)

_PERMISSIONS = (
    "create_content", "edit_own_draft", "comment_own_content", "export_own_draft",
    "view_review_queue", "view_published_content", "edit_content_under_review",
    "comment_any_content", "approve_reject_content", "export_approved_content",
    "view_projects_and_reports", "comment_for_coordination", "manage_project_schedule",
    "full_platform_visibility", "manage_users_and_roles", "manage_templates_and_knowledge_base",
    "manage_system_configuration", "export_any_content",
    "manage_task_types", "grant_template_access", "create_task", "submit_task_for_review",
    "review_as_sme", "review_as_qa", "view_task_dashboard",
)

_ROLE_PERMISSIONS: dict[str, tuple[str, ...]] = {
    "author": ("create_content", "edit_own_draft", "comment_own_content", "export_own_draft",
               "create_task", "submit_task_for_review"),
    "editor_reviewer": ("view_review_queue", "view_published_content", "edit_content_under_review",
                         "comment_any_content", "approve_reject_content", "export_approved_content"),
    "manager": ("view_projects_and_reports", "view_published_content", "comment_for_coordination",
                "manage_project_schedule", "view_task_dashboard"),
    "admin": ("full_platform_visibility", "manage_users_and_roles", "manage_templates_and_knowledge_base",
              "manage_system_configuration", "export_any_content", "grant_template_access",
              "view_task_dashboard"),
    "super_admin": ("full_platform_visibility", "manage_users_and_roles",
                     "manage_templates_and_knowledge_base", "manage_system_configuration",
                     "export_any_content", "grant_template_access", "view_task_dashboard",
                     "manage_task_types"),
    "sme": ("review_as_sme",),
    "qa": ("review_as_qa",),
}


def _name_from_slug(slug: str) -> str:
    return slug.replace("_", " ").title()


def upgrade() -> None:
    uuid_type = postgresql.UUID(as_uuid=True)
    timestamp_type = sa.DateTime(timezone=True)
    bind = op.get_bind()
    now = datetime.now(timezone.utc)

    # --- users.role: drop the fixed-set check constraint - a custom role
    # created from the new /admin/roles UI has no enum member to validate
    # against, and `user_roles` (not this column) is the real source of
    # truth for authorization from here on. ---
    op.drop_constraint("ck_users_role_valid", "users", type_="check")
    op.alter_column("users", "role", type_=sa.String(length=80))

    # --- roles ---
    op.create_table(
        "roles",
        sa.Column("id", uuid_type, nullable=False),
        sa.Column("slug", sa.String(length=80), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("is_system", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_by", uuid_type, nullable=True),
        sa.Column("created_at", timestamp_type, nullable=False),
        sa.Column("updated_at", timestamp_type, nullable=False),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug", name="uq_roles_slug"),
    )
    op.create_index("ix_roles_slug", "roles", ["slug"])

    # --- permissions ---
    op.create_table(
        "permissions",
        sa.Column("id", uuid_type, nullable=False),
        sa.Column("slug", sa.String(length=80), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug", name="uq_permissions_slug"),
    )
    op.create_index("ix_permissions_slug", "permissions", ["slug"])

    # --- role_permissions ---
    op.create_table(
        "role_permissions",
        sa.Column("id", uuid_type, nullable=False),
        sa.Column("role_id", uuid_type, nullable=False),
        sa.Column("permission_id", uuid_type, nullable=False),
        sa.ForeignKeyConstraint(["role_id"], ["roles.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["permission_id"], ["permissions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("role_id", "permission_id", name="uq_role_permissions_pair"),
    )
    op.create_index("ix_role_permissions_role_id", "role_permissions", ["role_id"])
    op.create_index("ix_role_permissions_permission_id", "role_permissions", ["permission_id"])

    # --- user_roles ---
    op.create_table(
        "user_roles",
        sa.Column("id", uuid_type, nullable=False),
        sa.Column("user_id", uuid_type, nullable=False),
        sa.Column("role_id", uuid_type, nullable=False),
        sa.Column("assigned_by", uuid_type, nullable=True),
        sa.Column("assigned_at", timestamp_type, nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["role_id"], ["roles.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["assigned_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "role_id", name="uq_user_roles_pair"),
    )
    op.create_index("ix_user_roles_user_id", "user_roles", ["user_id"])
    op.create_index("ix_user_roles_role_id", "user_roles", ["role_id"])

    # --- audit_logs ---
    op.create_table(
        "audit_logs",
        sa.Column("id", uuid_type, nullable=False),
        sa.Column("category", sa.String(length=16), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("actor_id", uuid_type, nullable=True),
        sa.Column("actor_email", sa.String(length=320), nullable=True),
        sa.Column("target_type", sa.String(length=32), nullable=True),
        sa.Column("target_id", sa.String(length=100), nullable=True),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.Column("user_agent", sa.Text(), nullable=True),
        sa.Column("detail", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("created_at", timestamp_type, nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_audit_logs_category", "audit_logs", ["category"])
    op.create_index("ix_audit_logs_action", "audit_logs", ["action"])
    op.create_index("ix_audit_logs_actor_id", "audit_logs", ["actor_id"])
    op.create_index("ix_audit_logs_target_id", "audit_logs", ["target_id"])
    op.create_index("ix_audit_logs_created_at", "audit_logs", ["created_at"])

    # --- task_transitions: completion/action audit metadata ---
    op.add_column("task_transitions", sa.Column("ip_address", sa.String(length=64), nullable=True))
    op.add_column("task_transitions", sa.Column("user_agent", sa.Text(), nullable=True))
    op.add_column("task_transitions", sa.Column("device_label", sa.String(length=100), nullable=True))
    op.add_column("task_transitions", sa.Column("geo_city", sa.String(length=100), nullable=True))
    op.add_column("task_transitions", sa.Column("geo_country", sa.String(length=100), nullable=True))

    # --- backfill: seed roles/permissions/role_permissions from today's
    # Python enums, and one user_roles row per existing user from their
    # current users.role - behaviour is byte-identical on day one. ---
    roles_table = sa.table(
        "roles", sa.column("id", uuid_type), sa.column("slug", sa.String()),
        sa.column("name", sa.String()), sa.column("description", sa.String()),
        sa.column("is_system", sa.Boolean()), sa.column("is_active", sa.Boolean()),
        sa.column("created_at", timestamp_type), sa.column("updated_at", timestamp_type),
    )
    permissions_table = sa.table(
        "permissions", sa.column("id", uuid_type), sa.column("slug", sa.String()),
        sa.column("name", sa.String()), sa.column("description", sa.String()),
    )
    role_permissions_table = sa.table(
        "role_permissions", sa.column("id", uuid_type),
        sa.column("role_id", uuid_type), sa.column("permission_id", uuid_type),
    )
    user_roles_table = sa.table(
        "user_roles", sa.column("id", uuid_type), sa.column("user_id", uuid_type),
        sa.column("role_id", uuid_type), sa.column("assigned_by", uuid_type),
        sa.column("assigned_at", timestamp_type),
    )

    role_ids: dict[str, uuid.UUID] = {slug: uuid.uuid4() for slug, _ in _ROLES}
    permission_ids: dict[str, uuid.UUID] = {slug: uuid.uuid4() for slug in _PERMISSIONS}

    bind.execute(
        roles_table.insert(),
        [
            {
                "id": role_ids[slug], "slug": slug, "name": name, "description": "",
                "is_system": True, "is_active": True, "created_at": now, "updated_at": now,
            }
            for slug, name in _ROLES
        ],
    )
    bind.execute(
        permissions_table.insert(),
        [
            {"id": permission_ids[slug], "slug": slug, "name": _name_from_slug(slug), "description": ""}
            for slug in _PERMISSIONS
        ],
    )
    role_permission_rows = [
        {"id": uuid.uuid4(), "role_id": role_ids[role_slug], "permission_id": permission_ids[perm_slug]}
        for role_slug, perm_slugs in _ROLE_PERMISSIONS.items()
        for perm_slug in perm_slugs
    ]
    if role_permission_rows:
        bind.execute(role_permissions_table.insert(), role_permission_rows)

    # Backfilling `user_roles` from each existing user's current `role`
    # value needs to actually read that data - impossible when generating
    # an offline SQL script (`alembic upgrade head --sql`, no live
    # connection to read from). Skipped in that mode, same as any other
    # data-dependent step would have to be; a DBA running the generated
    # script by hand against a real database runs this backfill separately,
    # and a fresh/empty database has no existing users to migrate anyway.
    if not context.is_offline_mode():
        existing_users = bind.execute(sa.text("SELECT id, role FROM users")).fetchall()
        user_role_rows = []
        for user_id, role_slug in existing_users:
            role_id = role_ids.get(role_slug)
            if role_id is None:
                # A row with a role value outside the original 7 (shouldn't
                # exist - the check constraint being dropped above enforced
                # exactly this set until now) - skip rather than guess; such a
                # user simply has no user_roles row until an admin assigns one
                # from the new /admin/roles UI.
                continue
            user_role_rows.append(
                {"id": uuid.uuid4(), "user_id": user_id, "role_id": role_id, "assigned_by": None, "assigned_at": now}
            )
        if user_role_rows:
            bind.execute(user_roles_table.insert(), user_role_rows)


def downgrade() -> None:
    op.drop_column("task_transitions", "geo_country")
    op.drop_column("task_transitions", "geo_city")
    op.drop_column("task_transitions", "device_label")
    op.drop_column("task_transitions", "user_agent")
    op.drop_column("task_transitions", "ip_address")

    op.drop_index("ix_audit_logs_created_at", table_name="audit_logs")
    op.drop_index("ix_audit_logs_target_id", table_name="audit_logs")
    op.drop_index("ix_audit_logs_actor_id", table_name="audit_logs")
    op.drop_index("ix_audit_logs_action", table_name="audit_logs")
    op.drop_index("ix_audit_logs_category", table_name="audit_logs")
    op.drop_table("audit_logs")

    op.drop_index("ix_user_roles_role_id", table_name="user_roles")
    op.drop_index("ix_user_roles_user_id", table_name="user_roles")
    op.drop_table("user_roles")

    op.drop_index("ix_role_permissions_permission_id", table_name="role_permissions")
    op.drop_index("ix_role_permissions_role_id", table_name="role_permissions")
    op.drop_table("role_permissions")

    op.drop_index("ix_permissions_slug", table_name="permissions")
    op.drop_table("permissions")

    op.drop_index("ix_roles_slug", table_name="roles")
    op.drop_table("roles")

    op.alter_column("users", "role", type_=sa.String(length=32))
    roles_sql = ", ".join(
        f"'{role}'" for role in ("author", "editor_reviewer", "manager", "admin", "super_admin", "sme", "qa")
    )
    op.create_check_constraint("ck_users_role_valid", "users", f"role IN ({roles_sql})")
