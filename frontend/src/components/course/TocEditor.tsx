"use client";

import { useMemo, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { ArrowLeft, ArrowRight, CheckCircle2, Plus, Sparkles, XCircle } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { StepHeader } from "@/components/ui/StepHeader";
import { ChapterItem, type DragState } from "./ChapterItem";
import { ImproveTocDialog } from "./ImproveTocDialog";
import { TocSummary } from "./TocSummary";
import { improveToc } from "@/lib/api/courses";
import { ApiError } from "@/lib/api/client";
import { useCourseDraft } from "@/lib/state/course-draft";
import type { ImproveTocResponse, TocItem } from "@/lib/types/course";
import { estimateFromToc } from "@/lib/utils/estimate";
import {
  addChildAtPath,
  maxSectionDepth,
  moveWithinParent,
  removeAtPath,
  resolveImproveTocBase,
  setAtPath,
  toTocItems,
  validateTocStructure,
} from "@/lib/utils/toc";

function move<T>(items: T[], from: number, to: number): T[] {
  const next = [...items];
  const [item] = next.splice(from, 1);
  next.splice(to, 0, item);
  return next;
}

function samePath(a: number[], b: number[]): boolean {
  return a.length === b.length && a.every((v, i) => v === b[i]);
}

export function TocEditor() {
  const router = useRouter();
  const { draft, hydrated, update } = useCourseDraft();

  const [expanded, setExpanded] = useState<Set<number>>(() => new Set([1]));
  const [drag, setDrag] = useState<DragState | null>(null);
  const [dropTarget, setDropTarget] = useState<DragState | null>(null);

  const [dialogOpen, setDialogOpen] = useState(false);
  const [suggestion, setSuggestion] = useState<ImproveTocResponse | null>(null);
  const [improving, setImproving] = useState(false);
  const [improveError, setImproveError] = useState<string | null>(null);
  const [instruction, setInstruction] = useState("");
  const [applyFeedback, setApplyFeedback] = useState<
    { kind: "success" | "error"; message: string } | null
  >(null);
  const applyFeedbackTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const showApplyFeedback = (feedback: { kind: "success" | "error"; message: string }) => {
    if (applyFeedbackTimer.current) clearTimeout(applyFeedbackTimer.current);
    setApplyFeedback(feedback);
    applyFeedbackTimer.current = setTimeout(() => setApplyFeedback(null), 5000);
  };

  const toc = draft.toc;
  const estimate = useMemo(() => estimateFromToc(toc), [toc]);
  // A top-level section is at depth 1 of the chapter's own `sections` tree;
  // it may gain children only while deeper levels are still allowed.
  const sectionRemainingDepth = maxSectionDepth(draft.tocLevel) - 1;

  const setToc = (next: TocItem[]) => update({ toc: next });

  // --- chapter mutations ----------------------------------------------------
  const addChapter = () => {
    setToc([...toc, { title: `New Chapter ${toc.length + 1}`, sections: [], notes: "" }]);
    setExpanded((current) => new Set(current).add(toc.length));
  };

  const renameChapter = (index: number, title: string) =>
    setToc(toc.map((item, i) => (i === index ? { ...item, title } : item)));

  const deleteChapter = (index: number) => setToc(toc.filter((_, i) => i !== index));

  // --- section mutations (any depth, by path within one chapter) -----------
  const addSectionChild = (chapterIndex: number, path: number[]) =>
    setToc(
      toc.map((item, i) =>
        i === chapterIndex ? { ...item, sections: addChildAtPath(item.sections, path) } : item,
      ),
    );

  const renameSection = (chapterIndex: number, path: number[], title: string) =>
    setToc(
      toc.map((item, i) =>
        i === chapterIndex
          ? { ...item, sections: setAtPath(item.sections, path, (node) => ({ ...node, title })) }
          : item,
      ),
    );

  const deleteSection = (chapterIndex: number, path: number[]) =>
    setToc(
      toc.map((item, i) =>
        i === chapterIndex ? { ...item, sections: removeAtPath(item.sections, path) } : item,
      ),
    );

  const toggle = (index: number) =>
    setExpanded((current) => {
      const next = new Set(current);
      if (next.has(index)) next.delete(index);
      else next.add(index);
      return next;
    });

  // --- drag and drop ---------------------------------------------------------
  const handleDrop = () => {
    if (!drag || !dropTarget) {
      setDrag(null);
      setDropTarget(null);
      return;
    }
    if (drag.kind === "chapter" && dropTarget.kind === "chapter") {
      if (drag.index !== dropTarget.index) setToc(move(toc, drag.index, dropTarget.index));
    } else if (
      drag.kind === "section" &&
      dropTarget.kind === "section" &&
      drag.chapterIndex === dropTarget.chapterIndex &&
      // Reordering is restricted to siblings under the same parent path -
      // ChapterItem already enforces this while hovering, re-checked here
      // too since it's the point that actually mutates state.
      samePath(drag.path.slice(0, -1), dropTarget.path.slice(0, -1))
    ) {
      const toIndex = dropTarget.path[dropTarget.path.length - 1];
      setToc(
        toc.map((item, i) =>
          i === drag.chapterIndex
            ? { ...item, sections: moveWithinParent(item.sections, drag.path, toIndex) }
            : item,
        ),
      );
    }
    setDrag(null);
    setDropTarget(null);
  };

  // --- Improve with AI ---------------------------------------------------------
  const handleImprove = async () => {
    setDialogOpen(true);
    setImproving(true);
    setImproveError(null);
    // See resolveImproveTocBase's own docstring: a prior suggestion, once
    // one exists, is the base this regenerate call refines - never the
    // pre-AI original - or a follow-up instruction silently loses whatever
    // the first pass already proposed.
    const baseToc = resolveImproveTocBase(toc, suggestion);
    setSuggestion(null);
    try {
      const response = await improveToc({
        course_title: draft.courseTitle,
        toc: baseToc,
        audience: draft.targetAudience,
        template: draft.template,
        dos: draft.dos,
        donts: draft.donts,
        chapter_count: draft.chapterCount,
        toc_level: draft.tocLevel,
        user_instruction: instruction.trim(),
      });
      setSuggestion(response);
    } catch (caught) {
      setImproveError(
        caught instanceof ApiError ? caught.message : "The AI review could not be completed.",
      );
    } finally {
      setImproving(false);
    }
  };

  const applySuggestion = () => {
    if (!suggestion) return;
    const nextToc = toTocItems(suggestion.suggested_toc);
    // The backend already guarantees suggested_toc has no duplicate/blank
    // titles or over-deep nesting (ImproveTocResponse's own validator) -
    // this re-check is defense-in-depth on the exact object about to be
    // committed, so a broken outline can never silently replace the user's
    // real one and get reported as a success.
    const problems = validateTocStructure(nextToc);
    if (problems.length > 0) {
      showApplyFeedback({
        kind: "error",
        message: `Could not apply these suggestions: ${problems.join(" ")}`,
      });
      return;
    }
    setToc(nextToc);
    setDialogOpen(false);
    setSuggestion(null);
    setInstruction("");
    showApplyFeedback({ kind: "success", message: "Changes applied successfully!" });
  };

  // --- Continue to Review & Generate ---------------------------------------
  /**
   * The course itself isn't created yet - that happens on the Review &
   * Generate screen, once the person has had a chance to see a recap of
   * everything they've set up. `draft` is already persisted to
   * sessionStorage, so the next screen picks it up as-is.
   */
  const handleContinue = () => {
    if (toc.length === 0) return;
    router.push("/review-generate");
  };

  if (!hydrated) return null;

  return (
    <section className="panel p-6">
      <StepHeader
        step={2}
        title="Customize Table of Contents"
        subtitle="Organize your course structure"
      >
        <Button variant="outline" size="sm" onClick={handleImprove}>
          <Sparkles size={13} className="text-brand-600" />
          Improve with AI
        </Button>
        <Button size="sm" onClick={addChapter}>
          <Plus size={13} />
          Add Chapter
        </Button>
      </StepHeader>

      {applyFeedback ? (
        <div
          className={
            "mt-4 flex items-center gap-2 rounded-[10px] border px-3.5 py-2.5 text-[12.5px] " +
            (applyFeedback.kind === "success"
              ? "border-emerald-200 bg-emerald-50 text-emerald-800"
              : "border-red-200 bg-red-50 text-red-800")
          }
        >
          {applyFeedback.kind === "success" ? (
            <CheckCircle2 size={15} className="shrink-0" />
          ) : (
            <XCircle size={15} className="shrink-0" />
          )}
          {applyFeedback.message}
        </div>
      ) : null}

      <div className="mt-6 grid gap-6 lg:grid-cols-[minmax(0,1fr)_212px]">
        <div>
          {toc.length === 0 ? (
            <div className="rounded-card border border-dashed border-line bg-canvas px-6 py-14 text-center">
              <p className="text-[13px] font-medium text-ink">No chapters yet</p>
              <p className="mx-auto mt-1 max-w-sm text-[12.5px] text-ink-500">
                Add chapters manually, or let the AI propose an outline for “
                {draft.courseTitle || "your course"}”.
              </p>
              <div className="mt-4 flex justify-center gap-2">
                <Button size="sm" variant="outline" onClick={handleImprove}>
                  <Sparkles size={13} className="text-brand-600" />
                  Improve with AI
                </Button>
                <Button size="sm" onClick={addChapter}>
                  <Plus size={13} />
                  Add Chapter
                </Button>
              </div>
            </div>
          ) : (
            <div className="space-y-2.5" onDragEnd={() => setDrag(null)}>
              {toc.map((chapter, index) => (
                <ChapterItem
                  key={index}
                  chapter={chapter}
                  index={index}
                  expanded={expanded.has(index)}
                  sectionRemainingDepth={sectionRemainingDepth}
                  drag={drag}
                  dropTarget={dropTarget}
                  onToggle={() => toggle(index)}
                  onRename={(title) => renameChapter(index, title)}
                  onDelete={() => deleteChapter(index)}
                  onAddSectionChild={(path) => addSectionChild(index, path)}
                  onRenameSection={(path, title) => renameSection(index, path, title)}
                  onDeleteSection={(path) => deleteSection(index, path)}
                  onDragStart={setDrag}
                  onDragOver={setDropTarget}
                  onDrop={handleDrop}
                  onDragEnd={() => {
                    setDrag(null);
                    setDropTarget(null);
                  }}
                />
              ))}
            </div>
          )}

          <div className="mt-6 flex items-center justify-between">
            <Button variant="outline" onClick={() => router.push("/")}>
              <ArrowLeft size={14} />
              Back
            </Button>
            <Button onClick={handleContinue} disabled={toc.length === 0}>
              <ArrowRight size={14} />
              Next: Review
            </Button>
          </div>
        </div>

        <TocSummary estimate={estimate} />
      </div>

      <ImproveTocDialog
        open={dialogOpen}
        loading={improving}
        error={improveError}
        suggestion={suggestion}
        currentToc={toc}
        instruction={instruction}
        onInstructionChange={setInstruction}
        onRegenerate={handleImprove}
        onApply={applySuggestion}
        onCancel={() => {
          setDialogOpen(false);
          setSuggestion(null);
          setInstruction("");
        }}
      />
    </section>
  );
}
