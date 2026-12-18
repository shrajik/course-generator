"use client";

import Link from "next/link";
import { FormEvent, useEffect, useState } from "react";
import { ArrowRight, CheckSquare, Loader2, Plus, RefreshCcw } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { Modal } from "@/components/ui/Modal";
import { AdminAlert, AdminEmpty, AdminStatusBadge } from "@/components/admin/AdminUI";
import { ApiError } from "@/lib/api/client";
import { listCourses, type CourseListItem } from "@/lib/api/courses";
import { createTask, getTaskStats, listTaskTypes, listTasks } from "@/lib/api/tasks";
import { useAuth } from "@/lib/auth/auth-provider";
import type { Task, TaskStats, TaskStatus, TaskType } from "@/lib/types/task";

const STATUS_OPTIONS: { value: "all" | TaskStatus; label: string }[] = [
  { value: "all", label: "All statuses" },
  { value: "ongoing", label: "Ongoing" },
  { value: "overdue", label: "Overdue" },
  { value: "on_hold", label: "On hold" },
  { value: "returned", label: "Returned" },
  { value: "completed", label: "Completed" },
  { value: "cancelled", label: "Cancelled" },
];

function statusTone(status: TaskStatus): "neutral" | "success" | "warning" | "danger" {
  if (status === "completed") return "success";
  if (status === "overdue") return "danger";
  if (status === "on_hold" || status === "returned") return "warning";
  return "neutral";
}

function statusLabel(status: TaskStatus): string {
  return status.replaceAll("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function formatDue(value: string | null): string {
  if (!value) return "No due date";
  const date = new Date(value);
  const overdue = date.getTime() < Date.now();
  const formatted = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(date);
  return overdue ? `${formatted} (past due)` : formatted;
}

const selectClass =
  "h-9 rounded-[8px] border border-line bg-white px-3 text-[12.5px] text-ink outline-none transition-colors focus:border-brand-500";
const inputClass =
  "h-10 w-full rounded-[8px] border border-line bg-white px-3 text-[13px] text-ink outline-none placeholder:text-ink-400 transition-colors focus:border-brand-500";

export default function TasksPage() {
  const { user } = useAuth();
  const [tasks, setTasks] = useState<Task[]>([]);
  const [taskTypes, setTaskTypes] = useState<TaskType[]>([]);
  const [status, setStatus] = useState<"all" | TaskStatus>("all");
  const [assignedToMe, setAssignedToMe] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [createOpen, setCreateOpen] = useState(false);

  const canCreate = user?.role === "author";
  const canSeeStats = user?.role === "manager" || user?.role === "admin" || user?.role === "super_admin";

  const load = () => {
    setLoading(true);
    listTasks({ status: status === "all" ? undefined : status, assigned_to_me: assignedToMe })
      .then((rows) => {
        setTasks(rows);
        setError(null);
      })
      .catch((caught) => setError(caught instanceof ApiError ? caught.message : "Tasks could not be loaded."))
      .finally(() => setLoading(false));
  };

  useEffect(load, [status, assignedToMe]);

  useEffect(() => {
    if (!canCreate) return;
    listTaskTypes()
      .then(setTaskTypes)
      .catch(() => undefined);
  }, [canCreate]);

  const [stats, setStats] = useState<TaskStats | null>(null);

  useEffect(() => {
    if (!canSeeStats) return;
    getTaskStats()
      .then(setStats)
      .catch(() => undefined);
  }, [canSeeStats, tasks]);

  return (
    <div className="creator-page mx-auto w-full max-w-[1120px]">
      <div className="creator-page-heading">
        <div>
          <p className="creator-eyebrow">Workspace</p>
          <h1 className="creator-page-title">Tasks</h1>
          <p className="creator-page-description">
            Content review workflow: create a task, submit it for SME/QA review, and track it through to delivery.
          </p>
        </div>
        {canCreate ? (
          <button type="button" className="creator-primary-button" onClick={() => setCreateOpen(true)}>
            <Plus size={15} /> New Task
          </button>
        ) : null}
      </div>

      {error ? <AdminAlert>{error}</AdminAlert> : null}

      {canSeeStats && stats ? <TaskStatsPanel stats={stats} /> : null}

      <section className="creator-content-panel mt-5">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line px-5 py-4">
          <div className="flex items-center gap-3">
            <select
              value={status}
              onChange={(event) => setStatus(event.target.value as "all" | TaskStatus)}
              className={selectClass}
              aria-label="Filter by status"
            >
              {STATUS_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
            <label className="flex items-center gap-2 text-[12.5px] text-ink-500">
              <input
                type="checkbox"
                checked={assignedToMe}
                onChange={(event) => setAssignedToMe(event.target.checked)}
                className="h-3.5 w-3.5 rounded border-line accent-brand-600"
              />
              Assigned to me
            </label>
          </div>
          <button type="button" onClick={load} aria-label="Refresh" className="text-ink-400 hover:text-ink">
            <RefreshCcw size={15} />
          </button>
        </div>

        {loading ? (
          <div className="creator-loading">
            <Loader2 size={18} className="animate-spin text-brand-600" /> Loading tasks
          </div>
        ) : tasks.length === 0 ? (
          <AdminEmpty>
            <CheckSquare size={24} className="text-brand-300" />
            <span>No tasks match the current filters.</span>
          </AdminEmpty>
        ) : (
          <div className="divide-y divide-line">
            {tasks.map((task) => (
              <TaskRow key={task.id} task={task} />
            ))}
          </div>
        )}
      </section>

      {canCreate ? (
        <CreateTaskModal
          open={createOpen}
          onClose={() => setCreateOpen(false)}
          taskTypes={taskTypes}
          onCreated={() => {
            setCreateOpen(false);
            load();
          }}
        />
      ) : null}
    </div>
  );
}

function TaskStatsPanel({ stats }: { stats: TaskStats }) {
  return (
    <section className="mt-5 grid grid-cols-1 gap-4 sm:grid-cols-3">
      <div className="creator-content-panel p-4">
        <p className="text-[11.5px] font-medium uppercase tracking-wide text-ink-400">Open tasks</p>
        <p className="mt-1 text-[26px] font-semibold text-ink">{stats.total_open}</p>
      </div>
      <div className="creator-content-panel p-4">
        <p className="text-[11.5px] font-medium uppercase tracking-wide text-ink-400">Overdue</p>
        <p className="mt-1 text-[26px] font-semibold text-red-600">{stats.overdue_count}</p>
      </div>
      <div className="creator-content-panel p-4">
        <p className="mb-2 text-[11.5px] font-medium uppercase tracking-wide text-ink-400">By stage</p>
        {stats.by_stage.length === 0 ? (
          <p className="text-[12px] text-ink-400">No open tasks.</p>
        ) : (
          <ul className="flex flex-col gap-1.5">
            {stats.by_stage.map((row) => (
              <li key={`${row.task_type_name}-${row.stage_key}`} className="flex items-center justify-between gap-2 text-[12px]">
                <span className="truncate text-ink-500">
                  {row.task_type_name} &middot; {row.stage_label}
                </span>
                <span className="shrink-0 font-semibold text-ink">{row.count}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
      {stats.by_assignee.length > 0 ? (
        <div className="creator-content-panel p-4 sm:col-span-3">
          <p className="mb-2 text-[11.5px] font-medium uppercase tracking-wide text-ink-400">Workload by assignee</p>
          <div className="flex flex-wrap gap-2">
            {stats.by_assignee.map((row) => (
              <span
                key={row.assignee_id}
                className="rounded-[7px] border border-line px-2.5 py-1 text-[12px] text-ink-600"
              >
                {row.assignee_email ?? row.assignee_id} <span className="font-semibold text-ink">{row.count}</span>
              </span>
            ))}
          </div>
        </div>
      ) : null}
    </section>
  );
}

function TaskRow({ task }: { task: Task }) {
  return (
    <article className="creator-course-row">
      <div className="flex min-w-0 items-start gap-3">
        <span className="creator-list-icon">
          <CheckSquare size={16} />
        </span>
        <div className="min-w-0">
          <h3 className="truncate text-[14px] font-semibold text-ink">{task.title}</h3>
          <p className="mt-1 truncate text-[11.5px] text-ink-400">
            {task.task_type_name} &middot; {task.current_stage.label}
          </p>
        </div>
      </div>
      <div className="flex shrink-0 items-center gap-4">
        <AdminStatusBadge tone={statusTone(task.status)}>{statusLabel(task.status)}</AdminStatusBadge>
        <span className="hidden text-[12px] text-ink-400 sm:block">{formatDue(task.due_at)}</span>
        <Link href={`/tasks/${task.id}`} className="creator-outline-button">
          Open <ArrowRight size={13} />
        </Link>
      </div>
    </article>
  );
}

function CreateTaskModal({
  open,
  onClose,
  taskTypes,
  onCreated,
}: {
  open: boolean;
  onClose: () => void;
  taskTypes: TaskType[];
  onCreated: () => void;
}) {
  const [taskTypeId, setTaskTypeId] = useState("");
  const [title, setTitle] = useState("");
  const [courseId, setCourseId] = useState("");
  const [courses, setCourses] = useState<CourseListItem[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (open && !taskTypeId && taskTypes.length > 0) setTaskTypeId(taskTypes[0].id);
  }, [open, taskTypeId, taskTypes]);

  useEffect(() => {
    if (!open) {
      setTitle("");
      setCourseId("");
      setError(null);
    }
  }, [open]);

  useEffect(() => {
    if (!open) return;
    listCourses()
      .then((response) => setCourses(response.courses))
      .catch(() => undefined);
  }, [open]);

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!taskTypeId || !title.trim()) return;
    setSubmitting(true);
    setError(null);
    try {
      await createTask({
        task_type_id: taskTypeId,
        title: title.trim(),
        course_id: courseId || undefined,
      });
      onCreated();
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "The task could not be created.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={open}
      title="New Task"
      subtitle="Starts in the first stage of the chosen workflow."
      onClose={onClose}
      footer={
        <>
          <Button type="button" variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" form="create-task-form" disabled={submitting || taskTypes.length === 0}>
            {submitting ? <Loader2 size={14} className="animate-spin" /> : null}
            Create Task
          </Button>
        </>
      }
    >
      <form id="create-task-form" onSubmit={submit} className="flex flex-col gap-4">
        {error ? <AdminAlert>{error}</AdminAlert> : null}
        {taskTypes.length === 0 ? (
          <p className="text-[12.5px] text-ink-500">
            No task types exist yet. A Super Admin can create one from the Admin Panel.
          </p>
        ) : (
          <>
            <label className="flex flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
              Workflow
              <select
                value={taskTypeId}
                onChange={(event) => setTaskTypeId(event.target.value)}
                className={selectClass + " h-10 w-full"}
                required
              >
                {taskTypes.map((type) => (
                  <option key={type.id} value={type.id}>
                    {type.name}
                  </option>
                ))}
              </select>
            </label>
            <label className="flex flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
              Title
              <input
                value={title}
                onChange={(event) => setTitle(event.target.value)}
                className={inputClass}
                placeholder="e.g. Review chapter 3 draft"
                required
                maxLength={300}
              />
            </label>
            <label className="flex flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
              Course (optional)
              <select
                value={courseId}
                onChange={(event) => setCourseId(event.target.value)}
                className={selectClass + " h-10 w-full"}
              >
                <option value="">No course</option>
                {courses.map((course) => (
                  <option key={course.course_id} value={course.course_id}>
                    {course.course_title}
                  </option>
                ))}
              </select>
            </label>
          </>
        )}
      </form>
    </Modal>
  );
}
