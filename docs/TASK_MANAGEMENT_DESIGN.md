# Task Management System — Research & Design

Status: **research only, nothing implemented yet.** This document maps the
handwritten workflow notes (`Task management.txt` screenshot) onto this
codebase's real, existing infrastructure, and proposes a concrete schema +
API + workflow design so implementation can start directly from here.

## 1. What already exists that this feature should reuse

A full audit of the backend before designing anything new, because most of
the hard parts already exist in a different shape:

| Need from the notes | Existing building block | File |
|---|---|---|
| Roles (`super admin`, `admin`, `PC`, `content creator`, `SME`, `QA`) | `Role` enum + `ROLE_PERMISSIONS` + `has_permission()` | `app/core/roles.py` |
| Role-gated endpoints | `require_roles(*allowed: Role)` dependency | `app/api/dependencies.py` |
| "Admin can create templates" | `Template` model (versioned, `created_by`, `is_current`) | `app/db/models.py` |
| A review state machine (draft → verify → accept/return) | `Course.review_status` (`draft/in_review/changes_requested/approved`), `submit-for-review`/`approve`/`request-changes` endpoints | `app/db/models.py`, `app/api/courses.py` |
| "Email and dashboard notification" | `NotificationService` — per-user JSON inbox + optional SMTP email, already has `review_requested`/`course_approved`/`changes_requested` kinds | `app/services/notification_service.py` |
| "Task Tracker" (append-only action history) | `CourseActivity` — exactly this pattern already, one row per action, `user_id`/`user_email` snapshot, `action`, `message`, `created_at` | `app/db/models.py` |
| A periodic background job (for overdue sweeps) | `asyncio.create_task(refresh_templates_periodically(...))` / `KbWorker.run_forever(stop_event)` started in `lifespan()` | `app/main.py` |
| File uploads (for SME evidence) | `UploadFile` + `data/` directory convention (`data/sources`, `data/notifications`) | `app/api/course_templates.py`, `app/core/config.py` |
| DB migrations | Alembic, one file per change under `alembic/versions/` | `alembic/versions/` |

**Key insight:** `app/core/roles.py`'s own docstring already says *"this
codebase has no draft/review-queue content model to attach fine-grained
content permissions to, so wiring `has_permission()` into specific endpoints
is left for when those features land."* This Task Management feature **is**
that missing feature — it is not a bolt-on, it is the thing this file was
already waiting for.

Existing `Role` → notes' org chart mapping:

| Notes' role | Maps to existing `Role` | Fit |
|---|---|---|
| Admin / super admin | `ADMIN` (+ a new `SUPER_ADMIN` above it) | `ADMIN` already has `MANAGE_USERS_AND_ROLES`, `MANAGE_TEMPLATES_AND_KNOWLEDGE_BASE` |
| Project Coordinator (view-only) | `MANAGER` | `MANAGER`'s existing permissions (`VIEW_PROJECTS_AND_REPORTS`, `VIEW_PUBLISHED_CONTENT`, `COMMENT_FOR_COORDINATION`) are *already* a PC, just not named one |
| Content creator | `AUTHOR` | `AUTHOR`'s existing permissions (`CREATE_CONTENT`, `EDIT_OWN_DRAFT`, `EXPORT_OWN_DRAFT`) are *already* a content creator |
| SME | **new**: `SME` | No existing equivalent — SME and QA are two distinct review stages, not one generic reviewer |
| QA | **new**: `QA` | Same reasoning |
| Client (optional) | **new**: `CLIENT` (may not even need a login — see §7) | — |

So the only net-new `Role` enum members needed are `SUPER_ADMIN`, `SME`,
`QA`, and optionally `CLIENT`. `AUTHOR`, `MANAGER`, `ADMIN` keep their
existing values and gain their new permission sets for this feature.

## 2. The workflow, restated precisely

From the notes, the actual task lifecycle is:

```
Admin creates a Template, grants it to a specific Content Creator
        |
        v
Content Creator: create -> update -> verify (submit)
        |
        v
Content Creator "exports" the work and sends it to one or more SMEs
        |
        v
SME stage: Accept / Return / Hold
   - Return or Hold -> back to Content Creator (email + dashboard notification,
     with a reason/comment)
   - Accept -> AUTO-advances to QA (no manual hand-off step)
        |
        v
QA stage: verify and validate -> Accept / Return / Hold
   - Return or Hold -> back to Content Creator
   - Accept -> back to Content Creator, now ready for client
        |
        v
Content Creator takes the approved deliverable to the Client
```

Every box in this chain is a **stage**, every stage has **one responsible
role**, and every transition between stages is an **action** (`accept`,
`return`, `hold`, `submit`) that gets logged and triggers a notification.
This is a generic enough shape that it should not be hard-coded per
task — it should be *data*, because the notes explicitly ask for that:

> "Task Master Table → only super admin can add. Store Type of task. The
> owner of the task assigning a Role."

That sentence is describing a **workflow template**: a `TaskType` is a
named, versioned definition of an ordered list of stages, each stage naming
the platform `Role` responsible for it, and optionally a default SLA
(turnaround time) per stage. A `Task` is one running instance of a
`TaskType` against one piece of work (a course, most likely, given this
codebase, but kept generic). This mirrors `Template`/`Course`'s own existing
relationship almost exactly (`Template` = reusable definition,
`CourseTemplateDocument`/`Course` = an instance of it) — same pattern,
applied to workflow instead of content.

## 3. Database schema

All new tables, Alembic-migration style, following this codebase's existing
conventions (`UUID` PKs via `uuid.uuid4`, `DateTime(timezone=True)`,
`ON DELETE` behaviour chosen per column, `JSONB` for flexible/rarely-queried
payloads, an append-only activity-log table mirroring `CourseActivity`).

### 3.1 `task_types` (the "Task Master Table")

```
id                  UUID PK
slug                VARCHAR(80) UNIQUE NOT NULL   -- "course_review", "sme_qa_pipeline"
name                VARCHAR(200) NOT NULL          -- "Course Content Review"
description         TEXT DEFAULT ''
version             INTEGER NOT NULL DEFAULT 1     -- same versioning pattern as Template
is_current          BOOLEAN NOT NULL DEFAULT TRUE
is_active           BOOLEAN NOT NULL DEFAULT TRUE  -- super admin can retire a type
stages_json         JSONB NOT NULL                 -- ordered list, see below
created_by          UUID FK -> users.id (SET NULL) -- must be SUPER_ADMIN at creation time
created_at          TIMESTAMPTZ NOT NULL
updated_at          TIMESTAMPTZ NOT NULL

UNIQUE (slug, version)
```

`stages_json` shape (validated by a Pydantic schema, not raw dict access —
same discipline `Template.template_json` already follows):

```json
[
  {"key": "content_creation", "label": "Create / update content", "responsible_role": "author",
   "sla_hours": 48, "allow_multiple_assignees": false, "require_all_assignees": false},
  {"key": "sme_review", "label": "SME verification", "responsible_role": "sme",
   "sla_hours": 24, "allow_multiple_assignees": true, "require_all_assignees": false},
  {"key": "qa_review", "label": "QA validation", "responsible_role": "qa",
   "sla_hours": 24, "allow_multiple_assignees": false, "require_all_assignees": false},
  {"key": "client_handoff", "label": "Deliver to client", "responsible_role": "author",
   "sla_hours": null, "allow_multiple_assignees": false, "require_all_assignees": false}
]
```

- `allow_multiple_assignees` / `require_all_assignees` directly encode "can
  select multiple SME" from the notes, with the open question in §8 about
  whether ANY one SME accepting is enough, or ALL must accept, made an
  explicit per-stage, per-task-type setting rather than a hard-coded rule.
- `ADMIN` or `SUPER_ADMIN` may create a new `task_types` row or a new
  version of one (revised from an earlier, stricter SUPER_ADMIN-only rule:
  the client confirmed role changes stay SUPER_ADMIN-only, but task-type
  authoring is ordinary ADMIN work, matching the same tier that already
  manages template access grants).

### 3.2 `tasks` (the "Task Tracker" — one running instance)

```
id                  UUID PK
task_type_id        UUID FK -> task_types.id (RESTRICT)
course_pk           UUID FK -> courses.id (CASCADE), NULLABLE  -- generic: a task need not be course-bound
title               VARCHAR(300) NOT NULL
current_stage_key   VARCHAR(64) NOT NULL          -- indexes into task_type.stages_json
status              VARCHAR(32) NOT NULL DEFAULT 'ongoing'
                    -- 'ongoing' | 'overdue' | 'on_hold' | 'returned' | 'completed' | 'cancelled'
owner_id            UUID FK -> users.id (SET NULL) -- the content creator who owns the overall task
template_id         VARCHAR(100), NULLABLE         -- which Template this task is producing content for
due_at              TIMESTAMPTZ, NULLABLE           -- computed from the current stage's sla_hours
                                                     -- when it was entered; NULL = no deadline
created_at          TIMESTAMPTZ NOT NULL
updated_at          TIMESTAMPTZ NOT NULL
completed_at        TIMESTAMPTZ, NULLABLE

INDEX (status), INDEX (owner_id), INDEX (current_stage_key)
```

`status` is a small, closed state machine kept in its own column (exactly
`Course.review_status`'s own pattern) rather than derived only from
`due_at`, because `on_hold`/`returned`/`cancelled` are not time-based.
`overdue` IS time-derived (`due_at < now() AND status == 'ongoing'`) — see
§5 for how that gets set without polling on every read.

### 3.3 `task_assignments` (who is responsible for the CURRENT stage, right now)

```
id                  UUID PK
task_id             UUID FK -> tasks.id (CASCADE)
stage_key           VARCHAR(64) NOT NULL
assignee_id         UUID FK -> users.id (CASCADE)
assigned_by         UUID FK -> users.id (SET NULL)
assigned_at         TIMESTAMPTZ NOT NULL
action              VARCHAR(16), NULLABLE          -- 'accept' | 'return' | 'hold', NULL = pending
actioned_at         TIMESTAMPTZ, NULLABLE
comment             TEXT, NULLABLE

INDEX (task_id, stage_key), INDEX (assignee_id)
```

One row per (task, stage, assignee) — this is what makes "can select
multiple SME" work: a stage with 3 SMEs selected gets 3 rows, each tracked
independently, and `task_types.stages_json[].require_all_assignees`
decides whether the stage only advances once every row has `action =
'accept'`, or as soon as the first one does.

### 3.4 `task_transitions` (the audit trail — "Task Tracker" in the literal sense)

Append-only, same philosophy as `CourseActivity` (denormalised actor email
so the log still reads correctly after a user is deleted):

```
id                  UUID PK
task_id             UUID FK -> tasks.id (CASCADE)
from_stage_key      VARCHAR(64), NULLABLE
to_stage_key        VARCHAR(64), NULLABLE
action              VARCHAR(32) NOT NULL   -- 'created'|'submitted'|'accepted'|'returned'|'held'|'completed'|'cancelled'
actor_id            UUID FK -> users.id (SET NULL), NULLABLE
actor_email         VARCHAR(320), NULLABLE
comment             TEXT, NULLABLE
created_at          TIMESTAMPTZ NOT NULL, INDEXED
```

### 3.5 `task_evidence` ("Evidences for SME")

```
id                  UUID PK
task_id             UUID FK -> tasks.id (CASCADE)
transition_id       UUID FK -> task_transitions.id (SET NULL), NULLABLE  -- which action this evidence supports
uploaded_by         UUID FK -> users.id (SET NULL)
file_path           VARCHAR(500) NOT NULL   -- data/task_evidence/<task_id>/<uuid>_<filename>, same convention as data/sources
original_filename   VARCHAR(255) NOT NULL
mime_type           VARCHAR(100) NOT NULL
size_bytes          INTEGER NOT NULL
created_at          TIMESTAMPTZ NOT NULL

INDEX (task_id)
```

### 3.6 `template_access_grants` ("admin ... give access to particular content creator")

```
id                  UUID PK
template_id         VARCHAR(100) NOT NULL  -- Template.template_id (the versioned slug)
user_id             UUID FK -> users.id (CASCADE)   -- the content creator granted access
granted_by          UUID FK -> users.id (SET NULL)
granted_at          TIMESTAMPTZ NOT NULL
revoked_at          TIMESTAMPTZ, NULLABLE

UNIQUE (template_id, user_id) WHERE revoked_at IS NULL
```

### 3.7 `Role` enum additions (`app/core/roles.py`)

```python
class Role(str, Enum):
    AUTHOR = "author"            # unchanged - content creator
    EDITOR_REVIEWER = "editor_reviewer"  # unchanged, kept for whatever already uses it
    MANAGER = "manager"          # unchanged - this IS the Project Coordinator
    ADMIN = "admin"              # unchanged
    SUPER_ADMIN = "super_admin"  # NEW
    SME = "sme"                  # NEW
    QA = "qa"                    # NEW
    CLIENT = "client"            # NEW, optional - see §7
```

New permissions to add to `Permission`/`ROLE_PERMISSIONS` (illustrative,
final list to be confirmed at implementation time):

```python
MANAGE_TASK_TYPES = "manage_task_types"          # SUPER_ADMIN only
GRANT_TEMPLATE_ACCESS = "grant_template_access"  # ADMIN
CREATE_TASK = "create_task"                      # AUTHOR
SUBMIT_TASK_FOR_REVIEW = "submit_task_for_review"  # AUTHOR
REVIEW_AS_SME = "review_as_sme"                  # SME
REVIEW_AS_QA = "review_as_qa"                    # QA
VIEW_TASK_DASHBOARD = "view_task_dashboard"      # MANAGER (PC), ADMIN, SUPER_ADMIN
```

## 4. API surface (new router: `app/api/tasks.py`)

Following this codebase's existing router-per-domain convention and the
`require_roles(...)` dependency pattern already used throughout:

| Method & path | Role(s) | Purpose |
|---|---|---|
| `POST /task-types` | `ADMIN`, `SUPER_ADMIN` | Create/version a Task Master Table row |
| `GET /task-types` | any authenticated | List active task types |
| `POST /templates/{template_id}/grants` | `ADMIN` | Grant a content creator access to a template |
| `DELETE /templates/{template_id}/grants/{user_id}` | `ADMIN` | Revoke |
| `POST /tasks` | `AUTHOR` | Create a task from a task type + template |
| `PATCH /tasks/{task_id}` | `AUTHOR` (owner only) | Update content (stage `content_creation`) |
| `POST /tasks/{task_id}/submit` | `AUTHOR` (owner only) | "Verify" — advance out of `content_creation`, select assignee(s) for the next stage |
| `POST /tasks/{task_id}/action` | whoever is the current stage's assignee | Body: `{"action": "accept"\|"return"\|"hold", "comment": "..."}` |
| `POST /tasks/{task_id}/evidence` | current stage's assignee | Multipart file upload |
| `GET /tasks/{task_id}` | assignees, owner, `MANAGER`, `ADMIN`, `SUPER_ADMIN` | Full detail incl. transitions + evidence |
| `GET /tasks` | role-scoped | `?status=`, `?assigned_to_me=true`, `?overdue=true` — this is the Admin Dashboard's data source |
| `POST /tasks/{task_id}/deliver-to-client` | `AUTHOR` (owner only) | Final stage close-out |

`POST /tasks/{task_id}/action` is the single endpoint that implements
Accept/Return/Hold for every stage — one code path, not one per role, since
the stage definition (from `task_types.stages_json`) already says who is
allowed to act and what happens next (auto-advance to the next stage on
`accept`, bounce back to the owner on `return`/`hold`).

## 5. Deadline / overdue / notification wiring

- `Task.due_at` is set the moment a stage becomes current:
  `due_at = now() + stage.sla_hours` (NULL if the stage has no SLA).
- Reading `status == 'overdue'` does **not** require a background job by
  itself — any list/detail endpoint can compute "is this one overdue?" as
  `due_at is not None and due_at < now() and status == 'ongoing'` at query
  time, exactly like `Course.review_status` is read directly today.
- A background job **is** needed for the *notification* (someone must be
  told it went overdue, not just see it next time they happen to look) —
  add `TaskOverdueWorker.run_forever(stop_event)` and start it from
  `lifespan()` in `app/main.py`, the exact same way `KbWorker` and
  `refresh_templates_periodically` already start. It runs every few
  minutes, finds tasks that just crossed `due_at`, flips `status` to
  `'overdue'`, and calls `NotificationService` once per task.
- `NotificationService`'s `NotificationKind` literal gets new values:
  `task_assigned`, `task_returned`, `task_held`, `task_overdue`,
  `task_accepted`, `task_completed` — added the same way
  `review_requested`/`course_approved`/`changes_requested` already exist.
  No new notification *infrastructure* is needed, only new kinds and the
  call sites that fire them (inside the `/tasks/{task_id}/action` and
  `/submit` handlers, and inside `TaskOverdueWorker`).

## 6. Admin Dashboard (view layer, no new backend concept)

Everything the dashboard needs is already queryable from `tasks` +
`task_assignments` + `task_transitions`:

- **Ongoing**: `status = 'ongoing'`
- **Overdue**: `status = 'overdue'`
- **By stage**: `GROUP BY current_stage_key`
- **By assignee workload**: join `task_assignments WHERE action IS NULL`
- **Per-task timeline**: `task_transitions WHERE task_id = ... ORDER BY created_at`

`MANAGER` (Project Coordinator) gets `GET /tasks` with no further filter
needed beyond their existing `VIEW_PROJECTS_AND_REPORTS` permission — "out
of system only on view access" maps directly to this role getting read
endpoints only, never `POST /tasks/{id}/action`.

## 7. Open questions to confirm before implementation

1. **Multiple SMEs — ANY accepts, or ALL must accept?** Modelled as a
   per-task-type, per-stage flag (`require_all_assignees`) in §3.1 so it
   doesn't have to be decided once globally, but a sensible **default**
   needs picking. Recommendation: default `false` (first SME to accept
   closes the stage) since the notes read as "pick whichever SMEs are
   available," not "every one of them must sign off" — but confirm.
2. **Is a `Task` always tied to a `Course`**, or can it stand alone (e.g. a
   task type with no `course_pk` at all, just a title + deliverable)? The
   schema above makes `course_pk` nullable to support both; confirm which
   is the actual first use case.
3. **Does the Client need a login at all?** The notes only say "take it to
   client," not "client logs in and acts." Recommendation: **no `CLIENT`
   role/portal in v1** — "deliver to client" is just a terminal task status
   plus an email with the exported deliverable attached, reusing the
   existing `Mailer`. Add a real client portal later only if asked for.
4. **What does "export" mean concretely** — a PDF/DOCX of the course (this
   codebase already has `pptx_service.py`/PDF export), or something else
   per task type? Affects whether `/tasks/{id}/submit` needs to trigger an
   existing export pipeline.
5. **SLA hours per stage** — real numbers to default `task_types.stages_json`
   to, per task type.

## 8. Suggested implementation order (once design is confirmed)

1. Migration + models: `task_types`, `tasks`, `task_assignments`,
   `task_transitions`, `task_evidence`, `template_access_grants`; extend
   `Role`/`Permission`.
2. `app/schemas/task.py`: Pydantic schemas (`TaskTypeStage`, `TaskType`,
   `Task`, `TaskAssignment`, `TaskAction` request body, etc.) — validated,
   never raw-dict `stages_json` access, matching `Template.template_json`'s
   own discipline.
3. `app/services/task_service.py`: the state machine itself — creating a
   task, submitting, the single `apply_action()` that implements
   Accept/Return/Hold and stage auto-advance, wired to
   `NotificationService`.
4. `app/api/tasks.py`: the router from §4, using `require_roles(...)`.
5. `TaskOverdueWorker` + its `lifespan()` wiring.
6. Frontend: a Task dashboard view (reuse whatever table/list component the
   existing admin review queue in `app/admin` already uses) plus a
   task-detail page with the Accept/Return/Hold actions and evidence
   upload.
7. Tests, following this codebase's own established bar: full `pytest`
   suite green, plus a dedicated `tests/test_task_service.py` covering the
   state machine (every stage transition, multi-assignee accept policies,
   overdue flagging) before any frontend work starts.
