"use client";

import { EditableText } from "./EditableText";
import { Caption, readText } from "./parts";
import { asStringArray } from "@/lib/editor/blocks";
import type { TableRow } from "@/lib/types/document";
import type { BlockViewProps } from "./types";

export function TableBlock({ block, editable, onEdit }: BlockViewProps) {
  const columns = asStringArray(block.content.columns);
  const rows = Array.isArray(block.content.rows) ? (block.content.rows as TableRow[]) : [];
  const border = block.style.border_color ?? "#E2E8F0";
  const headerBg = block.style.accent_color ?? "#F1F5F9";

  return (
    <div>
      <table
        className="w-full border-separate border-spacing-0 rounded-[10px] overflow-hidden text-left"
        style={{ border: `1px solid ${border}` }}
      >
        {columns.length > 0 ? (
          <thead>
            <tr>
              {columns.map((column, index) => (
                <th
                  key={index}
                  className="px-3.5 py-2.5 align-top font-bold"
                  style={{ background: headerBg, borderBottom: `2px solid ${border}` }}
                >
                  <EditableText
                    as="span"
                    value={column}
                    editable={editable}
                    multiline={false}
                    onCommit={(value) => onEdit(`columns.${index}`, value)}
                  />
                </th>
              ))}
            </tr>
          </thead>
        ) : null}
        <tbody>
          {rows.map((row, rowIndex) => (
            <tr
              key={rowIndex}
              style={rowIndex % 2 === 1 ? { background: `color-mix(in srgb, ${border} 12%, transparent)` } : undefined}
            >
              {asStringArray(row?.cells).map((cell, cellIndex) => (
                <td
                  key={cellIndex}
                  className="px-3.5 py-2.5 align-top"
                  style={rowIndex === rows.length - 1 ? undefined : { borderBottom: `1px solid ${border}` }}
                >
                  <EditableText
                    as="span"
                    value={cell}
                    editable={editable}
                    onCommit={(value) =>
                      onEdit(`rows.${rowIndex}.cells.${cellIndex}`, value)
                    }
                  />
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      <Caption
        text={readText(block.content, "caption")}
        editable={editable}
        onCommit={(value) => onEdit("caption", value)}
      />
    </div>
  );
}
