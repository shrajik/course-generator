"use client";

import { useEffect, useRef, useState } from "react";
import { ChevronDown, ChevronUp, GripVertical, Pencil, Plus, Trash2 } from "lucide-react";
import { IconButton } from "@/components/ui/IconButton";
import { cn } from "@/lib/utils/cn";
import type { TocItem } from "@/lib/types/course";
import { SectionItem } from "./SectionItem";

/** A node being dragged/hovered within one chapter's own section tree -
 * `path` addresses it the same way lib/utils/toc.ts's helpers do. */
export interface SectionDragState {
  path: number[];
}

export type DragState =
  | { kind: "chapter"; index: number }
  | { kind: "section"; chapterIndex: number; path: number[] };

interface ChapterItemProps {
  chapter: TocItem;
  index: number;
  expanded: boolean;
  /** How many more levels of children a top-level section may still gain -
   * `maxSectionDepth(tocLevel) - 1` (0 at 3-Level, so sections can have
   * subsections but no topics). */
  sectionRemainingDepth: number;
  drag: DragState | null;
  dropTarget: DragState | null;
  onToggle: () => void;
  onRename: (title: string) => void;
  onDelete: () => void;
  onAddSectionChild: (path: number[]) => void;
  onRenameSection: (path: number[], title: string) => void;
  onDeleteSection: (path: number[]) => void;
  onDragStart: (state: DragState) => void;
  onDragOver: (state: DragState) => void;
  onDrop: () => void;
  onDragEnd: () => void;
}

export function ChapterItem({
  chapter,
  index,
  expanded,
  sectionRemainingDepth,
  drag,
  dropTarget,
  onToggle,
  onRename,
  onDelete,
  onAddSectionChild,
  onRenameSection,
  onDeleteSection,
  onDragStart,
  onDragOver,
  onDrop,
  onDragEnd,
}: ChapterItemProps) {
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(chapter.title);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => setValue(chapter.title), [chapter.title]);
  useEffect(() => {
    if (editing) inputRef.current?.select();
  }, [editing]);

  const commit = () => {
    const next = value.trim();
    onRename(next || chapter.title);
    if (!next) setValue(chapter.title);
    setEditing(false);
  };

  const isDragging = drag?.kind === "chapter" && drag.index === index;
  const isChapterDropTarget =
    dropTarget?.kind === "chapter" && dropTarget.index === index && !isDragging;

  // Section-level drag state is scoped to THIS chapter only - a drag that
  // started in a different chapter must never show as "dragging"/"drop
  // here" inside this one.
  const sectionDrag: SectionDragState | null =
    drag?.kind === "section" && drag.chapterIndex === index ? { path: drag.path } : null;
  const sectionDropTarget: SectionDragState | null =
    dropTarget?.kind === "section" && dropTarget.chapterIndex === index
      ? { path: dropTarget.path }
      : null;

  const samePath = (a: number[], b: number[]) => a.length === b.length && a.every((v, i) => v === b[i]);

  const handleSectionDragOver = (state: SectionDragState) => {
    // Restricted to reordering siblings under the SAME parent path only -
    // a drop target whose parent differs from the dragged node's own
    // parent is silently ignored, never accepted as a re-parent.
    if (!sectionDrag) return;
    const dragParent = sectionDrag.path.slice(0, -1);
    const targetParent = state.path.slice(0, -1);
    if (samePath(dragParent, targetParent)) {
      onDragOver({ kind: "section", chapterIndex: index, path: state.path });
    }
  };

  return (
    <div
      className={cn(
        "overflow-hidden rounded-card border bg-white transition-colors",
        isChapterDropTarget ? "border-brand-500" : "border-line",
        isDragging && "dragging",
      )}
      onDragOver={(event) => {
        event.preventDefault();
        if (drag?.kind === "chapter") onDragOver({ kind: "chapter", index });
      }}
      onDrop={(event) => {
        event.preventDefault();
        onDrop();
      }}
    >
      <div
        draggable={!editing}
        onDragStart={(event) => {
          event.dataTransfer.effectAllowed = "move";
          onDragStart({ kind: "chapter", index });
        }}
        onDragEnd={onDragEnd}
        className="flex items-center gap-2.5 px-2.5 py-2.5"
      >
        <GripVertical
          size={14}
          className="shrink-0 cursor-grab text-ink-300 active:cursor-grabbing"
          aria-hidden
        />
        <span className="w-5 shrink-0 text-[12px] font-semibold tabular-nums text-ink-400">
          {String(index + 1).padStart(2, "0")}
        </span>

        {editing ? (
          <input
            ref={inputRef}
            value={value}
            onChange={(event) => setValue(event.target.value)}
            onBlur={commit}
            onKeyDown={(event) => {
              if (event.key === "Enter") commit();
              if (event.key === "Escape") {
                setValue(chapter.title);
                setEditing(false);
              }
            }}
            aria-label="Chapter title"
            className="min-w-0 flex-1 rounded-[6px] border border-brand-300 bg-white px-1.5 py-0.5 text-[13px] font-semibold text-ink outline-none ring-2 ring-brand-100"
          />
        ) : (
          <button
            type="button"
            onClick={onToggle}
            onDoubleClick={() => setEditing(true)}
            className="min-w-0 flex-1 truncate text-left text-[13px] font-semibold text-ink"
            title={`${chapter.title} — click to expand, double-click to rename`}
          >
            {chapter.title}
          </button>
        )}

        <div className="flex shrink-0 items-center gap-0.5">
          {/* Root-cause fix for a real, confirmed bug ("chapter name is
              not editable"): renaming only ever worked via an undiscoverable
              double-click, with no visible affordance at all - unlike
              SectionItem's own identical rename flow, which already has
              this exact button right next to its own Delete icon. */}
          <IconButton
            aria-label={`Rename ${chapter.title}`}
            onClick={() => setEditing(true)}
          >
            <Pencil size={13} />
          </IconButton>
          <IconButton
            aria-label={expanded ? "Collapse chapter" : "Expand chapter"}
            onClick={onToggle}
          >
            {expanded ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
          </IconButton>
          <IconButton
            tone="danger"
            aria-label={`Delete ${chapter.title}`}
            onClick={onDelete}
          >
            <Trash2 size={13} />
          </IconButton>
        </div>
      </div>

      {expanded ? (
        <div>
          {chapter.sections.map((section, sectionIndex) => (
            <SectionItem
              key={sectionIndex}
              section={section}
              path={[sectionIndex]}
              label={`${index + 1}.${sectionIndex + 1}`}
              remainingDepth={sectionRemainingDepth}
              drag={sectionDrag}
              dropTarget={sectionDropTarget}
              onRename={onRenameSection}
              onDelete={onDeleteSection}
              onAddChild={onAddSectionChild}
              onDragStart={(state) => onDragStart({ kind: "section", chapterIndex: index, path: state.path })}
              onDragOver={(state, event) => {
                event.stopPropagation();
                handleSectionDragOver(state);
              }}
              onDrop={onDrop}
              onDragEnd={onDragEnd}
            />
          ))}

          <button
            type="button"
            onClick={() => onAddSectionChild([])}
            className="flex w-full items-center gap-1.5 border-t border-line px-2.5 py-2 pl-9 text-[12px] font-medium text-brand-600 transition-colors hover:bg-brand-50"
          >
            <Plus size={12} />
            Add section
          </button>
        </div>
      ) : null}
    </div>
  );
}
