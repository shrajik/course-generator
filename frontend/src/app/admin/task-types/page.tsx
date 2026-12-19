"use client";

import { FormEvent, useEffect, useState } from "react";
import { Loader2, Plus, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { Modal } from "@/components/ui/Modal";
import {
  AdminAlert,
  AdminEmpty,
  AdminLoading,
  AdminPageHeader,
  AdminPanel,
  AdminStatusBadge,
} from "@/components/admin/AdminUI";
import { ApiError } from "@/lib/api/client";
import { createTaskType, listTaskTypes } from "@/lib/api/tasks";
import { useAuth } from "@/lib/auth/auth-provider";
import type { Role } from "@/lib/types/auth";
import type { TaskType, TaskTypeStage } from "@/lib/types/task";

const REVIEW_ROLES: Role[] = ["author", "sme", "qa", "manager", "editor_reviewer"];

function emptyStage(): TaskTypeStage {
  return {
    key: "",
    label: "",
    responsible_role: "author",
    sla_hours: null,
    allow_multiple_assignees: false,
    require_all_assignees: false,
    acceptance_criteria: [],
  };
}

const inputClass =
  "h-9 w-full rounded-[8px] border border-line bg-white px-2.5 text-[12.5px] text-ink outline-none placeholder:text-ink-400 transition-colors focus:border-brand-500";
const selectClass = inputClass;

export default function TaskTypesAdminPage() {
  const { user } = useAuth();
  const [taskTypes, setTaskTypes] = useState<TaskType[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [createOpen, setCreateOpen] = useState(false);

  const canCreate = user?.role === "admin" || user?.role === "super_admin";

  const load = () => {
    setLoading(true);
    listTaskTypes()
      .then((rows) => {
        setTaskTypes(rows);
        setError(null);
      })
      .catch((caught) => setError(caught instanceof ApiError ? caught.message : "Task types could not be loaded."))
      .finally(() => setLoading(false));
  };

  useEffect(load, []);

  return (
    <div className="mx-auto flex w-full max-w-[1120px] flex-col gap-5">
      <AdminPageHeader
        eyebrow="Task Management"
        title="Task Types"
        description="Workflow templates: an ordered list of stages, each with its own responsible role and SLA."
      />

      {error ? <AdminAlert>{error}</AdminAlert> : null}

      {canCreate ? (
        <div>
          <Button type="button" onClick={() => setCreateOpen(true)}>
            <Plus size={15} /> New Task Type
          </Button>
        </div>
      ) : (
        <p className="text-[12.5px] text-ink-500">Only an Admin or Super Admin can create or version a task type.</p>
      )}

      <AdminPanel>
        {loading ? (
          <AdminLoading label="Loading task types" />
        ) : taskTypes.length === 0 ? (
          <AdminEmpty>No task types exist yet.</AdminEmpty>
        ) : (
          <div className="divide-y divide-line">
            {taskTypes.map((type) => (
              <div key={type.id} className="px-5 py-4">
                <div className="flex items-center justify-between gap-3">
                  <div>
                    <h3 className="text-[14px] font-semibold text-ink">{type.name}</h3>
                    <p className="mt-0.5 font-mono text-[11px] text-ink-400">
                      {type.slug} &middot; v{type.version}
                    </p>
                  </div>
                  <AdminStatusBadge tone={type.is_active ? "success" : "neutral"}>
                    {type.is_active ? "Active" : "Inactive"}
                  </AdminStatusBadge>
                </div>
                <ol className="mt-3 flex flex-wrap gap-2">
                  {type.stages.map((stage, index) => (
                    <li key={stage.key} className="rounded-[7px] border border-line px-2.5 py-1.5 text-[11.5px] text-ink-500">
                      {index + 1}. {stage.label}{" "}
                      <span className="text-ink-400">
                        ({stage.responsible_role}
                        {stage.sla_hours ? `, ${stage.sla_hours}h SLA` : ""}
                        {stage.acceptance_criteria.length > 0
                          ? `, ${stage.acceptance_criteria.length} criteria`
                          : ""}
                        )
                      </span>
                    </li>
                  ))}
                </ol>
              </div>
            ))}
          </div>
        )}
      </AdminPanel>

      {canCreate ? (
        <CreateTaskTypeModal
          open={createOpen}
          onClose={() => setCreateOpen(false)}
          onCreated={() => {
            setCreateOpen(false);
            load();
          }}
        />
      ) : null}
    </div>
  );
}

function CreateTaskTypeModal({
  open,
  onClose,
  onCreated,
}: {
  open: boolean;
  onClose: () => void;
  onCreated: () => void;
}) {
  const [slug, setSlug] = useState("");
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [stages, setStages] = useState<TaskTypeStage[]>([emptyStage()]);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) {
      setSlug("");
      setName("");
      setDescription("");
      setStages([emptyStage()]);
      setError(null);
    }
  }, [open]);

  const updateStage = (index: number, patch: Partial<TaskTypeStage>) => {
    setStages((current) => current.map((stage, i) => (i === index ? { ...stage, ...patch } : stage)));
  };

  const removeStage = (index: number) => {
    setStages((current) => current.filter((_, i) => i !== index));
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!slug.trim() || !name.trim() || stages.length === 0) return;
    if (stages.some((stage) => !stage.key.trim() || !stage.label.trim())) {
      setError("Every stage needs a key and a label.");
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      await createTaskType({
        slug: slug.trim(),
        name: name.trim(),
        description: description.trim() || undefined,
        stages,
      });
      onCreated();
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "The task type could not be created.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={open}
      title="New Task Type"
      subtitle="Define the ordered stages a task of this type moves through."
      onClose={onClose}
      width="max-w-3xl"
      footer={
        <>
          <Button type="button" variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" form="create-task-type-form" disabled={submitting}>
            {submitting ? <Loader2 size={14} className="animate-spin" /> : null}
            Create
          </Button>
        </>
      }
    >
      <form id="create-task-type-form" onSubmit={submit} className="flex flex-col gap-4">
        {error ? <AdminAlert>{error}</AdminAlert> : null}
        <div className="grid grid-cols-2 gap-3">
          <label className="flex flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
            Slug
            <input value={slug} onChange={(event) => setSlug(event.target.value)} className={inputClass} placeholder="course_review_pipeline" required />
          </label>
          <label className="flex flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
            Name
            <input value={name} onChange={(event) => setName(event.target.value)} className={inputClass} placeholder="Course Review Pipeline" required />
          </label>
        </div>
        <label className="flex flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
          Description (optional)
          <input value={description} onChange={(event) => setDescription(event.target.value)} className={inputClass} />
        </label>

        <div>
          <div className="mb-2 flex items-center justify-between">
            <p className="text-[12.5px] font-medium text-ink-500">Stages (in order)</p>
            <Button type="button" variant="outline" size="sm" onClick={() => setStages((current) => [...current, emptyStage()])}>
              <Plus size={12} /> Add stage
            </Button>
          </div>
          <div className="flex flex-col gap-2">
            {stages.map((stage, index) => (
              <div key={index} className="rounded-[8px] border border-line p-3">
                <div className="grid grid-cols-[1fr_1fr_120px_90px_auto] items-end gap-2">
                  <label className="flex flex-col gap-1 text-[11px] text-ink-400">
                    Key
                    <input
                      value={stage.key}
                      onChange={(event) => updateStage(index, { key: event.target.value })}
                      className={inputClass}
                      placeholder="content_creation"
                      required
                    />
                  </label>
                  <label className="flex flex-col gap-1 text-[11px] text-ink-400">
                    Label
                    <input
                      value={stage.label}
                      onChange={(event) => updateStage(index, { label: event.target.value })}
                      className={inputClass}
                      placeholder="Content Creation"
                      required
                    />
                  </label>
                  <label className="flex flex-col gap-1 text-[11px] text-ink-400">
                    Role
                    <select
                      value={stage.responsible_role}
                      onChange={(event) => updateStage(index, { responsible_role: event.target.value as Role })}
                      className={selectClass}
                    >
                      {REVIEW_ROLES.map((role) => (
                        <option key={role} value={role}>
                          {role}
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="flex flex-col gap-1 text-[11px] text-ink-400">
                    SLA (h)
                    <input
                      type="number"
                      min={0}
                      value={stage.sla_hours ?? ""}
                      onChange={(event) =>
                        updateStage(index, { sla_hours: event.target.value ? Number(event.target.value) : null })
                      }
                      className={inputClass}
                    />
                  </label>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    onClick={() => removeStage(index)}
                    disabled={stages.length === 1}
                    aria-label="Remove stage"
                  >
                    <Trash2 size={14} />
                  </Button>
                </div>
                <label className="mt-2 flex flex-col gap-1 text-[11px] text-ink-400">
                  Acceptance criteria (one per line, optional)
                  <textarea
                    value={stage.acceptance_criteria.join("\n")}
                    onChange={(event) =>
                      updateStage(index, {
                        acceptance_criteria: event.target.value
                          .split("\n")
                          .map((line) => line.trim())
                          .filter(Boolean),
                      })
                    }
                    className="min-h-[52px] w-full rounded-[8px] border border-line bg-white px-2.5 py-1.5 text-[12.5px] text-ink outline-none placeholder:text-ink-400 transition-colors focus:border-brand-500"
                    rows={2}
                    placeholder={"Facts verified\nNo plagiarism"}
                  />
                </label>
                <div className="mt-2 flex gap-4">
                  <label className="flex items-center gap-1.5 text-[11.5px] text-ink-500">
                    <input
                      type="checkbox"
                      checked={stage.allow_multiple_assignees}
                      onChange={(event) => updateStage(index, { allow_multiple_assignees: event.target.checked })}
                      className="accent-brand-600"
                    />
                    Allow multiple assignees
                  </label>
                  <label className="flex items-center gap-1.5 text-[11.5px] text-ink-500">
                    <input
                      type="checkbox"
                      checked={stage.require_all_assignees}
                      onChange={(event) => updateStage(index, { require_all_assignees: event.target.checked })}
                      disabled={!stage.allow_multiple_assignees}
                      className="accent-brand-600"
                    />
                    Require all to accept
                  </label>
                </div>
              </div>
            ))}
          </div>
        </div>
      </form>
    </Modal>
  );
}
