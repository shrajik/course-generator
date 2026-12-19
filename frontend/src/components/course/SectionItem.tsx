"use client";

import { useEffect, useRef, useState } from "react";
import { ChevronDown, ChevronRight, GripVertical, Pencil, Plus, Trash2 } from "lucide-react";
import { IconButton } from "@/components/ui/IconButton";
import { cn } from "@/lib/utils/cn";
import type { TocSection } from "@/lib/types/course";
import type { SectionDragState } from "./ChapterItem";

interface SectionItemProps {
  section: TocSection;
  /** Path within this chapter's own `sections` tree - `[]` addresses no
   * node on its own; each entry here is one level deeper. */
  path: number[];
  label: string;
  /** How many more levels of children this node may still gain - 0 means
   * this node is already at the deepest allowed depth (no "Add child"). */
  remainingDepth: number;
  drag: SectionDragState | null;
  dropTarget: SectionDragState | null;
  onRename: (path: number[], title: string) => void;
  onDelete: (path: number[]) => void;
  onAddChild: (path: number[]) => void;
  onDragStart: (state: SectionDragState) => void;
  onDragOver: (state: SectionDragState, event: React.DragEvent) => void;
  onDrop: () => void;
  onDragEnd: () => void;
}

export function SectionItem({
  section,
  path,
  label,
  remainingDepth,
  drag,
  dropTarget,
  onRename,
  onDelete,
  onAddChild,
  onDragStart,
  onDragOver,
  onDrop,
  onDragEnd,
}: SectionItemProps) {
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(section.title);
  const [expanded, setExpanded] = useState(true);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => setValue(section.title), [section.title]);
  useEffect(() => {
    if (editing) inputRef.current?.select();
  }, [editing]);

  const commit = () => {
    const next = value.trim();
    onRename(path, next || section.title);
    if (!next) setValue(section.title);
    setEditing(false);
  };

  const samePath = (a: number[], b: number[]) => a.length === b.length && a.every((v, i) => v === b[i]);
  const dragging = drag !== null && samePath(drag.path, path);
  const dropBefore = dropTarget !== null && samePath(dropTarget.path, path) && !dragging;
  const indentPx = 20 + path.length * 16;

  return (
    <div>
      <div
        draggable={!editing}
        onDragStart={(event) => {
          event.stopPropagation();
          onDragStart({ path });
        }}
        onDragOver={(event) => {
          event.preventDefault();
          event.stopPropagation();
          onDragOver({ path }, event);
        }}
        onDrop={(event) => {
          event.preventDefault();
          event.stopPropagation();
          onDrop();
        }}
        onDragEnd={onDragEnd}
        style={{ paddingLeft: indentPx }}
        className={cn(
          "group flex items-center gap-2 border-t border-line bg-white py-2 pr-2.5",
          dragging && "dragging",
          dropBefore && "border-t-2 border-t-brand-500",
        )}
      >
        <button
          type="button"
          onClick={() => setExpanded((e) => !e)}
          className={cn(
            "shrink-0 text-ink-300 transition-colors hover:text-ink-500",
            section.sections.length === 0 && "invisible",
          )}
          aria-label={expanded ? "Collapse" : "Expand"}
        >
          {expanded ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
        </button>
        <GripVertical
          size={13}
          className="shrink-0 cursor-grab text-ink-300 active:cursor-grabbing"
          aria-hidden
        />
        <span className="w-10 shrink-0 text-[11.5px] font-medium tabular-nums text-ink-400">
          {label}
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
                setValue(section.title);
                setEditing(false);
              }
            }}
            aria-label="Section title"
            className="min-w-0 flex-1 rounded-[6px] border border-brand-300 bg-white px-1.5 py-0.5 text-[12.5px] text-ink outline-none ring-2 ring-brand-100"
          />
        ) : (
          <button
            type="button"
            onDoubleClick={() => setEditing(true)}
            className="min-w-0 flex-1 truncate text-left text-[12.5px] text-ink-700"
            title={section.title}
          >
            {section.title}
          </button>
        )}

        <div className="flex shrink-0 items-center gap-0.5">
          {remainingDepth > 0 ? (
            <IconButton
              aria-label={`Add child under ${section.title}`}
              onClick={() => onAddChild(path)}
              className="h-6 w-6"
            >
              <Plus size={12} />
            </IconButton>
          ) : null}
          <IconButton
            aria-label={`Rename ${section.title}`}
            onClick={() => setEditing(true)}
            className="h-6 w-6"
          >
            <Pencil size={12} />
          </IconButton>
          <IconButton
            tone="danger"
            aria-label={`Delete ${section.title}`}
            onClick={() => onDelete(path)}
            className="h-6 w-6"
          >
            <Trash2 size={12} />
          </IconButton>
        </div>
      </div>

      {expanded
        ? section.sections.map((child, childIndex) => (
            <SectionItem
              key={childIndex}
              section={child}
              path={[...path, childIndex]}
              label={`${label}.${childIndex + 1}`}
              remainingDepth={remainingDepth - 1}
              drag={drag}
              dropTarget={dropTarget}
              onRename={onRename}
              onDelete={onDelete}
              onAddChild={onAddChild}
              onDragStart={onDragStart}
              onDragOver={onDragOver}
              onDrop={onDrop}
              onDragEnd={onDragEnd}
            />
          ))
        : null}
    </div>
  );
}
