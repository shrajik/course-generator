"use client";

import { FormEvent, useEffect, useState } from "react";
import { Loader2, Trash2, UserPlus } from "lucide-react";
import { Button } from "@/components/ui/Button";
import {
  AdminAlert,
  AdminEmpty,
  AdminLoading,
  AdminPageHeader,
  AdminPanel,
} from "@/components/admin/AdminUI";
import { ApiError } from "@/lib/api/client";
import { listAdminTemplates, type TemplateRecord } from "@/lib/api/templates";
import { grantTemplateAccess, listTemplateGrants, listUsersByRole, revokeTemplateAccess } from "@/lib/api/tasks";
import type { AssignableUser, TemplateAccessGrant } from "@/lib/types/task";

const selectClass =
  "h-9 w-full rounded-[8px] border border-line bg-white px-2.5 text-[12.5px] text-ink outline-none placeholder:text-ink-400 transition-colors focus:border-brand-500";

export default function TemplateGrantsAdminPage() {
  const [templates, setTemplates] = useState<TemplateRecord[]>([]);
  const [loadingTemplates, setLoadingTemplates] = useState(true);
  const [templatesError, setTemplatesError] = useState<string | null>(null);
  const [selectedTemplateId, setSelectedTemplateId] = useState<string>("");

  useEffect(() => {
    listAdminTemplates({ include_archived: false, limit: 200 })
      .then((response) => {
        setTemplates(response.templates);
        if (response.templates.length > 0) {
          setSelectedTemplateId(response.templates[0].template_id);
        }
        setTemplatesError(null);
      })
      .catch((caught) =>
        setTemplatesError(caught instanceof ApiError ? caught.message : "Templates could not be loaded."),
      )
      .finally(() => setLoadingTemplates(false));
  }, []);

  return (
    <div className="mx-auto flex w-full max-w-[920px] flex-col gap-5">
      <AdminPageHeader
        eyebrow="Task Management"
        title="Template Access"
        description="Grant or revoke an author's access to a specific course template."
      />

      {templatesError ? <AdminAlert>{templatesError}</AdminAlert> : null}

      {loadingTemplates ? (
        <AdminLoading label="Loading templates" />
      ) : templates.length === 0 ? (
        <AdminEmpty>No templates exist yet.</AdminEmpty>
      ) : (
        <>
          <label className="flex max-w-sm flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
            Template
            <select
              value={selectedTemplateId}
              onChange={(event) => setSelectedTemplateId(event.target.value)}
              className={selectClass}
            >
              {templates.map((template) => (
                <option key={template.id} value={template.template_id}>
                  {template.name} (v{template.version})
                </option>
              ))}
            </select>
          </label>

          {selectedTemplateId ? <TemplateGrantsPanel templateId={selectedTemplateId} /> : null}
        </>
      )}
    </div>
  );
}

function TemplateGrantsPanel({ templateId }: { templateId: string }) {
  const [grants, setGrants] = useState<TemplateAccessGrant[]>([]);
  const [authors, setAuthors] = useState<AssignableUser[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selectedUserId, setSelectedUserId] = useState<string>("");
  const [granting, setGranting] = useState(false);
  const [revokingUserId, setRevokingUserId] = useState<string | null>(null);

  const load = () => {
    setLoading(true);
    Promise.all([listTemplateGrants(templateId), listUsersByRole("author")])
      .then(([grantRows, authorRows]) => {
        setGrants(grantRows);
        setAuthors(authorRows);
        setSelectedUserId((current) => current || authorRows[0]?.id || "");
        setError(null);
      })
      .catch((caught) => setError(caught instanceof ApiError ? caught.message : "Access grants could not be loaded."))
      .finally(() => setLoading(false));
  };

  useEffect(load, [templateId]);

  const grantedUserIds = new Set(grants.map((grant) => grant.user_id));
  const grantableAuthors = authors.filter((author) => !grantedUserIds.has(author.id));

  const submitGrant = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!selectedUserId) return;
    setGranting(true);
    setError(null);
    try {
      await grantTemplateAccess(templateId, selectedUserId);
      setSelectedUserId("");
      load();
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "Access could not be granted.");
    } finally {
      setGranting(false);
    }
  };

  const revoke = async (userId: string) => {
    setRevokingUserId(userId);
    setError(null);
    try {
      await revokeTemplateAccess(templateId, userId);
      load();
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "Access could not be revoked.");
    } finally {
      setRevokingUserId(null);
    }
  };

  return (
    <div className="flex flex-col gap-4">
      {error ? <AdminAlert>{error}</AdminAlert> : null}

      {grantableAuthors.length > 0 ? (
        <form onSubmit={submitGrant} className="flex items-end gap-2">
          <label className="flex max-w-sm flex-1 flex-col gap-1.5 text-[12.5px] font-medium text-ink-500">
            Grant access to
            <select
              value={selectedUserId}
              onChange={(event) => setSelectedUserId(event.target.value)}
              className={selectClass}
            >
              {grantableAuthors.map((author) => (
                <option key={author.id} value={author.id}>
                  {author.email}
                </option>
              ))}
            </select>
          </label>
          <Button type="submit" disabled={granting}>
            {granting ? <Loader2 size={14} className="animate-spin" /> : <UserPlus size={15} />}
            Grant
          </Button>
        </form>
      ) : null}

      <AdminPanel>
        {loading ? (
          <AdminLoading label="Loading access grants" />
        ) : grants.length === 0 ? (
          <AdminEmpty>No author has been granted access to this template yet.</AdminEmpty>
        ) : (
          <div className="divide-y divide-line">
            {grants.map((grant) => (
              <div key={grant.id} className="flex items-center justify-between gap-3 px-5 py-3">
                <div>
                  <p className="text-[13px] font-medium text-ink">{grant.user_email ?? grant.user_id}</p>
                  <p className="mt-0.5 text-[11px] text-ink-400">
                    Granted {new Date(grant.granted_at).toLocaleString()}
                  </p>
                </div>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => revoke(grant.user_id)}
                  disabled={revokingUserId === grant.user_id}
                  aria-label="Revoke access"
                >
                  {revokingUserId === grant.user_id ? (
                    <Loader2 size={14} className="animate-spin" />
                  ) : (
                    <Trash2 size={14} />
                  )}
                </Button>
              </div>
            ))}
          </div>
        )}
      </AdminPanel>
    </div>
  );
}
