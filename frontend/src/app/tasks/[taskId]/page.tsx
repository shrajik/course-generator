"use client";

import { useParams, useRouter } from "next/navigation";
import { FormEvent, useEffect, useState } from "react";
import {
  ArrowLeft,
  CheckCircle2,
  Clock3,
  Download,
  Loader2,
  Mail,
  PauseCircle,
  RotateCcw,
  Send,
  Upload,
  UserCheck,
} from "lucide-react";
import { Button } from "@/components/ui/Button";
import { Modal } from "@/components/ui/Modal";
import { AdminAlert, AdminLoading, AdminStatusBadge } from "@/components/admin/AdminUI";
import { ApiError } from "@/lib/api/client";
import {
  actOnTask,
  deliverToClient,
  getTask,
  listUsersByRole,
  submitTask,
  taskEvidenceDownloadUrl,
  uploadTaskEvidence,
} from "@/lib/api/tasks";
import { useAuth } from "@/lib/auth/auth-provider";
import type { ActionKind, AssignableUser, TaskDetail, TaskStatus, TaskTypeStage } from "@/lib/types/task";

function statusTone(status: TaskStatus): "neutral" | "success" | "warning" | "danger" {
  if (status === "completed") return "success";
  if (status === "overdue") return "danger";
  if (status === "on_hold" || status === "returned") return "warning";
  return "neutral";
}

function statusLabel(status: TaskStatus): string {
  return status.replaceAll("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function formatDate(value: string | null): string {
  if (!value) return "-";
  return new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(new Date(value));
}

function formatBytes(size: number): string {
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

const textareaClass =
  "w-full rounded-[8px] border border-line bg-white px-3 py-2 text-[13px] text-ink outline-none placeholder:text-ink-400 transition-colors focus:border-brand-500";

export default function TaskDetailPage() {
  const params = useParams<{ taskId: string }>();
  const router = useRouter();
  const { user } = useAuth();
  const [task, setTask] = useState<TaskDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [submitOpen, setSubmitOpen] = useState(false);
  const [actionOpen, setActionOpen] = useState<ActionKind | null>(null);
  const [deliverOpen, setDeliverOpen] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);

  const load = () => {
    setLoading(true);
    getTask(params.taskId)
      .then((detail) => {
        setTask(detail);
        setError(null);
      })
      .catch((caught) => setError(caught instanceof ApiError ? caught.message : "This task could not be loaded."))
      .finally(() => setLoading(false));
  };

  useEffect(load, [params.taskId]);

  const handleUpload = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    setUploading(true);
    setUploadError(null);
    try {
      await uploadTaskEvidence(params.taskId, file);
      load();
    } catch (caught) {
      setUploadError(caught instanceof ApiError ? caught.message : "The file could not be uploaded.");
    } finally {
      setUploading(false);
    }
  };

  if (loading) return <div className="creator-page mx-auto w-full max-w-[920px]"><AdminLoading label="Loading task" /></div>;
  if (error || !task) {
    return (
      <div className="creator-page mx-auto w-full max-w-[920px]">
        <AdminAlert>{error ?? "Task not found."}</AdminAlert>
      </div>
    );
  }

  const firstStage = task.stages[0];
  const isOwner = user?.id === task.owner_id;
  const canSubmit = isOwner && task.current_stage_key === firstStage?.key && task.status !== "completed" && task.status !== "cancelled";
  const canAct =
    (user?.role === "sme" || user?.role === "qa") &&
    user.role === task.current_stage.responsible_role &&
    task.status !== "completed" &&
    task.status !== "cancelled";
  const canUploadEvidence = canAct;
  const canDeliver = isOwner && task.status === "completed";

  return (
    <div className="creator-page mx-auto w-full max-w-[920px]">
      <button type="button" onClick={() => router.push("/tasks")} className="creator-text-link mb-4">
        <ArrowLeft size={13} /> Back to Tasks
      </button>

      <div className="creator-page-heading">
        <div>
          <p className="creator-eyebrow">{task.task_type_name}</p>
          <h1 className="creator-page-title">{task.title}</h1>
          <p className="creator-page-description">
            Current stage: <strong className="font-semibold text-ink">{task.current_stage.label}</strong>
            {" · "}
            Due {formatDate(task.due_at)}
          </p>
        </div>
        <AdminStatusBadge tone={statusTone(task.status)}>{statusLabel(task.status)}</AdminStatusBadge>
      </div>

      <div className="mt-5 flex flex-wrap gap-2">
        {canSubmit ? (
          <Button type="button" onClick={() => setSubmitOpen(true)}>
            <Send size={14} /> Submit for Review
          </Button>
        ) : null}
        {canAct ? (
          <>
            <Button type="button" onClick={() => setActionOpen("accept")}>
              <CheckCircle2 size={14} /> Accept
            </Button>
            <Button type="button" variant="outline" onClick={() => setActionOpen("return")}>
              <RotateCcw size={14} /> Return
            </Button>
            <Button type="button" variant="outline" onClick={() => setActionOpen("hold")}>
              <PauseCircle size={14} /> Hold
            </Button>
          </>
        ) : null}
        {canUploadEvidence ? (
          <label className="creator-outline-button cursor-pointer">
            {uploading ? <Loader2 size={13} className="animate-spin" /> : <Upload size={13} />}
            Upload evidence
            <input type="file" className="hidden" onChange={handleUpload} disabled={uploading} />
          </label>
        ) : null}
        {canDeliver ? (
          <Button type="button" variant="outline" onClick={() => setDeliverOpen(true)}>
            <Mail size={14} /> Deliver to Client
          </Button>
        ) : null}
      </div>
      {uploadError ? <div className="mt-3"><AdminAlert>{uploadError}</AdminAlert></div> : null}

      <section className="creator-content-panel mt-6">
        <div className="border-b border-line px-5 py-4">
          <h2 className="text-[14px] font-semibold text-ink">Workflow stages</h2>
        </div>
        <ol className="flex flex-wrap gap-2 px-5 py-4">
          {task.stages.map((stage) => {
            const isCurrent = stage.key === task.current_stage_key;
            return (
              <li
                key={stage.key}
                className={`rounded-[8px] border px-3 py-2 text-[12px] ${
                  isCurrent ? "border-brand-500 bg-brand-50 text-brand-700 font-semibold" : "border-line text-ink-500"
                }`}
              >
                {stage.label}
                <span className="ml-1.5 text-[11px] text-ink-400">({stage.responsible_role})</span>
              </li>
            );
          })}
        </ol>
      </section>

      <section className="creator-content-panel mt-5">
        <div className="border-b border-line px-5 py-4">
          <h2 className="text-[14px] font-semibold text-ink">History</h2>
        </div>
        {task.transitions.length === 0 ? (
          <p className="px-5 py-5 text-[12.5px] text-ink-400">No activity yet.</p>
        ) : (
          <ul className="divide-y divide-line">
            {task.transitions.map((transition) => (
              <li key={transition.id} className="flex items-start gap-3 px-5 py-3.5">
                <span className="creator-list-icon mt-0.5">
                  <Clock3 size={14} />
                </span>
                <div className="min-w-0">
                  <p className="text-[13px] text-ink">
                    <span className="font-semibold capitalize">{transition.action}</span>
                    {transition.from_stage_key ? ` from ${transition.from_stage_key}` : ""}
                    {transition.to_stage_key ? ` to ${transition.to_stage_key}` : ""}
                    {transition.actor_email ? ` by ${transition.actor_email}` : ""}
                  </p>
                  {transition.comment ? <p className="mt-1 text-[12.5px] text-ink-500">&ldquo;{transition.comment}&rdquo;</p> : null}
                  <p className="mt-1 text-[11px] text-ink-400">
                    {formatDate(transition.created_at)}
                    {transition.geo_city || transition.geo_country ? (
                      <>
                        {" · "}
                        {[transition.geo_city, transition.geo_country].filter(Boolean).join(", ")} (approximate)
                      </>
                    ) : null}
                    {transition.ip_address ? ` · ${transition.ip_address}` : ""}
                    {transition.device_label ? ` · ${transition.device_label}` : ""}
                  </p>
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>

      {task.evidence.length > 0 ? (
        <section className="creator-content-panel mt-5">
          <div className="border-b border-line px-5 py-4">
            <h2 className="text-[14px] font-semibold text-ink">Evidence</h2>
          </div>
          <ul className="divide-y divide-line">
            {task.evidence.map((item) => (
              <li key={item.id} className="flex items-center justify-between gap-3 px-5 py-3">
                <div className="min-w-0">
                  <p className="truncate text-[13px] text-ink">{item.original_filename}</p>
                  <p className="text-[11px] text-ink-400">{formatBytes(item.size_bytes)} &middot; {formatDate(item.created_at)}</p>
                </div>
                <a
                  href={taskEvidenceDownloadUrl(task.id, item.id)}
                  className="creator-outline-button shrink-0"
                  target="_blank"
                  rel="noreferrer"
                >
                  <Download size={13} /> Download
                </a>
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      <SubmitForReviewModal
        open={submitOpen}
        onClose={() => setSubmitOpen(false)}
        task={task}
        onSubmitted={() => {
          setSubmitOpen(false);
          load();
        }}
      />
      <ActionModal
        action={actionOpen}
        onClose={() => setActionOpen(null)}
        taskId={task.id}
        stage={task.current_stage}
        onDone={() => {
          setActionOpen(null);
          load();
        }}
      />
      <DeliverToClientModal
        open={deliverOpen}
        onClose={() => setDeliverOpen(false)}
        taskId={task.id}
        onDelivered={() => {
          setDeliverOpen(false);
          load();
        }}
      />
    </div>
  );
}

function SubmitForReviewModal({
  open,
  onClose,
  task,
  onSubmitted,
}: {
  open: boolean;
  onClose: () => void;
  task: TaskDetail;
  onSubmitted: () => void;
}) {
  const nextStage = task.stages[task.stages.findIndex((stage) => stage.key === task.current_stage_key) + 1];
  const [users, setUsers] = useState<AssignableUser[]>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [comment, setComment] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open || !nextStage) return;
    setSelected([]);
    setComment("");
    setError(null);
    listUsersByRole(nextStage.responsible_role)
      .then(setUsers)
      .catch(() => setUsers([]));
  }, [open, nextStage]);

  if (!nextStage) return null;

  const toggle = (id: string) => {
    setSelected((current) =>
      nextStage.allow_multiple_assignees
        ? current.includes(id)
          ? current.filter((value) => value !== id)
          : [...current, id]
        : [id],
    );
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (selected.length === 0) return;
    setSubmitting(true);
    setError(null);
    try {
      await submitTask(task.id, { assignee_ids: selected, comment: comment.trim() || undefined });
      onSubmitted();
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "The task could not be submitted.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={open}
      title="Submit for Review"
      subtitle={`Send this task to ${nextStage.label}.`}
      onClose={onClose}
      footer={
        <>
          <Button type="button" variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" form="submit-review-form" disabled={submitting || selected.length === 0}>
            {submitting ? <Loader2 size={14} className="animate-spin" /> : null}
            Submit
          </Button>
        </>
      }
    >
      <form id="submit-review-form" onSubmit={submit} className="flex flex-col gap-4">
        {error ? <AdminAlert>{error}</AdminAlert> : null}
        <div>
          <p className="mb-1.5 text-[12.5px] font-medium text-ink-500">
            Assignee{nextStage.allow_multiple_assignees ? "s" : ""} ({nextStage.responsible_role})
          </p>
          {users.length === 0 ? (
            <p className="text-[12.5px] text-ink-400">No {nextStage.responsible_role} users exist yet.</p>
          ) : (
            <ul className="flex flex-col gap-1.5 rounded-[8px] border border-line p-2">
              {users.map((person) => (
                <li key={person.id}>
                  <label className="flex items-center gap-2 rounded-[6px] px-2 py-1.5 text-[12.5px] text-ink hover:bg-canvas">
                    <input
                      type={nextStage.allow_multiple_assignees ? "checkbox" : "radio"}
                      name="assignee"
                      checked={selected.includes(person.id)}
                      onChange={() => toggle(person.id)}
                      className="accent-brand-600"
                    />
                    {person.email}
                  </label>
                </li>
              ))}
            </ul>
          )}
        </div>
        <label className="flex flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
          Note (optional)
          <textarea value={comment} onChange={(event) => setComment(event.target.value)} className={textareaClass} rows={2} />
        </label>
      </form>
    </Modal>
  );
}

const ACTION_LABELS: Record<ActionKind, string> = { accept: "Accept", return: "Return", hold: "Hold" };
const ACTION_ICONS: Record<ActionKind, typeof CheckCircle2> = { accept: CheckCircle2, return: RotateCcw, hold: PauseCircle };

function ActionModal({
  action,
  onClose,
  taskId,
  stage,
  onDone,
}: {
  action: ActionKind | null;
  onClose: () => void;
  taskId: string;
  stage: TaskTypeStage;
  onDone: () => void;
}) {
  const [comment, setComment] = useState("");
  const [acknowledged, setAcknowledged] = useState<Set<string>>(new Set());
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setComment("");
    setAcknowledged(new Set());
    setError(null);
  }, [action]);

  if (!action) return null;
  const requiresComment = action !== "accept";
  const Icon = ACTION_ICONS[action];
  const criteria = action === "accept" ? stage.acceptance_criteria : [];
  const allAcknowledged = criteria.every((item) => acknowledged.has(item));

  const toggleCriterion = (item: string) => {
    setAcknowledged((current) => {
      const next = new Set(current);
      if (next.has(item)) next.delete(item);
      else next.add(item);
      return next;
    });
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (requiresComment && !comment.trim()) {
      setError("A reason is required to return or hold a task.");
      return;
    }
    if (criteria.length > 0 && !allAcknowledged) {
      setError("Every acceptance criterion must be checked before accepting.");
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      await actOnTask(taskId, {
        action,
        comment: comment.trim() || undefined,
        acknowledged_criteria: criteria.length > 0 ? Array.from(acknowledged) : undefined,
      });
      onDone();
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "This action could not be completed.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={Boolean(action)}
      title={`${ACTION_LABELS[action]} this stage`}
      onClose={onClose}
      footer={
        <>
          <Button type="button" variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button
            type="submit"
            form="task-action-form"
            disabled={submitting || (criteria.length > 0 && !allAcknowledged)}
          >
            {submitting ? <Loader2 size={14} className="animate-spin" /> : <Icon size={14} />}
            {ACTION_LABELS[action]}
          </Button>
        </>
      }
    >
      <form id="task-action-form" onSubmit={submit} className="flex flex-col gap-4">
        {error ? <AdminAlert>{error}</AdminAlert> : null}
        {criteria.length > 0 ? (
          <div>
            <p className="mb-1.5 text-[12.5px] font-medium text-ink-500">Acceptance criteria</p>
            <ul className="flex flex-col gap-1.5 rounded-[8px] border border-line p-2">
              {criteria.map((item) => (
                <li key={item}>
                  <label className="flex items-start gap-2 rounded-[6px] px-2 py-1.5 text-[12.5px] text-ink hover:bg-canvas">
                    <input
                      type="checkbox"
                      checked={acknowledged.has(item)}
                      onChange={() => toggleCriterion(item)}
                      className="mt-0.5 accent-brand-600"
                    />
                    {item}
                  </label>
                </li>
              ))}
            </ul>
          </div>
        ) : null}
        <label className="flex flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
          {requiresComment ? "Reason (required)" : "Comment (optional)"}
          <textarea value={comment} onChange={(event) => setComment(event.target.value)} className={textareaClass} rows={3} autoFocus />
        </label>
      </form>
    </Modal>
  );
}

function DeliverToClientModal({
  open,
  onClose,
  taskId,
  onDelivered,
}: {
  open: boolean;
  onClose: () => void;
  taskId: string;
  onDelivered: () => void;
}) {
  const [clientEmail, setClientEmail] = useState("");
  const [note, setNote] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) {
      setClientEmail("");
      setNote("");
      setError(null);
    }
  }, [open]);

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!clientEmail.trim()) return;
    setSubmitting(true);
    setError(null);
    try {
      await deliverToClient(taskId, { client_email: clientEmail.trim(), note: note.trim() || undefined });
      onDelivered();
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "Delivery could not be sent.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={open}
      title="Deliver to Client"
      subtitle="Sends an email with the deliverable - no client login required."
      onClose={onClose}
      footer={
        <>
          <Button type="button" variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" form="deliver-client-form" disabled={submitting || !clientEmail.trim()}>
            {submitting ? <Loader2 size={14} className="animate-spin" /> : <UserCheck size={14} />}
            Send
          </Button>
        </>
      }
    >
      <form id="deliver-client-form" onSubmit={submit} className="flex flex-col gap-4">
        {error ? <AdminAlert>{error}</AdminAlert> : null}
        <label className="flex flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
          Client email
          <input
            type="email"
            value={clientEmail}
            onChange={(event) => setClientEmail(event.target.value)}
            className="h-10 w-full rounded-[8px] border border-line bg-white px-3 text-[13px] text-ink outline-none focus:border-brand-500"
            required
          />
        </label>
        <label className="flex flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
          Note (optional)
          <textarea value={note} onChange={(event) => setNote(event.target.value)} className={textareaClass} rows={2} />
        </label>
      </form>
    </Modal>
  );
}
