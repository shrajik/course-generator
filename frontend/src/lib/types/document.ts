/** Mirrors backend/app/schemas/document.py, blocks.py and patch.py. */

export const BLOCK_TYPES = [
  "heading",
  "paragraph",
  "image",
  "quote",
  "callout",
  "code",
  "code_cell",
  "table",
  "quiz",
  "exercise",
  "case_study",
  "story",
  "tip",
  "warning",
  "summary",
  "divider",
  "learning_objectives",
  "challenge",
  "reflection",
  "list",
] as const;

export type BlockType = (typeof BLOCK_TYPES)[number];

/** A4 at 96 DPI - identical to the backend layout engine. */
export const PAGE_WIDTH = 794;
export const PAGE_HEIGHT = 1123;
export const PAGE_MARGIN_X = 64;
export const CONTENT_WIDTH = PAGE_WIDTH - 2 * PAGE_MARGIN_X;

export type TextAlign = "left" | "center" | "right" | "justify";

export interface BlockStyle {
  font_family?: string | null;
  font_size?: number | null;
  font_weight?: number | null;
  line_height?: number | null;
  color?: string | null;
  background?: string | null;
  border_color?: string | null;
  border_radius?: number | null;
  border_width?: number | null;
  padding?: number | null;
  align?: TextAlign | null;
  italic?: boolean | null;
  letter_spacing?: number | null;
  accent_color?: string | null;
  [key: string]: unknown;
}

export interface BlockLayout {
  x: number;
  y: number;
  width: number;
  height: number;
  z_index: number;
  [key: string]: unknown;
}

export interface BlockMeta {
  chapter_id?: string | null;
  chapter_number?: number | null;
  section_key?: string | null;
  origin?: string;
  continued?: boolean;
  updated_at?: string | null;
  // Recomputed fresh by the backend on every document load - see
  // app.course.document.figure_numbering. null for any block that isn't a
  // numbered figure.
  figure_number?: string | null;
  [key: string]: unknown;
}

/** Content is intentionally loose: the shape depends on `type`. */
export type BlockContent = Record<string, unknown>;

export interface Block {
  id: string;
  type: BlockType;
  content: BlockContent;
  style: BlockStyle;
  layout: BlockLayout;
  meta: BlockMeta;
}

export interface PageSize {
  width: number;
  height: number;
}

export interface Page {
  id: string;
  page_number: number;
  size: PageSize;
  background: string | null;
  kind: "cover" | "toc" | "content" | string;
  blocks: Block[];
}

/** Mirrors backend/app/schemas/document.py's SourceRecord - one deduplicated
 * external source, with every chapter that cited it. */
export interface DocumentSource {
  title: string;
  url: string;
  note: string;
  chapter_ids: string[];
}

export interface DocumentMeta {
  audience: string;
  template_name: string;
  chapter_ids: string[];
  theme: Record<string, unknown>;
  generated_with: string;
  sources: DocumentSource[];
}

export interface CourseDocument {
  document_id: string;
  course_id: string;
  course_title: string;
  template_id: string;
  version: number;
  created_at: string;
  updated_at: string;
  meta: DocumentMeta;
  pages: Page[];
}

// --- typed views over `content` --------------------------------------------

export interface QuizQuestion {
  question: string;
  kind: string;
  options: string[];
  answer: string;
  explanation: string;
}

export interface TableRow {
  cells: string[];
}

// --- patches ---------------------------------------------------------------

export type PatchOperationType =
  | "update_block"
  | "delete_block"
  | "insert_block"
  | "replace_block"
  | "replace_image"
  | "update_style";

export interface NewBlockPayload {
  type: BlockType;
  content: BlockContent;
  style: BlockStyle;
}

export type PatchOperation =
  | {
      type: "update_block";
      block_id: string;
      content?: BlockContent | null;
      style?: BlockStyle | null;
      layout?: Partial<BlockLayout> | null;
    }
  | { type: "delete_block"; block_id: string }
  | {
      type: "insert_block";
      block: NewBlockPayload;
      after_block_id?: string | null;
      before_block_id?: string | null;
      page_number?: number | null;
    }
  | { type: "replace_block"; block_id: string; block: NewBlockPayload }
  | {
      type: "replace_image";
      block_id: string;
      prompt: string;
      caption?: string | null;
      alt?: string | null;
    }
  | { type: "update_style"; block_id: string; style: BlockStyle };

export interface DocumentPatch {
  operations: PatchOperation[];
  reasoning: string;
  notes: string;
}

export interface AiEditRequest {
  selected_block_ids: string[];
  instruction: string;
  apply?: boolean;
  regenerate_images?: boolean;
}

export interface AiEditResponse {
  document_id: string;
  version: number;
  applied: boolean;
  patch: DocumentPatch;
  applied_operations: string[];
  rejected_operations: Array<{ type: string; block_id: string | null; reason: string }>;
  images_failed: string[];
  // Per-block_id list of content keys that actually changed value for an
  // `update_block` operation - a block absent here had no content-key
  // change. See backend AiEditResponse.changed_fields's own docstring.
  changed_fields: Record<string, string[]>;
  pages: number;
}

// --- editable concept_experience visuals ------------------------------------
// Mirrors backend/app/schemas/diagram.py's VisualEntity/VisualStep - loosely
// typed (extra keys passed through) since only entities[].label/properties
// and steps[].label/description are ever edited here; every other field on
// the spec round-trips untouched.

export interface VisualEntitySpec {
  id: string;
  label: string;
  role?: string;
  properties?: Record<string, string>;
  icon?: string;
  color_role?: string;
  [key: string]: unknown;
}

export interface VisualStepSpec {
  id: string;
  label: string;
  description?: string;
  [key: string]: unknown;
}

export interface ConceptVisualSpec {
  representation?: string;
  entities?: VisualEntitySpec[];
  steps?: VisualStepSpec[];
  [key: string]: unknown;
}

export interface UpdateConceptVisualSpecResponse {
  document_id: string;
  version: number;
  block: Block;
}

// --- Edit Visuals (flowchart editor) - the node/edge diagram family --------
// Mirrors backend/app/schemas/diagram.py's DiagramNode/DiagramEdge/DiagramSpec.
// Covers flow_chart/process/cycle/hierarchy/comparison/smart_art/concept_map/
// data_flow_diagram/er_diagram/swimlane - never "graph" (no discrete nodes/
// edges to edit this way) or "schematic" (permanently retired).

export interface DiagramNode {
  id: string;
  label: string;
  detail?: string;
  level?: number;
  shape_role?: string;
  parent_id?: string;
  lane?: string;
  /** "" (default) = auto-detected from in/out-degree + label text, same as
   * before this field existed. One of "start"/"process"/"decision"/"end"
   * overrides it explicitly. Ignored (decision always wins) for a node with
   * 2+ outgoing edges - see diagram_renderer.role_of's own ordering. */
  role?: string;
  /** "" (default, or anything that isn't a real "#rgb"/"#rrggbb" hex)
   * keeps the role's fixed default colour pair. */
  color?: string;
  /** flow_chart/process/decision_tree only (process/decision shapes): a
   * manual pixel override of this one node's own box size, set by
   * FlowchartEditor's per-shape drag-resize - undefined (default) keeps
   * the renderer's own auto-fit size exactly as before this field
   * existed. See diagram.py's DiagramNode.width/height and
   * diagram_renderer.py's _clamp_node_size_override. */
  width?: number;
  height?: number;
  /** Same shapes/kinds as width/height above, same editor-only
   * provenance (set by FlowchartEditor's per-shape "Text size" control,
   * never by the writer): a manual override of this one node's own
   * label font size in px - undefined (default) keeps the standard
   * fixed label size exactly as before this field existed. Independent
   * of width/height: growing this alone also auto-grows the node's own
   * box (unless width/height are ALSO set, which then wins for the
   * box's own geometry). See diagram.py's DiagramNode.font_size and
   * diagram_renderer.py's _clamp_node_font_override. */
  font_size?: number;
}

export interface DiagramEdge {
  source: string;
  target: string;
  label?: string;
  /** flow_network only: a manual pixel override of this edge's own
   * genuine-branch condition PILL (never a plain DiagramNode, since the
   * pill is drawn from the edge's own label) - set by FlowchartEditor's
   * per-shape drag-resize, same convention/provenance as DiagramNode's
   * own width/height just above. undefined (default) keeps the pill's
   * own auto-fit-to-its-text size exactly as before this field existed.
   * See diagram.py's DiagramEdge.width/height and diagram_renderer.py's
   * _decision_branch_badge's width_override/height_override. */
  width?: number;
  height?: number;
}

export interface FlowchartSpec {
  kind: string;
  title?: string;
  nodes: DiagramNode[];
  edges: DiagramEdge[];
  /** 1.0 (default) - 1.5. Scales every label/detail/edge-label font across
   * the diagram's shared rendering primitives - see diagram.py's
   * DiagramSpec.label_scale and diagram_renderer.py's _scaled_font_size. */
  label_scale?: number;
  [key: string]: unknown;
}

export interface VisualSpecPreviewResponse {
  svg?: string;
  html?: string;
}

// --- Edit Visuals (image text-overlay editor) -------------------------------
// Mirrors backend/app/schemas/blocks.py's OverlayLabel. A separate, client-
// rendered layer over a text-free "illustration" block - never baked into
// the picture itself, edited through the same block-content mechanism as
// any other field (see ImageBlock.tsx's existing caption `onEdit` call),
// not a dedicated API call like the flowchart editor needs.

export interface OverlayLabel {
  id: string;
  text: string;
  /** 0-100, percentage of the image's own rendered rect (not the outer,
   * possibly letterboxed block box - see ImageBlock.tsx's aspect-ratio
   * wrapper for why these always land on the same picture pixel). */
  x_pct: number;
  y_pct: number;
  style: "title" | "callout" | "label";
  /** "" (default) = the style's own default colour. */
  color?: string;
}
