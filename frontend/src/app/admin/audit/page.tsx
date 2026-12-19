"use client";

import { useCallback, useEffect, useState } from "react";
import { ChevronLeft, ChevronRight, FileClock, RefreshCcw } from "lucide-react";
import { Button } from "@/components/ui/Button";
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
  listAdminAuditLog,
  type AdminAuditLogEntry,
  type AdminAuditLogListResponse,
  type AuditCategory,
} from "@/lib/api/admin";

const PAGE_SIZE = 50;

const CATEGORY_LABELS: Record<AuditCategory, string> = {
  admin: "Admin",
  event: "Event",
  security: "Security",
};

const CATEGORY_TONE: Record<AuditCategory, "warning" | "neutral" | "danger"> = {
  admin: "warning",
  event: "neutral",
  security: "danger",
};

const selectClass =
  "h-10 rounded-[8px] border border-line bg-white px-3 text-[13px] text-ink outline-none transition-colors focus:border-brand-500";
const inputClass =
  "h-10 w-full rounded-[8px] border border-line bg-white px-3 text-[13px] text-ink outline-none placeholder:text-ink-400 transition-colors focus:border-brand-500";

function formatDate(value: string): string {
  return new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium",
    timeStyle: "medium",
  }).format(new Date(value));
}

function DetailSummary({ entry }: { entry: AdminAuditLogEntry }) {
  const parts: string[] = [];
  if (entry.target_type) parts.push(`${entry.target_type}${entry.target_id ? ` ${entry.target_id}` : ""}`);
  if (entry.ip_address) parts.push(entry.ip_address);
  const detailKeys = Object.keys(entry.detail ?? {});
  if (detailKeys.length > 0) {
    parts.push(
      detailKeys
        .slice(0, 3)
        .map((key) => `${key}: ${JSON.stringify((entry.detail as Record<string, unknown>)[key])}`)
        .join(", "),
    );
  }
  if (parts.length === 0) return null;
  return <p className="mt-0.5 truncate text-[11.5px] text-ink-400" title={parts.join(" · ")}>{parts.join(" · ")}</p>;
}

export default function AdminAuditPage() {
  const [page, setPage] = useState(0);
  const [category, setCategory] = useState<"all" | AuditCategory>("all");
  const [actionInput, setActionInput] = useState("");
  const [action, setAction] = useState("");
  const [actorEmailInput, setActorEmailInput] = useState("");
  const [actorEmail, setActorEmail] = useState("");
  const [data, setData] = useState<AdminAuditLogListResponse | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    const controller = new AbortController();
    setIsLoading(true);
    listAdminAuditLog({
      category: category === "all" ? undefined : category,
      action: action.trim() || undefined,
      actor_email: actorEmail.trim() || undefined,
      limit: PAGE_SIZE,
      offset: page * PAGE_SIZE,
    })
      .then((response) => {
        setData(response);
        setError(null);
      })
      .catch((caught) => {
        if (caught instanceof DOMException && caught.name === "AbortError") return;
        setError(caught instanceof ApiError ? caught.message : "The audit log could not be loaded.");
      })
      .finally(() => setIsLoading(false));
    return () => controller.abort();
  }, [action, actorEmail, category, page]);

  useEffect(() => load(), [load]);

  const applyFilters = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setPage(0);
    setAction(actionInput);
    setActorEmail(actorEmailInput);
  };

  const clearFilters = () => {
    setCategory("all");
    setActionInput("");
    setAction("");
    setActorEmailInput("");
    setActorEmail("");
    setPage(0);
  };

  const entries = data?.entries ?? [];
  const total = data?.total ?? 0;
  const canGoBack = page > 0;
  const canGoForward = (page + 1) * PAGE_SIZE < total;

  return (
    <div className="mx-auto flex w-full max-w-[1240px] flex-col gap-5">
      <AdminPageHeader
        eyebrow="Access control"
        title="Audit log"
        description="Every role/permission change, workflow transition, and security event (login, logout, permission-denied) in one place."
      />

      {error ? <AdminAlert>{error}</AdminAlert> : null}

      <AdminPanel className="p-4">
        <form onSubmit={applyFilters} className="grid gap-3 lg:grid-cols-[160px_minmax(180px,1fr)_minmax(220px,1fr)_auto]">
          <select
            value={category}
            onChange={(event) => {
              setCategory(event.target.value as "all" | AuditCategory);
              setPage(0);
            }}
            className={selectClass}
            aria-label="Category filter"
          >
            <option value="all">All categories</option>
            <option value="admin">Admin</option>
            <option value="event">Event</option>
            <option value="security">Security</option>
          </select>
          <input
            value={actionInput}
            onChange={(event) => setActionInput(event.target.value)}
            className={inputClass}
            placeholder="Action (e.g. login_failed)"
          />
          <input
            value={actorEmailInput}
            onChange={(event) => setActorEmailInput(event.target.value)}
            className={inputClass}
            placeholder="Actor email"
          />
          <div className="flex gap-2">
            <Button type="submit" variant="outline" size="sm" className="h-9">
              Apply
            </Button>
            <Button type="button" variant="outline" size="sm" onClick={clearFilters} className="h-9" title="Reset filters">
              <RefreshCcw size={14} />
            </Button>
          </div>
        </form>
      </AdminPanel>

      <AdminPanel>
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line px-4 py-3">
          <div className="text-[13px] text-ink-500">
            {total.toLocaleString()} entr{total === 1 ? "y" : "ies"}
          </div>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={!canGoBack || isLoading}
              onClick={() => setPage((value) => Math.max(0, value - 1))}
              title="Previous page"
            >
              <ChevronLeft size={14} />
            </Button>
            <span className="text-[12px] text-ink-400">Page {page + 1}</span>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={!canGoForward || isLoading}
              onClick={() => setPage((value) => value + 1)}
              title="Next page"
            >
              <ChevronRight size={14} />
            </Button>
          </div>
        </div>

        {isLoading ? (
          <AdminLoading label="Loading audit log" />
        ) : entries.length === 0 ? (
          <AdminEmpty><FileClock /><span>No audit entries match the current filters.</span></AdminEmpty>
        ) : (
          <div className="overflow-x-auto">
            <table className="admin-table w-full min-w-[900px] text-left text-[13px]">
              <thead className="bg-canvas text-[12px] uppercase tracking-[0.08em] text-ink-400">
                <tr>
                  <th className="px-4 py-3 font-medium">When</th>
                  <th className="px-4 py-3 font-medium">Category</th>
                  <th className="px-4 py-3 font-medium">Action</th>
                  <th className="px-4 py-3 font-medium">Actor</th>
                  <th className="px-4 py-3 font-medium">Detail</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-line">
                {entries.map((entry) => (
                  <tr key={entry.id} className="align-top text-ink">
                    <td className="whitespace-nowrap px-4 py-3 text-ink-500">{formatDate(entry.created_at)}</td>
                    <td className="px-4 py-3">
                      <AdminStatusBadge tone={CATEGORY_TONE[entry.category]}>
                        {CATEGORY_LABELS[entry.category]}
                      </AdminStatusBadge>
                    </td>
                    <td className="px-4 py-3 font-mono text-[12px]">{entry.action}</td>
                    <td className="px-4 py-3 text-ink-500">{entry.actor_email ?? "—"}</td>
                    <td className="max-w-[360px] px-4 py-3">
                      <DetailSummary entry={entry} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </AdminPanel>
    </div>
  );
}
