import { request } from "./client";
import type { Role } from "@/lib/types/auth";

export interface AdminHealthResponse {
  status: string;
}

export interface AdminDashboardResponse {
  total_users: number;
  total_courses: number;
  system_status: string;
}

export interface AdminUser {
  id: string;
  email: string;
  /** Denormalized "primary role" - kept for back-compat display; the real,
   * authoritative set of roles this user holds is `roles` below. */
  role: Role;
  /** Every role slug this user currently holds (many-to-many via
   * `user_roles`) - mirrors backend/app/schemas/admin.py's
   * AdminUserResponse.roles. Includes custom, admin-created role slugs,
   * not just the built-in `Role` enum values. */
  roles: string[];
  is_active: boolean;
  is_verified: boolean;
  created_at: string;
  updated_at: string;
}

export interface AdminUserListResponse {
  users: AdminUser[];
  total: number;
  limit: number;
  offset: number;
}

export interface AdminUserListOptions {
  search?: string;
  role?: Role;
  is_active?: boolean;
  is_verified?: boolean;
  limit?: number;
  offset?: number;
}

export interface AdminCourse {
  id: string;
  course_id: string;
  document_id: string;
  title: string;
  status: string;
  /** Expert review state: draft | in_review | changes_requested | approved. */
  review_status: string;
  template_id: string;
  owner: string | null;
  target_audience: string | null;
  language: string | null;
  tone: string | null;
  toc_count: number;
  chapters_count: number;
  has_blueprint: boolean;
  has_document: boolean;
  last_error: string | null;
  warnings: string[];
  /** Additive reflection of the course's quality_snapshot.outcome - see
   * CourseRecord in lib/types/course.ts. `null` when no snapshot exists
   * yet. Distinct from `status`, which never changes for a quality finding. */
  quality_outcome: "passed" | "failed" | null;
  run_state: string | null;
  metadata: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface AdminCourseListResponse {
  courses: AdminCourse[];
  total: number;
  limit: number;
  offset: number;
  statuses: string[];
}

export interface AdminCourseListOptions {
  search?: string;
  status?: string;
  review_status?: string;
  owner?: string;
  limit?: number;
  offset?: number;
}

export function getAdminHealth(): Promise<AdminHealthResponse> {
  return request<AdminHealthResponse>("/admin/health");
}

export function getAdminDashboard(): Promise<AdminDashboardResponse> {
  return request<AdminDashboardResponse>("/admin/dashboard");
}

export function listAdminUsers(
  options: AdminUserListOptions = {},
): Promise<AdminUserListResponse> {
  const query: Record<string, string | number | boolean | undefined> = { ...options };
  return request<AdminUserListResponse>("/admin/users", { query });
}

export function getAdminUser(userId: string): Promise<AdminUser> {
  return request<AdminUser>(`/admin/users/${userId}`);
}

/** Replaces the old single-role update - one person, many roles now.
 * SUPER_ADMIN only (backend-enforced: plain ADMIN gets 403). The FIRST id
 * in `roleIds` becomes the user's denormalized "primary role". */
export function updateAdminUserRoles(userId: string, roleIds: string[]): Promise<AdminUser> {
  return request<AdminUser>(`/admin/users/${userId}/roles`, {
    method: "PATCH",
    body: { role_ids: roleIds },
  });
}

export function updateAdminUserStatus(userId: string, isActive: boolean): Promise<AdminUser> {
  return request<AdminUser>(`/admin/users/${userId}/status`, {
    method: "PATCH",
    body: { is_active: isActive },
  });
}

export function listAdminCourses(
  options: AdminCourseListOptions = {},
): Promise<AdminCourseListResponse> {
  const query: Record<string, string | number | boolean | undefined> = { ...options };
  return request<AdminCourseListResponse>("/admin/courses", { query });
}

export function getAdminCourse(courseId: string): Promise<AdminCourse> {
  return request<AdminCourse>(`/admin/courses/${courseId}`);
}

/** One real AI call made while generating a course - mirrors
 * backend/app/schemas/admin.py's ModelUsageRecord exactly (MOM Phase 2.2 -
 * AI Model Transparency; cost fields added for real-₹-cost estimation -
 * see backend/app/core/pricing.py). `cost_inr` is `null` when `model` has
 * no entry in the backend's rate table (an unrecognised model, or
 * MockAIClient's "mock") - never a fabricated 0. `cost_estimated` is true
 * only for MAI-Image-2.6, whose real per-image cost can't be computed
 * exactly from this app's own data (see pricing.py's own docstring). */
export interface AdminModelUsageRecord {
  kind: string;
  purpose: string;
  model: string;
  provider: string;
  seconds: number;
  input_tokens: number;
  output_tokens: number;
  megapixels: number;
  retries: number;
  failed: boolean;
  used_fallback: boolean;
  timestamp: string;
  cost_inr: number | null;
  cost_estimated: boolean;
}

/** Mirrors AdminModelUsageResponse. `job_id` is null when this course has
 * never had a recorded generation run at all - distinct from a run that
 * made zero real AI calls, where `calls` is `[]` but `job_id` is set.
 * `by_model_inr`/`total_cost_inr` are a real sum of only the calls the
 * backend could price - `has_unpriced_models` says plainly when that sum
 * left something out, rather than presenting it as if it covered every
 * call. `has_estimated_models` flags that at least one included call (always
 * MAI-Image-2.6, if present) used a documented approximation, not an exact
 * rate. */
export interface AdminModelUsageResponse {
  course_id: string;
  job_id: string | null;
  run_state: string | null;
  run_created_at: string | null;
  calls: AdminModelUsageRecord[];
  by_model_inr: Record<string, number>;
  total_cost_inr: number;
  has_unpriced_models: boolean;
  has_estimated_models: boolean;
}

/** Takes the course's own `course_id` (e.g. "crs_abc123"), NOT its database
 * `id` (UUID) - this one admin endpoint's path parameter is the string
 * course_id, unlike GET /admin/courses/{id} which takes the UUID. Passing
 * the UUID here silently 404s instead of erroring loudly, so this is easy
 * to get wrong - see backend/app/api/admin.py's admin_course_model_usage. */
export function getAdminCourseModelUsage(courseId: string): Promise<AdminModelUsageResponse> {
  return request<AdminModelUsageResponse>(`/admin/courses/${courseId}/model-usage`);
}

// --- Dynamic roles/permissions (data-driven RBAC) ---------------------------

/** Mirrors backend/app/schemas/roles.py's RoleOut. `is_system` roles
 * (the 7 built-in ones) cannot be deleted or deactivated, but their
 * permissions stay fully editable like any other role. `task_stage_count`
 * is an informational, read-only cross-reference: how many TaskType
 * stages currently name this role as responsible - not a hard
 * constraint, a purely organizational role can legitimately have none. */
export interface AdminRole {
  id: string;
  slug: string;
  name: string;
  description: string;
  is_system: boolean;
  is_active: boolean;
  permissions: string[];
  task_stage_count: number;
  created_at: string;
  updated_at: string;
}

/** Mirrors backend/app/schemas/roles.py's PermissionOut - the fixed,
 * code-aware catalog an admin picks from when building a role. */
export interface AdminPermission {
  id: string;
  slug: string;
  name: string;
  description: string;
}

export interface CreateRoleRequest {
  slug: string;
  name: string;
  description?: string;
  permission_slugs?: string[];
}

export interface UpdateRoleRequest {
  name?: string;
  description?: string;
  is_active?: boolean;
  /** Full replace, not a diff - submit the role's complete current set. */
  permission_slugs?: string[];
}

export function listAdminRoles(): Promise<AdminRole[]> {
  return request<AdminRole[]>("/admin/roles");
}

export function listAdminPermissions(): Promise<AdminPermission[]> {
  return request<AdminPermission[]>("/admin/permissions");
}

/** SUPER_ADMIN only. */
export function createAdminRole(body: CreateRoleRequest): Promise<AdminRole> {
  return request<AdminRole>("/admin/roles", { method: "POST", body });
}

/** SUPER_ADMIN only. */
export function updateAdminRole(roleId: string, body: UpdateRoleRequest): Promise<AdminRole> {
  return request<AdminRole>(`/admin/roles/${roleId}`, { method: "PATCH", body });
}

// --- Unified audit trail -----------------------------------------------------

export type AuditCategory = "admin" | "event" | "security";

/** Mirrors backend/app/schemas/audit_trail.py's AuditLogEntryOut. */
export interface AdminAuditLogEntry {
  id: string;
  category: AuditCategory;
  action: string;
  actor_id: string | null;
  actor_email: string | null;
  target_type: string | null;
  target_id: string | null;
  ip_address: string | null;
  user_agent: string | null;
  detail: Record<string, unknown>;
  created_at: string;
}

export interface AdminAuditLogListResponse {
  entries: AdminAuditLogEntry[];
  total: number;
  limit: number;
  offset: number;
}

export interface AdminAuditLogListOptions {
  category?: AuditCategory;
  action?: string;
  actor_id?: string;
  actor_email?: string;
  target_type?: string;
  target_id?: string;
  limit?: number;
  offset?: number;
}

export function listAdminAuditLog(
  options: AdminAuditLogListOptions = {},
): Promise<AdminAuditLogListResponse> {
  const query: Record<string, string | number | boolean | undefined> = { ...options };
  return request<AdminAuditLogListResponse>("/admin/audit", { query });
}
