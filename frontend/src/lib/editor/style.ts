/**
 * Turns a block's `style` into CSS.
 *
 * The rules mirror backend/app/render/html_renderer.py so the canvas is a
 * faithful preview of the exported PDF: panel-like blocks paint their
 * background/border chrome, text blocks only carry typography, and code puts its
 * chrome on an inner panel so the caption stays readable.
 */

import type { CSSProperties } from "react";
import type { Block, BlockStyle, BlockType } from "@/lib/types/document";

export const PANEL_TYPES: BlockType[] = [
  "callout",
  "tip",
  "warning",
  "quiz",
  "exercise",
  "challenge",
  "case_study",
  "summary",
  "learning_objectives",
  "reflection",
  "story",
  "image",
];

export function isPanel(type: BlockType): boolean {
  return PANEL_TYPES.includes(type);
}

export function typography(style: BlockStyle): CSSProperties {
  const css: CSSProperties = {};
  if (style.font_family) css.fontFamily = style.font_family;
  if (style.font_size) css.fontSize = `${style.font_size}px`;
  if (style.font_weight) css.fontWeight = style.font_weight;
  if (style.line_height) css.lineHeight = style.line_height;
  if (style.color) css.color = style.color;
  if (style.align) css.textAlign = style.align;
  if (style.italic) css.fontStyle = "italic";
  if (style.letter_spacing) css.letterSpacing = `${style.letter_spacing}px`;
  return css;
}

/** Style for the absolutely positioned box on the canvas. */
export function blockBoxStyle(block: Block): CSSProperties {
  const { layout, style, type } = block;
  const css: CSSProperties = {
    position: "absolute",
    left: layout.x,
    top: layout.y,
    width: layout.width,
    minHeight: layout.height,
    zIndex: layout.z_index || undefined,
  };

  if (type === "code" || type === "code_cell") return css; // chrome lives on the inner panel

  Object.assign(css, typography(style));

  if (isPanel(type)) {
    if (style.background) css.background = style.background;
    if (style.border_color) {
      css.border = `${style.border_width ?? 1}px solid ${style.border_color}`;
    }
    if (style.border_radius) css.borderRadius = `${style.border_radius}px`;
    if (style.padding) css.padding = `${style.padding}px`;
  } else if (style.background) {
    css.background = style.background;
  }

  if (type === "image") css.overflow = "hidden";
  return css;
}

/** Chrome for the dark code panel. */
export function codePanelStyle(style: BlockStyle): CSSProperties {
  return {
    background: style.background ?? "#0F172A",
    color: style.color ?? "#E2E8F0",
    fontFamily: style.font_family ?? "var(--font-mono, JetBrains Mono, monospace)",
    fontSize: `${style.font_size ?? 12.5}px`,
    lineHeight: style.line_height ?? 1.5,
    borderRadius: `${style.border_radius ?? 10}px`,
    padding: `${style.padding ?? 16}px`,
    border: style.border_color
      ? `${style.border_width ?? 1}px solid ${style.border_color}`
      : undefined,
  };
}

export function accentColor(block: Block, fallback = "#C15F3C"): string {
  return block.style.accent_color ?? fallback;
}

/** Reserved height for the picture itself, matching the backend estimator. */
export const MAX_IMAGE_HEIGHT = 430;
/** Mirrors MAX_DIAGRAM_IMAGE_HEIGHT: a page's content height less 100px. */
export const MAX_DIAGRAM_IMAGE_HEIGHT = 863;
/** Kinds that manage their own height (see backend _UNCAPPED_IMAGE_KINDS). */
const UNCAPPED_IMAGE_KINDS = new Set(["concept_experience", "toc"]);
export const DEFAULT_IMAGE_ASPECT = 0.5625;

/** Mirrors MISSING_IMAGE_BOX_HEIGHT: a failed picture is a one-line strip. */
export const MISSING_IMAGE_HEIGHT = 36;

/** Mirrors image_generation_failed: no file, and either a technical error or
 * a QA-exhaustion omission recorded (production-readiness audit fix -
 * `omitted_after_qa_failure` was missing here, so a QA-withheld block -
 * `error` unset by design, see ImageService.generate_for_block's
 * `image_withheld_after_qa_failure` path - fell through to ordinary
 * aspect-ratio sizing with no real width/height instead of this compact
 * placeholder, even though the backend/PDF side already handled it
 * correctly via this exact same two-field check). */
export function imageGenerationFailed(block: Block): boolean {
  return (
    block.type === "image" &&
    block.content.kind !== "toc" &&
    !block.content.path &&
    Boolean(block.content.error || block.content.omitted_after_qa_failure)
  );
}

/** Rough wrap estimate for a caption below an image box - mirrors the
 * backend's own `caption_height` closely enough for the live canvas (the
 * PDF export is the pixel-accurate source of truth; this only decides how
 * much of a manually-grown block's height counts as the picture vs the
 * caption below it - see imageBoxHeight's own resize-override comment). */
function estimatedCaptionHeight(block: Block): number {
  const captionText = typeof block.content.caption === "string" ? block.content.caption : "";
  if (!captionText) return 0;
  const padding = block.style.padding ?? 0;
  const width = Math.max(1, (block.layout.width || 666) - 2 * padding);
  const fontSize = 12.5;
  const charsPerLine = Math.max(1, Math.floor(width / (fontSize * 0.55)));
  const lines = Math.max(1, Math.ceil(captionText.length / charsPerLine));
  return lines * fontSize * 1.45 + 8;
}

export function imageBoxHeight(block: Block): number {
  if (imageGenerationFailed(block)) return MISSING_IMAGE_HEIGHT;
  const padding = block.style.padding ?? 0;
  const width = (block.layout.width || 666) - 2 * padding;
  const intrinsicWidth = Number(block.content.width) || 0;
  const intrinsicHeight = Number(block.content.height) || 0;
  const aspect =
    intrinsicWidth > 0 && intrinsicHeight > 0
      ? intrinsicHeight / intrinsicWidth
      : DEFAULT_IMAGE_ASPECT;
  const height = width * aspect;
  const kind = String(block.content.kind ?? "");
  if (UNCAPPED_IMAGE_KINDS.has(kind)) return height;
  const illustrationStyle = String(block.content.illustration_style ?? "");
  // A diagram is structured content at a readable size, not a decorative
  // thumbnail: capping it like one drew it tiny inside a box the layout had
  // reserved far taller, leaving hundreds of pixels of blank page.
  const autoCapped =
    kind === "diagram" || illustrationStyle === "textbook"
      ? Math.min(height, MAX_DIAGRAM_IMAGE_HEIGHT)
      : Math.min(height, MAX_IMAGE_HEIGHT);
  // A real, confirmed bug: dragging this block's resize handle, or typing a
  // new number into the Position & Size panel's Height field, writes
  // straight to `block.layout.height` - but this function used to discard
  // that every time, recomputing a fresh width*aspect value re-clamped at
  // the small cap above, so the block only ever grew "a little" no matter
  // how far it was dragged. `layout.height` is the FULL block - picture +
  // caption + padding (mirrors the backend's own `estimate_height` IMAGE
  // branch) - so recover just the picture's share of it, and only let that
  // OVERRIDE the cap, never shrink below it (an untouched block keeps
  // today's exact numbers). Mirrors backend `image_box_height` exactly.
  const isIntro = illustrationStyle === "section_intro";
  const caption = isIntro ? 0 : estimatedCaptionHeight(block);
  const requested = (block.layout.height || 0) - caption - 2 * padding - 8;
  return Math.max(autoCapped, requested);
}
