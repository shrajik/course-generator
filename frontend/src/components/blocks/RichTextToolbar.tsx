"use client";

import { useState } from "react";
import {
  Bold,
  Italic,
  Underline,
  Strikethrough,
  Superscript,
  Subscript,
  RemoveFormatting,
  Palette,
  Highlighter,
  CaseSensitive,
} from "lucide-react";
import { cn } from "@/lib/utils/cn";

const FONT_FAMILIES = [
  "Arial",
  "Aptos",
  "Calibri",
  "Times New Roman",
  "Georgia",
  "Verdana",
  "Helvetica",
  "Inter",
  "Roboto",
  "Open Sans",
  "Lato",
  "Poppins",
  "Montserrat",
  "Nunito",
];

const FONT_SIZES = [8, 9, 10, 11, 12, 14, 16, 18, 20, 22, 24, 26, 28, 32, 36, 40, 48, 54, 60, 72];

export interface RichTextCommands {
  /** Toggles a simple on/off execCommand (bold/italic/underline/
   * strikeThrough/superscript/subscript) on the live selection. */
  toggle: (command: "bold" | "italic" | "underline" | "strikeThrough" | "superscript" | "subscript") => void;
  setFontSize: (pt: number) => void;
  setFontFamily: (name: string) => void;
  setColor: (hex: string) => void;
  setHighlight: (hex: string) => void;
  clearFormatting: () => void;
  convertCase: (mode: "upper" | "lower" | "title" | "sentence") => void;
}

/**
 * The selection-anchored formatting toolbar: appears only while a real
 * (non-collapsed) text selection exists inside an editable block (see
 * EditableText's own `useSelectionToolbar`), positioned via `position:
 * fixed` at the selection's own `getBoundingClientRect()` - immune to the
 * canvas's own per-block absolute positioning/zoom, since viewport
 * coordinates from the Selection API already account for all of that.
 *
 * Every button calls `onMouseDown={(e) => e.preventDefault()}` before its
 * `onClick` - without it, the browser would move focus (and collapse the
 * Selection) to the button itself the instant the user's mouse goes down,
 * so by the time `onClick` fired there would be nothing left to format.
 */
export function RichTextToolbar({
  top,
  left,
  commands,
}: {
  top: number;
  left: number;
  commands: RichTextCommands;
}) {
  const [showFontSize, setShowFontSize] = useState(false);
  const [showFontFamily, setShowFontFamily] = useState(false);
  const [showColor, setShowColor] = useState<"text" | "highlight" | null>(null);
  const [showCase, setShowCase] = useState(false);
  const [customSize, setCustomSize] = useState("");

  const stop = (event: React.MouseEvent) => event.preventDefault();

  return (
    <div
      role="toolbar"
      aria-label="Text formatting"
      className="fixed z-50 flex items-center gap-0.5 rounded-[9px] border border-line bg-white p-1 shadow-lg"
      style={{ top, left }}
      onMouseDown={stop}
    >
      <ToolbarButton label="Bold" onClick={() => commands.toggle("bold")}>
        <Bold size={14} />
      </ToolbarButton>
      <ToolbarButton label="Italic" onClick={() => commands.toggle("italic")}>
        <Italic size={14} />
      </ToolbarButton>
      <ToolbarButton label="Underline" onClick={() => commands.toggle("underline")}>
        <Underline size={14} />
      </ToolbarButton>
      <ToolbarButton label="Strikethrough" onClick={() => commands.toggle("strikeThrough")}>
        <Strikethrough size={14} />
      </ToolbarButton>
      <ToolbarButton label="Superscript" onClick={() => commands.toggle("superscript")}>
        <Superscript size={14} />
      </ToolbarButton>
      <ToolbarButton label="Subscript" onClick={() => commands.toggle("subscript")}>
        <Subscript size={14} />
      </ToolbarButton>

      <Divider />

      <Dropdown
        label="Font size"
        open={showFontSize}
        onToggle={() => {
          setShowFontSize((open) => !open);
          setShowFontFamily(false);
          setShowColor(null);
          setShowCase(false);
        }}
        trigger={<span className="px-1 text-[11px] font-medium text-ink-600">Size</span>}
      >
        <div className="flex max-h-48 w-16 flex-col overflow-y-auto">
          {FONT_SIZES.map((size) => (
            <button
              key={size}
              type="button"
              className="px-2 py-1 text-left text-[12px] hover:bg-brand-50"
              onMouseDown={stop}
              onClick={() => {
                commands.setFontSize(size);
                setShowFontSize(false);
              }}
            >
              {size}
            </button>
          ))}
        </div>
        <div className="flex items-center gap-1 border-t border-line p-1.5">
          <input
            type="number"
            min={1}
            max={400}
            value={customSize}
            onChange={(event) => setCustomSize(event.target.value)}
            placeholder="pt"
            className="w-12 rounded border border-line px-1 py-0.5 text-[11px] outline-none focus:border-brand-400"
          />
          <button
            type="button"
            className="rounded bg-brand-600 px-1.5 py-0.5 text-[11px] text-white"
            onMouseDown={stop}
            onClick={() => {
              const size = Number(customSize);
              if (Number.isFinite(size) && size >= 1 && size <= 400) {
                commands.setFontSize(size);
                setShowFontSize(false);
                setCustomSize("");
              }
            }}
          >
            Set
          </button>
        </div>
      </Dropdown>

      <Dropdown
        label="Font family"
        open={showFontFamily}
        onToggle={() => {
          setShowFontFamily((open) => !open);
          setShowFontSize(false);
          setShowColor(null);
          setShowCase(false);
        }}
        trigger={<span className="px-1 text-[11px] font-medium text-ink-600">Font</span>}
      >
        <div className="flex max-h-56 w-36 flex-col overflow-y-auto">
          {FONT_FAMILIES.map((name) => (
            <button
              key={name}
              type="button"
              style={{ fontFamily: name }}
              className="px-2 py-1 text-left text-[12px] hover:bg-brand-50"
              onMouseDown={stop}
              onClick={() => {
                commands.setFontFamily(name);
                setShowFontFamily(false);
              }}
            >
              {name}
            </button>
          ))}
        </div>
      </Dropdown>

      <Divider />

      <Dropdown
        label="Text color"
        open={showColor === "text"}
        onToggle={() => {
          setShowColor((open) => (open === "text" ? null : "text"));
          setShowFontSize(false);
          setShowFontFamily(false);
          setShowCase(false);
        }}
        trigger={<Palette size={14} />}
      >
        <input
          type="color"
          className="h-8 w-8 cursor-pointer border-0 p-0"
          onMouseDown={stop}
          onChange={(event) => commands.setColor(event.target.value)}
        />
      </Dropdown>

      <Dropdown
        label="Highlight color"
        open={showColor === "highlight"}
        onToggle={() => {
          setShowColor((open) => (open === "highlight" ? null : "highlight"));
          setShowFontSize(false);
          setShowFontFamily(false);
          setShowCase(false);
        }}
        trigger={<Highlighter size={14} />}
      >
        <input
          type="color"
          className="h-8 w-8 cursor-pointer border-0 p-0"
          onMouseDown={stop}
          onChange={(event) => commands.setHighlight(event.target.value)}
        />
      </Dropdown>

      <Dropdown
        label="Change case"
        open={showCase}
        onToggle={() => {
          setShowCase((open) => !open);
          setShowFontSize(false);
          setShowFontFamily(false);
          setShowColor(null);
        }}
        trigger={<CaseSensitive size={14} />}
      >
        <div className="flex w-32 flex-col">
          {([
            ["upper", "UPPERCASE"],
            ["lower", "lowercase"],
            ["title", "Title Case"],
            ["sentence", "Sentence case"],
          ] as const).map(([mode, label]) => (
            <button
              key={mode}
              type="button"
              className="px-2 py-1 text-left text-[12px] hover:bg-brand-50"
              onMouseDown={stop}
              onClick={() => {
                commands.convertCase(mode);
                setShowCase(false);
              }}
            >
              {label}
            </button>
          ))}
        </div>
      </Dropdown>

      <Divider />

      <ToolbarButton label="Clear formatting" onClick={() => commands.clearFormatting()}>
        <RemoveFormatting size={14} />
      </ToolbarButton>
    </div>
  );
}

function ToolbarButton({
  label,
  onClick,
  children,
}: {
  label: string;
  onClick: () => void;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      className="flex h-7 w-7 items-center justify-center rounded-[6px] text-ink-600 hover:bg-brand-50 hover:text-brand-700"
      onMouseDown={(event) => event.preventDefault()}
      onClick={onClick}
    >
      {children}
    </button>
  );
}

function Divider() {
  return <div className="mx-0.5 h-5 w-px bg-line" />;
}

function Dropdown({
  label,
  open,
  onToggle,
  trigger,
  children,
}: {
  label: string;
  open: boolean;
  onToggle: () => void;
  trigger: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <div className="relative">
      <button
        type="button"
        aria-label={label}
        title={label}
        className={cn(
          "flex h-7 items-center justify-center rounded-[6px] px-1 text-ink-600 hover:bg-brand-50 hover:text-brand-700",
          open && "bg-brand-50 text-brand-700",
        )}
        onMouseDown={(event) => event.preventDefault()}
        onClick={onToggle}
      >
        {trigger}
      </button>
      {open ? (
        <div className="absolute left-0 top-full z-50 mt-1 rounded-[8px] border border-line bg-white p-1 shadow-lg">
          {children}
        </div>
      ) : null}
    </div>
  );
}
