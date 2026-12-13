import { request } from "./client";

/** Artifact memory (Memory 2): the fine-grained review queue for reusable content extracted from
 * approved courses - a chapter, or inside it a visual, question set, activity or case study. Only an
 * approved, active version is ever offered back to a new chapter being written (see `search`/`probe`
 * below, which mirror what `app.artifacts.reuse.ArtifactReuse.offer` does for a real chapter). */

export type ArtifactType = "chapter" | "visual" | "questions" | "assessment" | "activity" | "case_study" | "other";
export type ReviewStatus = "pending_review" | "approved" | "changes_requested";
export type LinkType =
  | "belongs_to_course" | "contains_chapter" | "references_knowledge" | "derived_from"
  | "related_to" | "supersedes" | "contains_visual" | "contains_questions";

export interface ArtifactSummary {
  id: string;
  number: number;
  public_id: string;
  artifact_type: ArtifactType;
  title: string;
  description: string;
  course_id: string | null;
  document_id: string | null;
  chapter_id: string | null;
  course_title: string;
  status: "active" | "archived";
  updated_at: string;
  latest_version_id: string;
  latest_version: number;
  review_status: ReviewStatus;
  review_comment: string | null;
  submitted_at: string | null;
  active_version: number | null;
  ever_approved: boolean;
}

export interface ArtifactVersion {
  id: string;
  version_no: number;
  review_status: ReviewStatus;
  content_hash: string;
  search_text: string;
  asset: VisualAsset | null;
  source_refs: string[];
  generation_run_id: string | null;
  model_info: Record<string, unknown>;
  locked: boolean;
  is_active: boolean;
  indexed: boolean;
  created_at: string;
  submitted_at: string | null;
  reviewed_by: string | null;
  reviewed_at: string | null;
  review_comment: string | null;
  approved_by: string | null;
  approved_at: string | null;
}

export interface ArtifactLink {
  id: string;
  link_type: LinkType;
  note: string;
  direction: "out" | "in";
  target_course_id: string | null;
  target_kb_number: number | null;
  target_kb_ordinal: number | null;
  other_id: string | null;
  other_number: number | null;
  other_title: string | null;
}

export interface ArtifactActivity {
  id: string;
  version_id: string | null;
  action: string;
  detail: Record<string, unknown>;
  actor_id: string | null;
  created_at: string;
}

export interface ArtifactDetail extends ArtifactSummary {
  versions: ArtifactVersion[];
  links: ArtifactLink[];
  activity: ArtifactActivity[];
}

/** A visual artifact's picture: `path` is relative to its source course, so it is only ever resolved
 * through that course's own `document_id` (see `visualAssetUrl` in ./documents-style helpers below). */
export interface VisualAsset {
  path?: string;
  asset_id?: string;
  alt?: string;
  caption?: string;
  width?: number;
  height?: number;
}

export interface ArtifactCounts {
  pending_review: number;
  approved: number;
  changes_requested: number;
}

export interface ArtifactFilters {
  artifact_type?: ArtifactType;
  course_id?: string;
  review_status?: ReviewStatus;
  status?: "active" | "archived";
  q?: string;
  limit?: number;
  offset?: number;
}

export interface ArtifactExcerpt {
  ref: string;
  artifact_id: string;
  artifact_type: ArtifactType;
  title: string;
  course_title: string;
  text: string;
  score: number;
  source_refs: string[];
  asset: VisualAsset | null;
}

export function listArtifacts(filters: ArtifactFilters = {}) {
  return request<{ items: ArtifactSummary[]; total: number }>("/api/artifacts", { query: { ...filters } });
}

export function artifactCounts() {
  return request<ArtifactCounts>("/api/artifacts/counts");
}

export function getArtifact(id: string) {
  return request<ArtifactDetail>(`/api/artifacts/${id}`);
}

export function approveVersion(versionId: string, comment?: string) {
  return request<{ result: string }>(`/api/artifacts/versions/${versionId}/approve`, {
    method: "POST",
    body: { comment: comment || undefined },
  });
}

export function requestChangesVersion(versionId: string, comment: string) {
  return request<{ result: string }>(`/api/artifacts/versions/${versionId}/request-changes`, {
    method: "POST",
    body: { comment },
  });
}

export function archiveArtifact(id: string) {
  return request<{ result: string }>(`/api/artifacts/${id}/archive`, { method: "POST" });
}

export function restoreArtifact(id: string) {
  return request<{ result: string }>(`/api/artifacts/${id}/restore`, { method: "POST" });
}

/** Ask artifact memory exactly as a new chapter would: what would be offered for reuse (approved,
 * active versions only, across every course). The same probe this page uses to let a reviewer check
 * "is this visual actually reusable now?" after approving it. */
export function searchArtifacts(query: string, options: { types?: ArtifactType[]; limit?: number } = {}) {
  return request<ArtifactExcerpt[]>("/api/artifacts/search", {
    method: "POST",
    body: { query, types: options.types ?? [], limit: options.limit ?? 5 },
  });
}
