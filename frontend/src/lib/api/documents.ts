import { apiUrl, request } from "./client";
import type {
  AiEditRequest,
  AiEditResponse,
  ConceptVisualSpec,
  CourseDocument,
  FlowchartSpec,
  UpdateConceptVisualSpecResponse,
  VisualSpecPreviewResponse,
} from "@/lib/types/document";

export function getDocument(documentId: string, signal?: AbortSignal): Promise<CourseDocument> {
  return request<CourseDocument>(`/api/documents/${documentId}`, { signal });
}

export interface ComplianceCheck {
  id: string;
  name: string;
  pass_criterion: string;
  status: "pass" | "fail" | "review";
  note: string;
}

export interface ComplianceReport {
  qa_checks: ComplianceCheck[];
  unresolved_flags: string[];
  accessibility_target: string;
  accessibility_flags: { area: string; severity: "fail" | "review"; message: string; location: string }[];
  asset_requirements: { asset: string; kind: string; location: string; requirement: string; present: boolean }[];
  metadata_schema: "lom" | "dublin_core";
  metadata: Record<string, string | string[]>;
  summary: { pass: number; fail: number; review: number };
  generated_at: string;
}

/** The end-of-course QA / accessibility / metadata report. */
export function getComplianceReport(
  documentId: string,
  schema: "lom" | "dublin_core",
): Promise<ComplianceReport> {
  return request<ComplianceReport>(`/api/documents/${documentId}/compliance?schema=${schema}`);
}

/** Plan documents for the selected design models (ADDIE notes, Kirkpatrick plan). */
export type DesignOutputs = {
  addie?: {
    implementation: {
      sequencing: string;
      modules: { module: string; prerequisite: string; tracking: string }[];
      tracking_note: string;
      rollout_note: string;
    };
    evaluation_summary: Record<string, string>;
  };
  kirkpatrick?: {
    business_goal: string;
    level_1_reaction: { timing: string; questions: string[] };
    level_2_learning: {
      timing: string;
      items: { module: string; objective: string; bloom_level: string; assessment: string }[];
    };
    level_3_behavior: { timing: string; checklist: string[] };
    level_4_results: { timing: string; measure: string; note: string };
    data_sources: { lms_measurable_now: string[]; external_collection: string[]; note: string };
    flags: string[];
  };
};

export function getDesignOutputs(documentId: string): Promise<DesignOutputs> {
  return request<DesignOutputs>(`/api/documents/${documentId}/design-outputs`);
}

/** Companion-deliverable content (job aid, quick-reference card, manager
 * guide) for whichever were requested in the brief. */
export type CompanionDeliverables = {
  job_aid?: { title: string; sections: { chapter: string; checklist: string[]; watch_outs: string[] }[] };
  quick_ref?: { title: string; sections: { chapter: string; key_points: string[] }[] };
  manager_guide?: {
    title: string;
    note: string;
    sections: { chapter: string; coaching_prompts: string[]; scenario_notes: string[] }[];
  };
};

export function getCompanionDeliverables(documentId: string): Promise<CompanionDeliverables> {
  return request<CompanionDeliverables>(`/api/documents/${documentId}/companions`);
}

export function getCourseDocument(courseId: string): Promise<CourseDocument> {
  return request<CourseDocument>(`/api/courses/${courseId}/document`);
}

/** Persist manual editor edits (move/resize/type/insert/delete/style). */
export function saveDocument(
  documentId: string,
  document: CourseDocument,
): Promise<CourseDocument> {
  return request<CourseDocument>(`/api/documents/${documentId}`, {
    method: "PUT",
    body: document,
  });
}

export function aiEdit(
  documentId: string,
  payload: AiEditRequest,
): Promise<AiEditResponse> {
  return request<AiEditResponse>(`/api/documents/${documentId}/ai-edit`, {
    method: "POST",
    body: {
      apply: true,
      regenerate_images: true,
      ...payload,
    },
  });
}

/** Fix a label/description inside a concept_experience visual and get back
 * the re-rendered block - no AI call, instant, and never touches the
 * exported PDF's static rendering contract. */
export function updateConceptVisualSpec(
  documentId: string,
  blockId: string,
  spec: ConceptVisualSpec,
): Promise<UpdateConceptVisualSpecResponse> {
  return request<UpdateConceptVisualSpecResponse>(
    `/api/documents/${documentId}/blocks/${blockId}/visual-spec`,
    { method: "PUT", body: { spec } },
  );
}

/** Edit Visuals (flowchart editor) - fix a node/edge/label/color inside a
 * flow_chart/process/etc. diagram and get back the re-rendered block. No AI
 * call; same PUT endpoint `updateConceptVisualSpec` already hits, since the
 * request/response shape was never kind-specific - this is the same call
 * under the clearer name the flowchart editor uses. */
export function updateDiagramSpec(
  documentId: string,
  blockId: string,
  spec: FlowchartSpec,
): Promise<UpdateConceptVisualSpecResponse> {
  return request<UpdateConceptVisualSpecResponse>(
    `/api/documents/${documentId}/blocks/${blockId}/visual-spec`,
    { method: "PUT", body: { spec } },
  );
}

/** Renders a draft spec exactly as Save would, without persisting anything -
 * the live-preview call the flowchart/concept editor makes on every edit
 * (debounce this client-side). */
export function previewVisualSpec(
  documentId: string,
  blockId: string,
  spec: FlowchartSpec | ConceptVisualSpec,
): Promise<VisualSpecPreviewResponse> {
  return request<VisualSpecPreviewResponse>(
    `/api/documents/${documentId}/blocks/${blockId}/visual-spec/preview`,
    { method: "POST", body: { spec } },
  );
}

/** For a diagram block generated before spec persistence existed: one AI
 * call reconstructing a real, editable spec from the block's own stored
 * brief - never auto-saved, the editor seeds itself from the result. */
export function reconstructDiagramSpec(documentId: string, blockId: string): Promise<FlowchartSpec> {
  return request<FlowchartSpec>(
    `/api/documents/${documentId}/blocks/${blockId}/visual-spec/reconstruct`,
    { method: "POST" },
  );
}

/** Triggers the render without transferring the PDF body - a small JSON
 * response (`{ size_bytes, ... }`), reliable even for a 10+ MB course where
 * downloading the body straight through `fetch()` can have its connection
 * drop mid-transfer (CourseEditor's handleExport pairs this with
 * `exportedPdfDownloadUrl` below for a native, far-more-resilient browser
 * download instead of buffering the whole file through JS). */
export function generateExportedPdf(documentId: string): Promise<{ size_bytes: number }> {
  return request(`/api/documents/${documentId}/export/pdf`, {
    method: "POST",
    query: { download: false },
  });
}

/** The already-exported PDF (see generateExportedPdf, which must be called
 * first - this never regenerates it) as a plain GET URL, meant for a
 * native browser download (an `<a href>` click/`window.open`), not fetch -
 * the OS/browser download manager streams straight to disk and tolerates a
 * mid-transfer connection hiccup fetch().blob() cannot. */
export function exportedPdfDownloadUrl(documentId: string): string {
  return apiUrl(`/api/documents/${documentId}/export/pdf/download`);
}

/** Same request/response shape as generateExportedPdf, for the PPTX export
 * path (backend/app/services/pptx_service.py) - one real PowerPoint deck,
 * one slide per page. */
export function generateExportedPptx(documentId: string): Promise<{ size_bytes: number }> {
  return request(`/api/documents/${documentId}/export/pptx`, {
    method: "POST",
    query: { download: false },
  });
}

/** Same native-browser-download reasoning as exportedPdfDownloadUrl, for the
 * already-exported PPTX. */
export function exportedPptxDownloadUrl(documentId: string): string {
  return apiUrl(`/api/documents/${documentId}/export/pptx/download`);
}

/** Same request/response shape as generateExportedPdf, for the DOCX export
 * path (backend/app/services/docx_service.py) - one real, editable Word
 * document, each block a flowing paragraph/table/image in document order. */
export function generateExportedDocx(documentId: string): Promise<{ size_bytes: number }> {
  return request(`/api/documents/${documentId}/export/docx`, {
    method: "POST",
    query: { download: false },
  });
}

/** Same native-browser-download reasoning as exportedPdfDownloadUrl, for the
 * already-exported DOCX. */
export function exportedDocxDownloadUrl(documentId: string): string {
  return apiUrl(`/api/documents/${documentId}/export/docx/download`);
}

/** API-relative path for a document-relative asset such as "assets/image_001.png". */
export function assetPath(documentId: string, path: string | null | undefined): string | null {
  if (!path) return null;
  const name = path.split("/").pop();
  if (!name) return null;
  return `/api/documents/${documentId}/assets/${name}`;
}

/** Resolve a document-relative asset path such as "assets/image_001.png". */
export function assetUrl(documentId: string, path: string | null | undefined): string | null {
  const relative = assetPath(documentId, path);
  return relative ? apiUrl(relative) : null;
}
