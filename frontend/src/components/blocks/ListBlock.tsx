"use client";

import { EditableText } from "./EditableText";
import { BlockLabel, EditableList, readText } from "./parts";
import { accentColor } from "@/lib/editor/style";
import type { BlockViewProps } from "./types";

/** Serves `learning_objectives`, `reflection` and the generic `list` block. */
export function ListBlock({ block, editable, onEdit }: BlockViewProps) {
  const intro = readText(block.content, "intro");
  // Only `list` ever sets this - learning_objectives/reflection never do,
  // so they keep their existing bulleted look exactly as before. A plain
  // bold title (not the coloured `BlockLabel`) for `list`, since it is
  // ordinary body content, not a distinct pedagogical callout - matches
  // course.html.j2's own PDF/PPTX rendering of the same block type.
  const isGenericList = block.type === "list";
  const title = readText(block.content, "title");
  const ordered = Boolean(block.content.ordered);
  return (
    <div>
      {isGenericList ? (
        title ? (
          <EditableText
            as="div"
            value={title}
            editable={editable}
            onCommit={(value) => onEdit("title", value)}
            className="mb-1 font-semibold"
          />
        ) : null
      ) : (
        <BlockLabel
          text={title}
          color={accentColor(block)}
          editable={editable}
          onCommit={(value) => onEdit("title", value)}
        />
      )}
      {intro ? (
        <EditableText
          as="div"
          value={intro}
          editable={editable}
          onCommit={(value) => onEdit("intro", value)}
          className="mb-1.5"
        />
      ) : null}
      <EditableList
        content={block.content}
        path="items"
        editable={editable}
        onEdit={onEdit}
        ordered={isGenericList ? ordered : undefined}
      />
    </div>
  );
}
