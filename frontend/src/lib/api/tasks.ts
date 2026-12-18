import { apiUrl, request, requestForm } from "./client";
import type { Role } from "@/lib/types/auth";
import type {
  AssignableUser,
  Task,
  TaskActionRequest,
  TaskCreate,
  TaskDeliverToClientRequest,
  TaskDetail,
  TaskStats,
  TaskSubmitRequest,
  TaskType,
  TaskTypeCreate,
  TemplateAccessGrant,
} from "@/lib/types/task";

export function listTaskTypes(): Promise<TaskType[]> {
  return request<TaskType[]>("/api/task-types");
}

export function createTaskType(payload: TaskTypeCreate): Promise<TaskType> {
  return request<TaskType>("/api/task-types", { method: "POST", body: payload });
}

export function listUsersByRole(role: Role): Promise<AssignableUser[]> {
  return request<AssignableUser[]>("/api/users/by-role", { query: { role } });
}

export interface TaskListOptions {
  status?: string;
  assigned_to_me?: boolean;
  [key: string]: string | number | boolean | undefined;
}

export function listTasks(options: TaskListOptions = {}): Promise<Task[]> {
  return request<Task[]>("/api/tasks", { query: options });
}

export function getTaskStats(): Promise<TaskStats> {
  return request<TaskStats>("/api/tasks/stats");
}

export function getTask(taskId: string): Promise<TaskDetail> {
  return request<TaskDetail>(`/api/tasks/${taskId}`);
}

export function createTask(payload: TaskCreate): Promise<Task> {
  return request<Task>("/api/tasks", { method: "POST", body: payload });
}

export function updateTask(taskId: string, title: string): Promise<Task> {
  return request<Task>(`/api/tasks/${taskId}`, { method: "PATCH", body: { title } });
}

export function submitTask(taskId: string, payload: TaskSubmitRequest): Promise<Task> {
  return request<Task>(`/api/tasks/${taskId}/submit`, { method: "POST", body: payload });
}

export function actOnTask(taskId: string, payload: TaskActionRequest): Promise<Task> {
  return request<Task>(`/api/tasks/${taskId}/action`, { method: "POST", body: payload });
}

export function deliverToClient(taskId: string, payload: TaskDeliverToClientRequest): Promise<Task> {
  return request<Task>(`/api/tasks/${taskId}/deliver-to-client`, { method: "POST", body: payload });
}

export interface UploadedEvidence {
  id: string;
  original_filename: string;
  size_bytes: number;
}

export function uploadTaskEvidence(taskId: string, file: File): Promise<UploadedEvidence> {
  const form = new FormData();
  form.append("file", file);
  return requestForm<UploadedEvidence>(`/api/tasks/${taskId}/evidence`, form);
}

export function taskEvidenceDownloadUrl(taskId: string, evidenceId: string): string {
  return apiUrl(`/api/tasks/${taskId}/evidence/${evidenceId}/download`);
}

export function listTemplateGrants(templateId: string): Promise<TemplateAccessGrant[]> {
  return request<TemplateAccessGrant[]>(`/api/templates/${templateId}/grants`);
}

export function grantTemplateAccess(templateId: string, userId: string): Promise<TemplateAccessGrant> {
  return request<TemplateAccessGrant>(`/api/templates/${templateId}/grants`, {
    method: "POST",
    body: { user_id: userId },
  });
}

export function revokeTemplateAccess(templateId: string, userId: string): Promise<void> {
  return request<void>(`/api/templates/${templateId}/grants/${userId}`, { method: "DELETE" });
}
