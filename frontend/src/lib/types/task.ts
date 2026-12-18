import type { Role } from "./auth";

export type ActionKind = "accept" | "return" | "hold";
export type TaskStatus = "ongoing" | "overdue" | "on_hold" | "returned" | "completed" | "cancelled";

export interface TaskTypeStage {
  key: string;
  label: string;
  responsible_role: Role;
  sla_hours: number | null;
  allow_multiple_assignees: boolean;
  require_all_assignees: boolean;
}

export interface TaskType {
  id: string;
  slug: string;
  name: string;
  description: string;
  version: number;
  is_current: boolean;
  is_active: boolean;
  stages: TaskTypeStage[];
  created_by: string | null;
  created_at: string;
  updated_at: string;
}

export interface TaskTypeCreate {
  slug: string;
  name: string;
  description?: string;
  stages: TaskTypeStage[];
}

export interface Task {
  id: string;
  task_type_id: string;
  task_type_name: string;
  course_pk: string | null;
  title: string;
  current_stage_key: string;
  current_stage: TaskTypeStage;
  stages: TaskTypeStage[];
  status: TaskStatus;
  owner_id: string | null;
  template_id: string | null;
  due_at: string | null;
  created_at: string;
  updated_at: string;
  completed_at: string | null;
}

export interface TaskAssignment {
  id: string;
  task_id: string;
  stage_key: string;
  assignee_id: string;
  assigned_by: string | null;
  assigned_at: string;
  action: ActionKind | null;
  actioned_at: string | null;
  comment: string | null;
}

export interface TaskTransition {
  id: string;
  task_id: string;
  from_stage_key: string | null;
  to_stage_key: string | null;
  action: string;
  actor_id: string | null;
  actor_email: string | null;
  comment: string | null;
  created_at: string;
}

export interface TaskEvidence {
  id: string;
  task_id: string;
  transition_id: string | null;
  uploaded_by: string | null;
  file_path: string;
  original_filename: string;
  mime_type: string;
  size_bytes: number;
  created_at: string;
}

export interface TaskDetail extends Task {
  assignments: TaskAssignment[];
  transitions: TaskTransition[];
  evidence: TaskEvidence[];
}

export interface TaskCreate {
  task_type_id: string;
  title: string;
  course_pk?: string | null;
  course_id?: string;
  template_id?: string | null;
}

export interface TaskSubmitRequest {
  assignee_ids: string[];
  comment?: string;
}

export interface TaskActionRequest {
  action: ActionKind;
  comment?: string;
}

export interface TaskDeliverToClientRequest {
  client_email: string;
  note?: string;
}

export interface AssignableUser {
  id: string;
  email: string;
}

export interface TaskStageCount {
  task_type_name: string;
  stage_key: string;
  stage_label: string;
  count: number;
}

export interface TaskAssigneeWorkload {
  assignee_id: string;
  assignee_email: string | null;
  count: number;
}

export interface TaskStats {
  by_stage: TaskStageCount[];
  by_assignee: TaskAssigneeWorkload[];
  overdue_count: number;
  total_open: number;
}

export interface TemplateAccessGrant {
  id: string;
  template_id: string;
  user_id: string;
  user_email: string | null;
  granted_by: string | null;
  granted_at: string;
  revoked_at: string | null;
}
