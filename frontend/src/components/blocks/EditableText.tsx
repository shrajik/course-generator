"use client";

import { useEffect, useRef, useState } from "react";
import { cn } from "@/lib/utils/cn";
import { RichText } from "./RichText";
import { RichTextToolbar, type RichTextCommands } from "./RichTextToolbar";
import { editableDomToRichText, richTextToEditableHtml } from "@/lib/content/richtext";

interface EditableTextProps {
  value: string;
  editable: boolean;
  onCommit: (value: string) => void;
  className?: string;
  style?: React.CSSProperties;
  placeholder?: string;
  as?: "div" | "span" | "p" | "h1" | "h2" | "h3" | "h4" | "li" | "td" | "pre";
  multiline?: boolean;
}

/** Wraps the current selection's contents in a new `<span>` carrying exactly
 * ONE css declaration that `richTextTagForElement` (richtext.ts) knows how to
 * read back - never more than one per span, so the commit-on-blur serializer
 * never has to guess which property "wins" on a single element. Builds the
 * `style` ATTRIBUTE string directly (`setAttribute`), never through
 * `span.style.<prop> = value` (the live CSSOM property): a real, confirmed
 * bug this avoids - Chrome silently re-serializes a hex color assigned that
 * way into `rgb(r, g, b)` the moment it's read back via `getAttribute(
 * "style")`, which then fails `richTextTagForElement`'s/`RichText.tsx`'s own
 * hex-only `SAFE_COLOR` validation and makes the colour vanish on the very
 * next commit - confirmed with a real contentEditable span in Chromium, not
 * assumed. `extractContents` (not `surroundContents`) is used deliberately:
 * the selection's boundaries routinely land partway inside an existing
 * `<b>`/`<span>` (e.g. re-coloring part of an already-bold phrase), which
 * `surroundContents` rejects outright (`InvalidStateError`) but
 * `extractContents` handles unconditionally, whatever the selection shape. */
function wrapSelectionInSpan(declarations: Record<string, string>): void {
  const selection = window.getSelection();
  if (!selection || selection.rangeCount === 0 || selection.isCollapsed) return;
  const range = selection.getRangeAt(0);
  const span = document.createElement("span");
  const cssText = Object.entries(declarations)
    .map(([property, value]) => `${property}:${value}`)
    .join(";");
  span.setAttribute("style", cssText);
  span.appendChild(range.extractContents());
  range.insertNode(span);
  selection.removeAllRanges();
  const after = document.createRange();
  after.selectNodeContents(span);
  selection.addRange(after);
}

function convertSelectionCase(mode: "upper" | "lower" | "title" | "sentence"): void {
  const selection = window.getSelection();
  if (!selection || selection.rangeCount === 0 || selection.isCollapsed) return;
  const range = selection.getRangeAt(0);
  const original = range.toString();
  let converted: string;
  if (mode === "upper") converted = original.toUpperCase();
  else if (mode === "lower") converted = original.toLowerCase();
  else if (mode === "title") {
    converted = original.replace(/\w\S*/g, (word) => word[0].toUpperCase() + word.slice(1).toLowerCase());
  } else {
    converted = original.toLowerCase().replace(/(^\s*\w|[.!?]\s+\w)/g, (m) => m.toUpperCase());
  }
  range.deleteContents();
  range.insertNode(document.createTextNode(converted));
  selection.removeAllRanges();
}

/** Shows the formatting toolbar only while a real (non-collapsed) selection
 * exists inside `ref`'s own node - positioned from the Selection API's own
 * viewport-relative `getBoundingClientRect()`, so it stays correct regardless
 * of the canvas's own pan/zoom/absolute positioning. */
function useSelectionToolbar(ref: React.RefObject<HTMLElement | null>, enabled: boolean) {
  const [position, setPosition] = useState<{ top: number; left: number } | null>(null);

  useEffect(() => {
    if (!enabled) {
      setPosition(null);
      return;
    }
    const onSelectionChange = () => {
      const node = ref.current;
      const selection = window.getSelection();
      if (!node || !selection || selection.rangeCount === 0 || selection.isCollapsed) {
        setPosition(null);
        return;
      }
      const range = selection.getRangeAt(0);
      if (!node.contains(range.commonAncestorContainer)) {
        setPosition(null);
        return;
      }
      const rect = range.getBoundingClientRect();
      if (rect.width === 0 && rect.height === 0) {
        setPosition(null);
        return;
      }
      setPosition({ top: rect.top - 44, left: rect.left });
    };
    document.addEventListener("selectionchange", onSelectionChange);
    return () => document.removeEventListener("selectionchange", onSelectionChange);
  }, [ref, enabled]);

  return position;
}

/**
 * A contentEditable text run. React never re-renders the node while it has
 * focus, which keeps the caret stable; the value is committed on blur.
 *
 * Edit mode mounts `richTextToEditableHtml(value)` (real `<b>`/`<span
 * style="...">` elements, not escaped tag source) so bold/italic/color/size/
 * font formatting is visibly styled while typing, and commits back through
 * `editableDomToRichText`, which reads that same DOM (whatever shape the
 * browser's native editing commands or a paste produced) back into this
 * module's closed tag markup - see richtext.ts for both directions.
 */
export function EditableText({
  value,
  editable,
  onCommit,
  className,
  style,
  placeholder,
  as = "div",
  multiline = true,
}: EditableTextProps) {
  const ref = useRef<HTMLElement>(null);
  const Tag = as as keyof React.JSX.IntrinsicElements;
  const toolbarPosition = useSelectionToolbar(ref, editable);

  useEffect(() => {
    const node = ref.current;
    if (!node) return;
    if (document.activeElement === node) return;
    const html = richTextToEditableHtml(value);
    if (node.innerHTML !== html) node.innerHTML = html;
    // `editable` must be a dependency, not just `value`: the non-editable
    // branch below never attaches `ref` at all, so `ref.current` is null
    // until the component re-renders into the editable branch - the first
    // time that happens, this effect must re-run even though `value`
    // itself hasn't changed, or the freshly-mounted contentEditable node
    // (which renders with no children of its own - this effect is the
    // ONLY thing that ever populates it) stays empty. Root-cause fix for a
    // real, confirmed bug: every block's content appeared blank the
    // moment you entered edit mode, even though the exact same `value`
    // displayed correctly a moment earlier in read-only mode.
  }, [value, editable]);

  const commands: RichTextCommands = {
    toggle: (command) => {
      // Legacy tag output (<b>/<i>/<u>/<strike>/<sup>/<sub>), never a
      // `<span style="font-weight:...">` - keeps editableDomToRichText's
      // own element-shape matching simple and predictable.
      document.execCommand("styleWithCSS", false, "false");
      document.execCommand(command);
    },
    setFontSize: (pt) => wrapSelectionInSpan({ "font-size": `${pt}pt` }),
    setFontFamily: (name) => wrapSelectionInSpan({ "font-family": `"${name}"` }),
    setColor: (hex) => wrapSelectionInSpan({ color: hex }),
    setHighlight: (hex) => wrapSelectionInSpan({ background: hex }),
    clearFormatting: () => document.execCommand("removeFormat"),
    convertCase: convertSelectionCase,
  };

  // Display mode renders the *resolved* content: a `<jargon>` term shows as
  // the term itself with its definition on hover, and richtext markup
  // (`<b>`/`<color>`/etc.) renders as real styled text. Edit mode below keeps
  // the raw source in the DOM, so `onBlur` commits the original markup and
  // the stored document never loses it.
  if (!editable) {
    return (
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      <Tag className={className} style={style} {...({} as any)}>
        <RichText value={value} />
      </Tag>
    );
  }

  return (
    <>
      {toolbarPosition ? (
        <RichTextToolbar top={toolbarPosition.top} left={toolbarPosition.left} commands={commands} />
      ) : null}
      {/* eslint-disable-next-line @typescript-eslint/no-explicit-any */}
      <Tag
        {...({
          ref,
          contentEditable: true,
          suppressContentEditableWarning: true,
          spellCheck: true,
          "data-placeholder": placeholder,
          className: cn("cursor-text focus:bg-brand-50/40", className),
          style,
          onBlur: (event: React.FocusEvent<HTMLElement>) => {
            const next = editableDomToRichText(event.currentTarget);
            if (next !== value) onCommit(next);
          },
          onKeyDown: (event: React.KeyboardEvent<HTMLElement>) => {
            if (event.key === "Escape") {
              event.currentTarget.innerHTML = richTextToEditableHtml(value);
              event.currentTarget.blur();
              return;
            }
            if (event.key === "Enter" && !multiline) {
              event.preventDefault();
              event.currentTarget.blur();
            }
            // Keep editor shortcuts from firing while typing.
            event.stopPropagation();
          },
          onPaste: (event: React.ClipboardEvent<HTMLElement>) => {
            event.preventDefault();
            const text = event.clipboardData.getData("text/plain");
            document.execCommand("insertText", false, text);
          },
          // eslint-disable-next-line @typescript-eslint/no-explicit-any
        } as any)}
      />
    </>
  );
}
