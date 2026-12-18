"""Task Management System: task_types, tasks, task_assignments,
task_transitions, task_evidence, template_access_grants, and the expanded
user role check constraint (super_admin/sme/qa).

See docs/TASK_MANAGEMENT_DESIGN.md for the full design.

Revision ID: 20261218_0016
Revises: 20261127_0015
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261218_0016"
down_revision = "20261127_0015"
branch_labels = None
depends_on = None

_VALID_ROLES = ("author", "editor_reviewer", "manager", "admin", "super_admin", "sme", "qa")


def upgrade() -> None:
    uuid_type = postgresql.UUID(as_uuid=True)
    timestamp_type = sa.DateTime(timezone=True)

    # --- expand the user role check constraint (same pattern 20260905_0003
    # already used to go from the original two roles to four) ---
    op.drop_constraint("ck_users_role_valid", "users", type_="check")
    roles_sql = ", ".join(f"'{role}'" for role in _VALID_ROLES)
    op.create_check_constraint(
        "ck_users_role_valid",
        "users",
        f"role IN ({roles_sql})",
    )

    # --- task_types: the "Task Master Table" ---
    op.create_table(
        "task_types",
        sa.Column("id", uuid_type, nullable=False),
        sa.Column("slug", sa.String(length=80), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("is_current", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("stages_json", postgresql.JSONB(), nullable=False),
        sa.Column("created_by", uuid_type, nullable=True),
        sa.Column("created_at", timestamp_type, nullable=False),
        sa.Column("updated_at", timestamp_type, nullable=False),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug", "version", name="uq_task_types_slug_version"),
    )
    op.create_index("ix_task_types_slug", "task_types", ["slug"])
    op.create_index("ix_task_types_is_current", "task_types", ["is_current"])

    # --- tasks: one running instance of a task_type ---
    op.create_table(
        "tasks",
        sa.Column("id", uuid_type, nullable=False),
        sa.Column("task_type_id", uuid_type, nullable=False),
        sa.Column("course_pk", uuid_type, nullable=True),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("current_stage_key", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="ongoing"),
        sa.Column("owner_id", uuid_type, nullable=True),
        sa.Column("template_id", sa.String(length=100), nullable=True),
        sa.Column("due_at", timestamp_type, nullable=True),
        sa.Column("created_at", timestamp_type, nullable=False),
        sa.Column("updated_at", timestamp_type, nullable=False),
        sa.Column("completed_at", timestamp_type, nullable=True),
        sa.ForeignKeyConstraint(["task_type_id"], ["task_types.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["course_pk"], ["courses.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_tasks_course_pk", "tasks", ["course_pk"])
    op.create_index("ix_tasks_current_stage_key", "tasks", ["current_stage_key"])
    op.create_index("ix_tasks_status", "tasks", ["status"])
    op.create_index("ix_tasks_owner_id", "tasks", ["owner_id"])

    # --- task_assignments: who is responsible for the CURRENT stage ---
    op.create_table(
        "task_assignments",
        sa.Column("id", uuid_type, nullable=False),
        sa.Column("task_id", uuid_type, nullable=False),
        sa.Column("stage_key", sa.String(length=64), nullable=False),
        sa.Column("assignee_id", uuid_type, nullable=False),
        sa.Column("assigned_by", uuid_type, nullable=True),
        sa.Column("assigned_at", timestamp_type, nullable=False),
        sa.Column("action", sa.String(length=16), nullable=True),
        sa.Column("actioned_at", timestamp_type, nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["assignee_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["assigned_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_task_assignments_task_id", "task_assignments", ["task_id"])
    op.create_index("ix_task_assignments_stage_key", "task_assignments", ["stage_key"])
    op.create_index("ix_task_assignments_assignee_id", "task_assignments", ["assignee_id"])

    # --- task_transitions: append-only audit trail ---
    op.create_table(
        "task_transitions",
        sa.Column("id", uuid_type, nullable=False),
        sa.Column("task_id", uuid_type, nullable=False),
        sa.Column("from_stage_key", sa.String(length=64), nullable=True),
        sa.Column("to_stage_key", sa.String(length=64), nullable=True),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("actor_id", uuid_type, nullable=True),
        sa.Column("actor_email", sa.String(length=320), nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("created_at", timestamp_type, nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_task_transitions_task_id", "task_transitions", ["task_id"])
    op.create_index("ix_task_transitions_created_at", "task_transitions", ["created_at"])

    # --- task_evidence: "Evidences for SME" ---
    op.create_table(
        "task_evidence",
        sa.Column("id", uuid_type, nullable=False),
        sa.Column("task_id", uuid_type, nullable=False),
        sa.Column("transition_id", uuid_type, nullable=True),
        sa.Column("uploaded_by", uuid_type, nullable=True),
        sa.Column("file_path", sa.String(length=500), nullable=False),
        sa.Column("original_filename", sa.String(length=255), nullable=False),
        sa.Column("mime_type", sa.String(length=100), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("created_at", timestamp_type, nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["transition_id"], ["task_transitions.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["uploaded_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_task_evidence_task_id", "task_evidence", ["task_id"])

    # --- template_access_grants: which content creator may use which Template ---
    op.create_table(
        "template_access_grants",
        sa.Column("id", uuid_type, nullable=False),
        sa.Column("template_id", sa.String(length=100), nullable=False),
        sa.Column("user_id", uuid_type, nullable=False),
        sa.Column("granted_by", uuid_type, nullable=True),
        sa.Column("granted_at", timestamp_type, nullable=False),
        sa.Column("revoked_at", timestamp_type, nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["granted_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_template_access_grants_template_id", "template_access_grants", ["template_id"])
    op.create_index("ix_template_access_grants_user_id", "template_access_grants", ["user_id"])
    # Partial unique index: the same (template, user) pair may be granted,
    # revoked, and re-granted later - only ever one ACTIVE grant at a time.
    op.create_index(
        "uq_template_access_grants_active",
        "template_access_grants",
        ["template_id", "user_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_template_access_grants_active", table_name="template_access_grants")
    op.drop_index("ix_template_access_grants_user_id", table_name="template_access_grants")
    op.drop_index("ix_template_access_grants_template_id", table_name="template_access_grants")
    op.drop_table("template_access_grants")

    op.drop_index("ix_task_evidence_task_id", table_name="task_evidence")
    op.drop_table("task_evidence")

    op.drop_index("ix_task_transitions_created_at", table_name="task_transitions")
    op.drop_index("ix_task_transitions_task_id", table_name="task_transitions")
    op.drop_table("task_transitions")

    op.drop_index("ix_task_assignments_assignee_id", table_name="task_assignments")
    op.drop_index("ix_task_assignments_stage_key", table_name="task_assignments")
    op.drop_index("ix_task_assignments_task_id", table_name="task_assignments")
    op.drop_table("task_assignments")

    op.drop_index("ix_tasks_owner_id", table_name="tasks")
    op.drop_index("ix_tasks_status", table_name="tasks")
    op.drop_index("ix_tasks_current_stage_key", table_name="tasks")
    op.drop_index("ix_tasks_course_pk", table_name="tasks")
    op.drop_table("tasks")

    op.drop_index("ix_task_types_is_current", table_name="task_types")
    op.drop_index("ix_task_types_slug", table_name="task_types")
    op.drop_table("task_types")

    op.drop_constraint("ck_users_role_valid", "users", type_="check")
    roles_sql = ", ".join(f"'{role}'" for role in ("author", "editor_reviewer", "manager", "admin"))
    op.create_check_constraint(
        "ck_users_role_valid",
        "users",
        f"role IN ({roles_sql})",
    )
