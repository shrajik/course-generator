"use client";

import { FormEvent, useEffect, useState } from "react";
import { Loader2, Pencil, Plus } from "lucide-react";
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
import {
  createAdminRole,
  listAdminPermissions,
  listAdminRoles,
  updateAdminRole,
  type AdminPermission,
  type AdminRole,
} from "@/lib/api/admin";
import { useAuth } from "@/lib/auth/auth-provider";

const inputClass =
  "h-9 w-full rounded-[8px] border border-line bg-white px-2.5 text-[12.5px] text-ink outline-none placeholder:text-ink-400 transition-colors focus:border-brand-500";

function PermissionChecklist({
  permissions,
  selected,
  onToggle,
}: {
  permissions: AdminPermission[];
  selected: Set<string>;
  onToggle: (slug: string) => void;
}) {
  if (permissions.length === 0) {
    return <p className="text-[12.5px] text-ink-500">No permissions found.</p>;
  }
  return (
    <div className="grid max-h-[320px] grid-cols-1 gap-1.5 overflow-y-auto subtle-scroll sm:grid-cols-2">
      {permissions.map((permission) => (
        <label
          key={permission.slug}
          className="flex items-start gap-2 rounded-[8px] border border-line px-2.5 py-2 text-[12.5px] text-ink"
        >
          <input
            type="checkbox"
            className="mt-0.5 accent-brand-600"
            checked={selected.has(permission.slug)}
            onChange={() => onToggle(permission.slug)}
          />
          <span>
            <span className="font-medium">{permission.name}</span>
            {permission.description ? (
              <span className="block text-[11px] text-ink-400">{permission.description}</span>
            ) : null}
          </span>
        </label>
      ))}
    </div>
  );
}

export default function AdminRolesPage() {
  const { user } = useAuth();
  const isSuperAdmin = user?.role === "super_admin";
  const [roles, setRoles] = useState<AdminRole[]>([]);
  const [permissions, setPermissions] = useState<AdminPermission[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [editTarget, setEditTarget] = useState<AdminRole | null>(null);

  const load = () => {
    setLoading(true);
    Promise.all([listAdminRoles(), listAdminPermissions()])
      .then(([roleRows, permissionRows]) => {
        setRoles(roleRows);
        setPermissions(permissionRows);
        setError(null);
      })
      .catch((caught) => setError(caught instanceof ApiError ? caught.message : "Roles could not be loaded."))
      .finally(() => setLoading(false));
  };

  useEffect(load, []);

  return (
    <div className="mx-auto flex w-full max-w-[1120px] flex-col gap-5">
      <AdminPageHeader
        eyebrow="Access control"
        title="Roles"
        description="Roles are data, not code - create a role, grant it permissions, and it works everywhere that permission is checked, with no backend deploy."
      />

      {error ? <AdminAlert>{error}</AdminAlert> : null}

      {isSuperAdmin ? (
        <div>
          <Button type="button" onClick={() => setCreateOpen(true)}>
            <Plus size={15} /> New Role
          </Button>
        </div>
      ) : (
        <p className="text-[12.5px] text-ink-500">Only a Super Admin can create or edit roles.</p>
      )}

      <AdminPanel>
        {loading ? (
          <AdminLoading label="Loading roles" />
        ) : roles.length === 0 ? (
          <AdminEmpty>No roles exist yet.</AdminEmpty>
        ) : (
          <div className="divide-y divide-line">
            {roles.map((role) => (
              <div key={role.id} className="px-5 py-4">
                <div className="flex items-start justify-between gap-3">
                  <div>
                    <div className="flex items-center gap-2">
                      <h3 className="text-[14px] font-semibold text-ink">{role.name}</h3>
                      {role.is_system ? <AdminStatusBadge tone="neutral">System</AdminStatusBadge> : null}
                      <AdminStatusBadge tone={role.is_active ? "success" : "danger"}>
                        {role.is_active ? "Active" : "Inactive"}
                      </AdminStatusBadge>
                    </div>
                    <p className="mt-0.5 font-mono text-[11px] text-ink-400">{role.slug}</p>
                    {role.description ? (
                      <p className="mt-1.5 text-[12.5px] text-ink-500">{role.description}</p>
                    ) : null}
                  </div>
                  {isSuperAdmin ? (
                    <Button type="button" variant="outline" size="sm" onClick={() => setEditTarget(role)}>
                      <Pencil size={13} /> Edit
                    </Button>
                  ) : null}
                </div>
                <div className="mt-3 flex flex-wrap items-center gap-2">
                  <span className="text-[11px] uppercase tracking-[0.08em] text-ink-400">
                    {role.task_stage_count} task stage{role.task_stage_count === 1 ? "" : "s"}
                  </span>
                  <span className="text-ink-300">&middot;</span>
                  <span className="text-[11px] uppercase tracking-[0.08em] text-ink-400">
                    {role.permissions.length} permission{role.permissions.length === 1 ? "" : "s"}
                  </span>
                </div>
                {role.task_stage_count === 0 ? (
                  <p className="mt-1 text-[11.5px] text-ink-400">
                    No task stage currently names this role - informational only, not an error.
                  </p>
                ) : null}
              </div>
            ))}
          </div>
        )}
      </AdminPanel>

      {isSuperAdmin ? (
        <CreateRoleModal
          open={createOpen}
          permissions={permissions}
          onClose={() => setCreateOpen(false)}
          onCreated={() => {
            setCreateOpen(false);
            load();
          }}
        />
      ) : null}

      {isSuperAdmin ? (
        <EditRoleModal
          role={editTarget}
          permissions={permissions}
          onClose={() => setEditTarget(null)}
          onSaved={() => {
            setEditTarget(null);
            load();
          }}
        />
      ) : null}
    </div>
  );
}

function CreateRoleModal({
  open,
  permissions,
  onClose,
  onCreated,
}: {
  open: boolean;
  permissions: AdminPermission[];
  onClose: () => void;
  onCreated: () => void;
}) {
  const [slug, setSlug] = useState("");
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) {
      setSlug("");
      setName("");
      setDescription("");
      setSelected(new Set());
      setError(null);
    }
  }, [open]);

  const toggle = (slugValue: string) => {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(slugValue)) next.delete(slugValue);
      else next.add(slugValue);
      return next;
    });
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!slug.trim() || !name.trim()) return;
    setSubmitting(true);
    setError(null);
    try {
      await createAdminRole({
        slug: slug.trim(),
        name: name.trim(),
        description: description.trim() || undefined,
        permission_slugs: Array.from(selected),
      });
      onCreated();
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "The role could not be created.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={open}
      title="New Role"
      subtitle="Pick permissions from the fixed catalog below - any route already gated by one of them works for this role immediately."
      onClose={onClose}
      width="max-w-2xl"
      footer={
        <>
          <Button type="button" variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" form="create-role-form" disabled={submitting}>
            {submitting ? <Loader2 size={14} className="animate-spin" /> : null}
            Create
          </Button>
        </>
      }
    >
      <form id="create-role-form" onSubmit={submit} className="flex flex-col gap-4">
        {error ? <AdminAlert>{error}</AdminAlert> : null}
        <div className="grid grid-cols-2 gap-3">
          <label className="flex flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
            Slug
            <input
              value={slug}
              onChange={(event) => setSlug(event.target.value)}
              className={inputClass}
              placeholder="senior_qa"
              pattern="^[a-z][a-z0-9_]*$"
              title="Lowercase letters, numbers and underscores, starting with a letter."
              required
            />
          </label>
          <label className="flex flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
            Name
            <input
              value={name}
              onChange={(event) => setName(event.target.value)}
              className={inputClass}
              placeholder="Senior QA"
              required
            />
          </label>
        </div>
        <label className="flex flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
          Description (optional)
          <input value={description} onChange={(event) => setDescription(event.target.value)} className={inputClass} />
        </label>
        <div>
          <p className="mb-2 text-[12.5px] font-medium text-ink-500">Permissions</p>
          <PermissionChecklist permissions={permissions} selected={selected} onToggle={toggle} />
        </div>
      </form>
    </Modal>
  );
}

function EditRoleModal({
  role,
  permissions,
  onClose,
  onSaved,
}: {
  role: AdminRole | null;
  permissions: AdminPermission[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [isActive, setIsActive] = useState(true);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (role) {
      setName(role.name);
      setDescription(role.description);
      setIsActive(role.is_active);
      setSelected(new Set(role.permissions));
      setError(null);
    }
  }, [role]);

  const toggle = (slugValue: string) => {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(slugValue)) next.delete(slugValue);
      else next.add(slugValue);
      return next;
    });
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!role || !name.trim()) return;
    setSubmitting(true);
    setError(null);
    try {
      await updateAdminRole(role.id, {
        name: name.trim(),
        description: description.trim(),
        is_active: role.is_system ? undefined : isActive,
        permission_slugs: Array.from(selected),
      });
      onSaved();
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "The role could not be updated.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={role !== null}
      title={role ? `Edit ${role.name}` : "Edit role"}
      subtitle={role?.is_system ? "A system role - it can't be deactivated, but its permissions stay editable." : undefined}
      onClose={onClose}
      width="max-w-2xl"
      footer={
        <>
          <Button type="button" variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" form="edit-role-form" disabled={submitting}>
            {submitting ? <Loader2 size={14} className="animate-spin" /> : null}
            Save
          </Button>
        </>
      }
    >
      <form id="edit-role-form" onSubmit={submit} className="flex flex-col gap-4">
        {error ? <AdminAlert>{error}</AdminAlert> : null}
        <div className="grid grid-cols-2 gap-3">
          <label className="flex flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
            Name
            <input value={name} onChange={(event) => setName(event.target.value)} className={inputClass} required />
          </label>
          <label className="flex items-end gap-2 pb-2 text-[12.5px] font-medium text-ink-500">
            <input
              type="checkbox"
              className="accent-brand-600"
              checked={isActive}
              disabled={role?.is_system}
              onChange={(event) => setIsActive(event.target.checked)}
            />
            Active
          </label>
        </div>
        <label className="flex flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
          Description
          <input value={description} onChange={(event) => setDescription(event.target.value)} className={inputClass} />
        </label>
        <div>
          <p className="mb-2 text-[12.5px] font-medium text-ink-500">Permissions</p>
          <PermissionChecklist permissions={permissions} selected={selected} onToggle={toggle} />
        </div>
      </form>
    </Modal>
  );
}
