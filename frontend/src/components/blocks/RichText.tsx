"use client";

import { Fragment } from "react";
import { JargonText } from "./JargonText";
import { parseRichText, type RichNode, type RichRun } from "@/lib/content/richtext";

// Mirrors app/render/richtext.py's own `_safe_color`/`_safe_pt`/
// `_safe_font_name` - the same narrow allow-patterns, so a malformed or
// hostile attribute value is silently dropped (the text itself still
// renders) rather than ever producing invalid or unexpected inline CSS.
const SAFE_COLOR = /^#[0-9a-fA-F]{3,8}$|^[a-zA-Z][a-zA-Z0-9]{1,30}$/;
const SAFE_FONT_NAME = /^[A-Za-z0-9 _.,'-]{1,60}$/;

function safeColor(value: string): string | undefined {
  const trimmed = value.trim();
  return SAFE_COLOR.test(trimmed) ? trimmed : undefined;
}

function safePt(value: string): number | undefined {
  const size = Number(value.trim());
  return Number.isFinite(size) && size >= 1 && size <= 400 ? size : undefined;
}

function safeFontName(value: string): string | undefined {
  const trimmed = value.trim();
  return SAFE_FONT_NAME.test(trimmed) ? trimmed : undefined;
}

const SIMPLE_TAG: Record<string, "strong" | "em" | "u" | "s" | "sup" | "sub"> = {
  b: "strong",
  i: "em",
  u: "u",
  s: "s",
  sup: "sup",
  sub: "sub",
};

/**
 * Renders a parsed richtext tree (`parseRichText` - see lib/content/
 * richtext.ts), recursing down to real HTML inline elements/styled spans
 * for formatting, and down to `JargonText` for every leaf text run - so
 * jargon terms, citation markers, links and LaTeX math all keep working
 * exactly as before, both outside AND inside a bold/colored/sized span.
 * Mirrors app/render/richtext.py's `_node_to_html`, so the editor, the PDF
 * export and the PPTX export all render this same markup consistently.
 */
export function RichText({ value }: { value: string }) {
  return <>{renderNodes(parseRichText(value))}</>;
}

function renderNodes(nodes: RichNode[]) {
  return nodes.map((node, index) =>
    typeof node === "string" ? (
      <JargonText key={index} value={node} />
    ) : (
      <RichRunView key={index} node={node} />
    ),
  );
}

function RichRunView({ node }: { node: RichRun }) {
  const children = renderNodes(node.children);
  const Tag = SIMPLE_TAG[node.tag];
  if (Tag) return <Tag>{children}</Tag>;

  switch (node.tag) {
    case "color": {
      const color = safeColor(node.attr);
      return color ? <span style={{ color }}>{children}</span> : <Fragment>{children}</Fragment>;
    }
    case "hl": {
      const color = safeColor(node.attr);
      return color ? <span style={{ background: color }}>{children}</span> : <Fragment>{children}</Fragment>;
    }
    case "size": {
      const pt = safePt(node.attr);
      return pt ? <span style={{ fontSize: `${pt}pt` }}>{children}</span> : <Fragment>{children}</Fragment>;
    }
    case "font": {
      const name = safeFontName(node.attr);
      return name ? <span style={{ fontFamily: `"${name}"` }}>{children}</span> : <Fragment>{children}</Fragment>;
    }
    default:
      return <Fragment>{children}</Fragment>;
  }
}
