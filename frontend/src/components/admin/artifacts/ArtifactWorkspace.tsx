"use client";

import { useCallback, useEffect, useState } from "react";
import { ImageOff, Loader2, Search, X } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { AdminAlert, AdminEmpty, AdminLoading, AdminPanel, AdminStatusBadge } from "@/components/admin/AdminUI";
import * as artifacts from "@/lib/api/artifacts";
import { ApiError } from "@/lib/api/client";
import { assetUrl } from "@/lib/api/documents";
import { cn } from "@/lib/utils/cn";

type Tone = "neutral" | "success" | "warning" | "danger";

const TYPES: { value: artifacts.ArtifactType | ""; label: string }[] = [
  { value: "", label: "All types" },
  { value: "visual", label: "Visual" },
  { value: "chapter", label: "Chapter" },
  { value: "questions", label: "Questions" },
  { value: "assessment", label: "Assessment" },
  { value: "activity", label: "Activity" },
  { value: "case_study", label: "Case study" },
  { value: "other", label: "Other" },
];

const REVIEW_STATUSES: { value: artifacts.ReviewStatus | ""; label: string }[] = [
  { value: "", label: "Any review status" },
  { value: "pending_review", label: "Pending review" },
  { value: "approved", label: "Approved" },
  { value: "changes_requested", label: "Changes requested" },
];

function reviewBadge(status: artifacts.ReviewStatus): { label: string; tone: Tone } {
  if (status === "approved") return { label: "Approved", tone: "success" };
  if (status === "changes_requested") return { label: "Changes requested", tone: "danger" };
  return { label: "Pending review", tone: "warning" };
}

/**
 * Fine-grained review for artifact memory (Memory 2): browse every chapter/visual/question-set
 * extracted from approved courses, approve or send back one version at a time, and - since the whole
 * point of this memory is that approved work gets reused - a probe at the bottom that asks it exactly
 * what a new chapter would ask, so a reviewer can confirm reuse actually works rather than assume it.
 */
export function ArtifactWorkspace() {
  const [items, setItems] = useState<artifacts.ArtifactSummary[]>([]);
  const [total, setTotal] = useState(0);
  const [counts, setCounts] = useState<artifacts.ArtifactCounts | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [type, setType] = useState<artifacts.ArtifactType | "">("visual");
  const [reviewStatus, setReviewStatus] = useState<artifacts.ReviewStatus | "">("");
  const [showArchived, setShowArchived] = useState(false);

  const fail = (caught: unknown, fallback: string) => setError(caught instanceof ApiError ? caught.message : fallback);

  const refreshCounts = useCallback(async () => {
    try {
      setCounts(await artifacts.artifactCounts());
    } catch (caught) {
      fail(caught, "The counts could not be loaded.");
    }
  }, []);

  const refreshItems = useCallback(async () => {
    try {
      const page = await artifacts.listArtifacts({
        q: query || undefined,
        artifact_type: type || undefined,
        review_status: reviewStatus || undefined,
        status: showArchived ? "archived" : "active",
        limit: 100,
      });
      setItems(page.items);
      setTotal(page.total);
    } catch (caught) {
      fail(caught, "The list could not be loaded.");
    } finally {
      setLoading(false);
    }
  }, [query, type, reviewStatus, showArchived]);

  // Typing in the search box waits a moment so each keystroke is not a request.
  useEffect(() => {
    const timer = setTimeout(() => void refreshItems(), query ? 250 : 0);
    return () => clearTimeout(timer);
  }, [refreshItems, query]);
  useEffect(() => void refreshCounts(), [refreshCounts]);

  const changed = useCallback(() => {
    void refreshItems();
    void refreshCounts();
  }, [refreshItems, refreshCounts]);

  return (
    <div className="space-y-4">
      {error ? <AdminAlert>{error}</AdminAlert> : null}
      {counts ? (
        <div className="flex flex-wrap gap-2">
          <AdminStatusBadge tone="warning">{counts.pending_review} pending review</AdminStatusBadge>
          <AdminStatusBadge tone="success">{counts.approved} approved</AdminStatusBadge>
          <AdminStatusBadge tone="danger">{counts.changes_requested} changes requested</AdminStatusBadge>
        </div>
      ) : null}
      <div className={cn("grid gap-4", selected ? "lg:grid-cols-[minmax(0,1fr)_420px]" : "lg:grid-cols-1")}>
        <AdminPanel>
          <div className="flex flex-wrap items-center gap-2 border-b border-line p-3">
            <label className="relative min-w-[180px] flex-1">
              <Search size={14} className="absolute left-2.5 top-2.5 text-ink-400" />
              <input
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Search title or course"
                className="h-9 w-full rounded-[8px] border border-line pl-8 pr-3 text-[13px] outline-none focus:border-brand-500"
              />
            </label>
            <select value={type} onChange={(e) => setType(e.target.value as artifacts.ArtifactType | "")} className="h-9 rounded-[8px] border border-line bg-white px-2 text-[13px]">
              {TYPES.map((t) => <option key={t.value} value={t.value}>{t.label}</option>)}
            </select>
            <select value={reviewStatus} onChange={(e) => setReviewStatus(e.target.value as artifacts.ReviewStatus | "")} className="h-9 rounded-[8px] border border-line bg-white px-2 text-[13px]">
              {REVIEW_STATUSES.map((s) => <option key={s.value} value={s.value}>{s.label}</option>)}
            </select>
            <label className="flex items-center gap-1.5 text-[12.5px] text-ink-700">
              <input type="checkbox" checked={showArchived} onChange={(e) => setShowArchived(e.target.checked)} /> Archived
            </label>
          </div>
          {loading ? <AdminLoading label="Loading artifacts" /> : items.length === 0 ? (
            <AdminEmpty>
              <span>{query || type || reviewStatus ? "Nothing matches these filters." : "No artifacts yet - they appear once a course is approved."}</span>
            </AdminEmpty>
          ) : (
            <>
              <ul className="divide-y divide-line">
                {items.map((item) => (
                  <Row key={item.id} item={item} active={item.id === selected} onOpen={() => setSelected(item.id)} />
                ))}
              </ul>
              {total > items.length ? <p className="p-3 text-[12px] text-ink-500">Showing {items.length} of {total}. Narrow the search to see the rest.</p> : null}
            </>
          )}
        </AdminPanel>

        {selected ? <ArtifactDrawer artifactId={selected} onClose={() => setSelected(null)} onChanged={changed} /> : null}
      </div>
      <ReusePreview />
    </div>
  );
}

function Row({ item, active, onOpen }: { item: artifacts.ArtifactSummary; active: boolean; onOpen: () => void }) {
  const badge = reviewBadge(item.review_status);
  return (
    <li>
      <button type="button" onClick={onOpen} className={cn("flex w-full items-start gap-3 px-4 py-3 text-left hover:bg-brand-50", active && "bg-brand-50")}>
        <span className="mt-0.5 rounded-[6px] bg-brand-50 px-2 py-0.5 font-sans text-[12px] font-medium text-brand-700">A{item.number}</span>
        <div className="min-w-0 flex-1">
          <p className="truncate text-[13.5px] font-medium text-ink">{item.title}</p>
          <p className="truncate text-[11.5px] text-ink-500">
            {[item.artifact_type.replace("_", " "), item.course_title || "Unknown course"].join(" · ")}
          </p>
        </div>
        <div className="flex shrink-0 flex-wrap justify-end gap-1">
          <AdminStatusBadge tone={badge.tone}>{badge.label}</AdminStatusBadge>
          {item.status === "archived" ? <AdminStatusBadge tone="neutral">Archived</AdminStatusBadge> : null}
          {item.ever_approved && item.status === "active" ? <AdminStatusBadge tone="success">Reusable</AdminStatusBadge> : null}
        </div>
      </button>
    </li>
  );
}

function ArtifactDrawer({
  artifactId,
  onClose,
  onChanged,
}: {
  artifactId: string;
  onClose: () => void;
  onChanged: () => void;
}) {
  const [item, setItem] = useState<artifacts.ArtifactDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [comment, setComment] = useState("");

  const load = useCallback(async () => {
    try {
      setItem(await artifacts.getArtifact(artifactId));
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "The artifact could not be loaded.");
    }
  }, [artifactId]);

  useEffect(() => {
    setItem(null);
    setError(null);
    setComment("");
    void load();
  }, [load]);

  const act = async (work: () => Promise<unknown>) => {
    setError(null);
    try {
      await work();
      await load();
      onChanged();
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "That did not work.");
    }
  };

  if (!item) {
    return (
      <Shell onClose={onClose}>
        {error ? <AdminAlert>{error}</AdminAlert> : <Loader2 className="animate-spin text-brand-600" size={18} />}
      </Shell>
    );
  }

  const badge = reviewBadge(item.review_status);
  const latest = item.versions[0] as artifacts.ArtifactVersion | undefined;
  const isVisual = item.artifact_type === "visual";
  const imageUrl = isVisual && item.document_id && latest?.asset?.path ? assetUrl(item.document_id, latest.asset.path) : null;

  return (
    <Shell onClose={onClose}>
      <div className="space-y-3">
        <div>
          <p className="font-sans text-[12px] font-medium tracking-wider text-brand-700">A{item.number}.{latest?.version_no ?? 1}</p>
          <h3 className="text-[16px] font-semibold text-ink">{item.title}</h3>
          <p className="mt-0.5 text-[12px] text-ink-500">
            {item.artifact_type.replace("_", " ")}
            {item.course_title ? ` · from "${item.course_title}"` : ""}
          </p>
          <div className="mt-1.5 flex flex-wrap gap-1.5">
            <AdminStatusBadge tone={badge.tone}>{badge.label}</AdminStatusBadge>
            {item.status === "archived" ? <AdminStatusBadge tone="neutral">Archived</AdminStatusBadge> : null}
            {item.ever_approved && item.status === "active" ? <AdminStatusBadge tone="success">Offered for reuse</AdminStatusBadge> : null}
          </div>
        </div>
        {error ? <AdminAlert>{error}</AdminAlert> : null}

        {imageUrl ? (
          <div className="overflow-hidden rounded-[8px] border border-line bg-canvas">
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img src={imageUrl} alt={latest?.asset?.alt || item.title} className="block max-h-[280px] w-full object-contain" />
          </div>
        ) : isVisual ? (
          <div className="flex items-center gap-2 rounded-[8px] border border-dashed border-line bg-canvas p-3 text-[12.5px] text-ink-500">
            <ImageOff size={16} className="shrink-0 text-ink-300" /> Picture unavailable
          </div>
        ) : null}
        {latest?.asset?.caption ? <p className="text-[12px] italic text-ink-500">{latest.asset.caption}</p> : null}

        {latest && latest.review_status === "pending_review" ? (
          <div className="space-y-1.5 rounded-[8px] border border-dashed border-line p-2.5">
            <p className="text-[12.5px] font-medium text-ink-700">Review this version</p>
            <textarea
              value={comment}
              onChange={(e) => setComment(e.target.value)}
              placeholder="Comment (optional to approve, required to request changes)"
              className="h-16 w-full rounded-[8px] border border-line p-2 text-[12.5px] outline-none focus:border-brand-500"
            />
            <div className="flex gap-2">
              <Button size="sm" onClick={() => act(() => artifacts.approveVersion(latest.id, comment || undefined))}>Approve</Button>
              <Button size="sm" variant="outline" disabled={!comment.trim()} onClick={() => act(() => artifacts.requestChangesVersion(latest.id, comment))}>
                Request changes
              </Button>
            </div>
          </div>
        ) : null}

        <div className="flex flex-wrap gap-2">
          {item.status === "archived" ? (
            <Button size="sm" variant="outline" onClick={() => act(() => artifacts.restoreArtifact(item.id))}>Restore</Button>
          ) : (
            <Button size="sm" variant="outline" onClick={() => act(() => artifacts.archiveArtifact(item.id))}>Archive</Button>
          )}
        </div>

        <div>
          <p className="mb-1 text-[12px] font-medium uppercase tracking-wide text-ink-500">Versions</p>
          <ul className="divide-y divide-line text-[12.5px]">
            {item.versions.map((v) => {
              const vBadge = reviewBadge(v.review_status);
              return (
                <li key={v.id} className="space-y-1 py-2">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-medium text-ink">Version {v.version_no}</span>
                    {v.is_active ? <AdminStatusBadge tone="success">Active - offered for reuse</AdminStatusBadge> : null}
                    <AdminStatusBadge tone={vBadge.tone}>{vBadge.label}</AdminStatusBadge>
                    {v.locked && !v.indexed ? <AdminStatusBadge tone="warning">Not indexed yet</AdminStatusBadge> : null}
                  </div>
                  {v.review_comment ? <p className="text-ink-500">{v.review_comment}</p> : null}
                </li>
              );
            })}
          </ul>
        </div>

        {item.links.length > 0 ? (
          <div>
            <p className="mb-1 text-[12px] font-medium uppercase tracking-wide text-ink-500">Links</p>
            <ul className="space-y-1 text-[12.5px] text-ink-700">
              {item.links.map((l) => (
                <li key={l.id}>
                  {l.direction === "out" ? l.link_type.replace(/_/g, " ") : `is ${l.link_type.replace(/_/g, " ")} by`}
                  {l.other_title ? ` · ${l.other_title}` : ""}
                  {l.target_course_id ? ` · course ${l.target_course_id}` : ""}
                </li>
              ))}
            </ul>
          </div>
        ) : null}

        {item.activity.length > 0 ? (
          <div>
            <p className="mb-1 text-[12px] font-medium uppercase tracking-wide text-ink-500">Activity</p>
            <ul className="space-y-1 text-[12px]">
              {item.activity.slice(0, 20).map((a) => (
                <li key={a.id} className="flex gap-2">
                  <span className="w-32 shrink-0 text-ink-400">{new Date(a.created_at).toLocaleString()}</span>
                  <span className="text-ink-700">{a.action.replace(/_/g, " ")}</span>
                </li>
              ))}
            </ul>
          </div>
        ) : null}
      </div>
    </Shell>
  );
}

function Shell({ children, onClose }: { children: React.ReactNode; onClose: () => void }) {
  return (
    <aside className="sticky top-4 max-h-[calc(100vh-2rem)] overflow-y-auto rounded-[12px] border border-line bg-white p-4 shadow-sm">
      <button type="button" onClick={onClose} aria-label="Close" className="float-right text-ink-400 hover:text-ink">
        <X size={16} />
      </button>
      {children}
    </aside>
  );
}

/** Ask artifact memory exactly as a new chapter would - the real reuse check, not a preview: only
 * approved, active, unarchived artifacts are ever returned (see app.artifacts.retrieval.ArtifactMemory). */
function ReusePreview() {
  const [query, setQuery] = useState("");
  const [type, setType] = useState<artifacts.ArtifactType | "">("visual");
  const [hits, setHits] = useState<artifacts.ArtifactExcerpt[] | null>(null);
  const [working, setWorking] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const run = async () => {
    if (!query.trim()) return;
    setWorking(true);
    setError(null);
    try {
      setHits(await artifacts.searchArtifacts(query, { types: type ? [type] : [] }));
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "That search failed.");
      setHits([]);
    } finally {
      setWorking(false);
    }
  };

  return (
    <AdminPanel className="p-4">
      <h3 className="text-[14px] font-semibold text-ink">Test reuse</h3>
      <p className="mb-2 text-[12px] text-ink-500">
        Ask artifact memory exactly as a new chapter being written would. This is the real check: if
        nothing comes back here, a new course would be offered nothing either - approve a matching
        artifact first, or widen the query.
      </p>
      {error ? <AdminAlert>{error}</AdminAlert> : null}
      <form className="flex gap-2" onSubmit={(e) => { e.preventDefault(); void run(); }}>
        <select value={type} onChange={(e) => setType(e.target.value as artifacts.ArtifactType | "")} className="h-9 rounded-[8px] border border-line bg-white px-2 text-[13px]">
          {TYPES.map((t) => <option key={t.value} value={t.value}>{t.label}</option>)}
        </select>
        <input
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Describe a chapter topic, for example: how a transformer's attention mechanism works"
          className="h-9 flex-1 rounded-[8px] border border-line px-3 text-[13px] outline-none focus:border-brand-500"
        />
        <Button size="sm" disabled={working}>{working ? "Searching" : "Search"}</Button>
      </form>
      {hits ? (
        hits.length === 0 ? (
          <p className="mt-2 text-[12.5px] text-ink-500">Nothing relevant enough yet - a new chapter would be offered nothing here.</p>
        ) : (
          <ul className="mt-2 space-y-2">
            {hits.map((hit) => (
              <li key={hit.ref} className="rounded-[8px] border border-line p-2.5 text-[12.5px]">
                <p className="text-ink-500">
                  <span className="font-sans font-medium text-brand-700">[{hit.ref}]</span> {hit.artifact_type.replace("_", " ")} · &quot;{hit.title}&quot;
                  {hit.course_title ? ` · from "${hit.course_title}"` : ""}
                </p>
                <p className="mt-1 whitespace-pre-wrap text-ink-700">{hit.text}</p>
              </li>
            ))}
          </ul>
        )
      ) : null}
    </AdminPanel>
  );
}
