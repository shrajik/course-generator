"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { ArrowRight, CheckCircle2, FileText, Layers3, Loader2, Save } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { StepHeader } from "@/components/ui/StepHeader";
import { CoursePreviewArt } from "./CoursePreviewArt";
import { AccessibilityPanel } from "./AccessibilityPanel";
import { BriefDetailsPanel } from "./BriefDetailsPanel";
import { DesignModelsPanel } from "./DesignModelsPanel";
import { LearnerProfilePanel } from "./LearnerProfilePanel";
import { MetadataPanel } from "./MetadataPanel";
import { StyleGuidePanel } from "./StyleGuidePanel";
import { AlwaysOnStandardsCard } from "./AlwaysOnStandardsCard";
import { RuleList } from "./RuleList";
import { improveToc } from "@/lib/api/courses";
import { classifyTemplateType } from "@/lib/api/course-templates";
import { ApiError } from "@/lib/api/client";
import { useCourseDraft } from "@/lib/state/course-draft";
import {
  CONTENT_LEVEL_HELP,
  CONTENT_LEVEL_LABELS,
  LEARNING_APPROACH_OPTIONS,
  LEVEL_OPTIONS,
  type ContentLevel,
  type LearningApproach,
  type TocItem,
  type TocLevel,
} from "@/lib/types/course";
import { countNodesAtDepth, maxSectionDepth, pruneBeyondDepth } from "@/lib/utils/toc";

const CONTENT_LEVELS: ContentLevel[] = [1, 2, 3];

export function CreateCourseForm() {
  const router = useRouter();
  const { draft, hydrated, update } = useCourseDraft();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  // Lowering tocLevel (4 -> 3) while deeper (Topic-level) data already
  // exists must not silently discard it - the switch is held here until
  // the user explicitly confirms the prune (see handleTocLevelChange).
  const [pendingTocLevel, setPendingTocLevel] = useState<{ level: TocLevel; prunedCount: number } | null>(
    null,
  );

  const handleTocLevelChange = (level: TocLevel) => {
    if (level >= draft.tocLevel) {
      update({ tocLevel: level });
      setPendingTocLevel(null);
      return;
    }
    const newMaxDepth = maxSectionDepth(level);
    const prunedCount = draft.toc.reduce(
      (total, item) => total + countNodesAtDepth(item.sections, newMaxDepth),
      0,
    );
    if (prunedCount === 0) {
      update({ tocLevel: level });
      setPendingTocLevel(null);
      return;
    }
    setPendingTocLevel({ level, prunedCount });
  };

  const confirmTocLevelChange = () => {
    if (!pendingTocLevel) return;
    const newMaxDepth = maxSectionDepth(pendingTocLevel.level);
    update({
      tocLevel: pendingTocLevel.level,
      toc: draft.toc.map((item) => ({ ...item, sections: pruneBeyondDepth(item.sections, newMaxDepth) })),
    });
    setPendingTocLevel(null);
  };

  useEffect(() => {
    if (!saved) return;
    const timer = window.setTimeout(() => setSaved(false), 2200);
    return () => window.clearTimeout(timer);
  }, [saved]);

  // A draft persisted before "Level" became a fixed dropdown (or one built
  // by hand) can hold a target_audience string that matches none of the
  // three options - left alone, the <select> would silently DISPLAY the
  // first option while actually still submitting that stale/arbitrary text.
  // Normalise it once hydration completes so what's shown always matches
  // what's sent.
  useEffect(() => {
    if (!hydrated) return;
    if (LEVEL_OPTIONS.some((option) => option.value === draft.targetAudience)) return;
    update({ targetAudience: LEVEL_OPTIONS[1].value });
  }, [hydrated, draft.targetAudience, update]);

  const canContinue =
    hydrated && draft.courseTitle.trim().length > 0 && draft.targetAudience.trim().length > 0;

  /**
   * Continue asks the backend to draft a starting table of contents from the
   * title, audience and template, then hands it to the TOC screen for the user
   * to customise. The course itself is created when they press Generate, so the
   * edited TOC is what the backend stores.
   *
   * The draft (including `toc`) is mirrored to sessionStorage so a refresh
   * doesn't lose it - which means it also survives navigating back here to
   * start an entirely different course. Re-drafting only when `toc` happens
   * to be empty isn't enough: it must re-draft whenever the title/audience/
   * template have actually changed since the outline currently in state was
   * generated, so a new course never inherits a previous one's chapters.
   */
  const handleContinue = async () => {
    if (!canContinue || busy) return;
    setBusy(true);
    setError(null);
    const courseTitle = draft.courseTitle.trim();
    const targetAudience = draft.targetAudience.trim();

    // The Default Template has no type of its own - resolve it now that a
    // title (required by canContinue) is guaranteed to exist, rather than
    // leaving "Course Template" stuck on "Detecting type…" forever if the
    // user picked it before typing a title.
    let template = draft.template;
    if (draft.selectedTemplate?.templateType === "auto") {
      try {
        const classification = await classifyTemplateType({ courseTitle, targetAudience });
        template = classification.template_type;
        update({
          template,
          selectedTemplate: { ...draft.selectedTemplate, templateType: classification.template_type },
        });
      } catch {
        // Fall back to the draft's existing template rather than blocking
        // Continue on a classification hiccup.
      }
    }

    // The learner profile changes which instructional model the outline is
    // built for, so it invalidates a drafted TOC the same way the title does.
    const learnerProfile = JSON.stringify(draft.learnerProfile);
    const staleOrMissing =
      draft.toc.length === 0 ||
      !draft.tocDraftedFor ||
      draft.tocDraftedFor.courseTitle !== courseTitle ||
      draft.tocDraftedFor.targetAudience !== targetAudience ||
      draft.tocDraftedFor.template !== template ||
      draft.tocDraftedFor.learnerProfile !== learnerProfile ||
      draft.tocDraftedFor.chapterCount !== draft.chapterCount ||
      draft.tocDraftedFor.tocLevel !== draft.tocLevel;
    try {
      let toc: TocItem[] = draft.toc;
      if (staleOrMissing) {
        const suggestion = await improveToc({
          course_title: courseTitle,
          toc: [],
          audience: targetAudience,
          template,
          dos: draft.dos,
          donts: draft.donts,
          chapter_count: draft.chapterCount,
          toc_level: draft.tocLevel,
        });
        toc = suggestion.suggested_toc.map((item) => ({
          title: item.title,
          sections: item.sections ?? [],
          notes: item.notes ?? "",
        }));
        update({
          toc,
          tocDraftedFor: {
            courseTitle,
            targetAudience,
            template,
            learnerProfile,
            chapterCount: draft.chapterCount,
            tocLevel: draft.tocLevel,
          },
        });
      }
      router.push("/toc");
    } catch (caught) {
      // A failed draft must not block the user - they can build the TOC by hand.
      const message =
        caught instanceof ApiError ? caught.message : "Could not draft a table of contents.";
      setError(`${message} You can add chapters manually on the next step.`);
      if (staleOrMissing) {
        // The stale outline must not be reused for a different course - clear
        // it rather than carrying it forward under the new title.
        update({ toc: [], tocDraftedFor: null });
      }
      router.push("/toc");
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="panel p-6">
      <StepHeader
        step={1}
        title="Create Course"
        subtitle="Provide basic information about your course"
      >
        <Button variant="outline" size="sm" onClick={() => setSaved(true)}>
          <Save size={13} />
          {saved ? "Draft saved" : "Save as Draft"}
        </Button>
      </StepHeader>

      <div className="mt-6 grid gap-6 lg:grid-cols-[240px_minmax(0,1fr)]">
        <div className="hidden lg:block">
          <CoursePreviewArt />
        </div>

        <div className="space-y-5">
          <div>
            <label
              htmlFor="course-title"
              className="mb-1.5 block text-[12.5px] font-medium text-ink-700"
            >
              Course Title
            </label>
            <input
              id="course-title"
              className="field"
              value={draft.courseTitle}
              onChange={(event) => update({ courseTitle: event.target.value })}
              placeholder="Mastering Python Programming"
            />
          </div>

          <div>
            <p className="mb-1.5 text-[12.5px] font-medium text-ink-700">Level</p>
            <div className="grid gap-2.5 sm:grid-cols-3" role="radiogroup" aria-label="Level">
              {LEVEL_OPTIONS.map((option) => (
                <button
                  key={option.value}
                  type="button"
                  role="radio"
                  aria-checked={draft.targetAudience === option.value}
                  onClick={() => update({ targetAudience: option.value })}
                  className={
                    "rounded-card border px-3.5 py-3 text-left transition " +
                    (draft.targetAudience === option.value
                      ? "border-brand-400 bg-brand-50"
                      : "border-line bg-white hover:border-brand-200")
                  }
                >
                  <p className="text-[12.5px] font-semibold text-ink-800">{option.label}</p>
                </button>
              ))}
            </div>
          </div>

          <LearnerProfilePanel
            value={draft.learnerProfile}
            onChange={(learnerProfile) => update({ learnerProfile })}
          />

          <div>
            <p className={"mb-1.5 text-[12.5px] font-medium text-ink-700"}>Content Level</p>
            <div className="grid gap-2.5 sm:grid-cols-3">
              {CONTENT_LEVELS.map((level) => (
                <button
                  key={level}
                  type="button"
                  onClick={() => update({ contentLevel: level })}
                  aria-pressed={draft.contentLevel === level}
                  className={
                    "rounded-card border px-3.5 py-3 text-left transition " +
                    (draft.contentLevel === level
                      ? "border-brand-400 bg-brand-50"
                      : "border-line bg-white hover:border-brand-200")
                  }
                >
                  <p className="text-[12.5px] font-semibold text-ink-800">
                    Level {level} — {CONTENT_LEVEL_LABELS[level]}
                  </p>
                  <p className="mt-1 text-[11.5px] leading-snug text-ink-400">
                    {CONTENT_LEVEL_HELP[level]}
                  </p>
                </button>
              ))}
            </div>
          </div>

          <div>
            <label
              htmlFor="chapter-count"
              className="mb-1.5 block text-[12.5px] font-medium text-ink-700"
            >
              Number of Chapters
              <span className="ml-2 font-normal text-ink-400">
                Optional — leave blank to let the AI choose a sensible count
              </span>
            </label>
            <input
              id="chapter-count"
              type="number"
              min={1}
              max={40}
              className="field max-w-[160px]"
              value={draft.chapterCount ?? ""}
              onChange={(event) => {
                const raw = event.target.value;
                update({ chapterCount: raw === "" ? null : Math.max(1, Math.min(40, Number(raw))) });
              }}
              placeholder="e.g. 3"
            />
            <p className="mt-1.5 text-[11.5px] leading-snug text-ink-400">
              The table of contents will be drafted to this exact chapter count,
              with every chapter still connected to the ones around it.
            </p>
          </div>

          <div>
            <p className="mb-1.5 text-[12.5px] font-medium text-ink-700">Table of Contents Depth</p>
            <div className="grid gap-2.5 sm:grid-cols-2" role="radiogroup" aria-label="Table of Contents Depth">
              {(
                [
                  { value: 3 as const, label: "3-Level", help: "Chapter > Section > Subsection" },
                  { value: 4 as const, label: "4-Level", help: "Chapter > Section > Subsection > Topic" },
                ]
              ).map((option) => (
                <button
                  key={option.value}
                  type="button"
                  role="radio"
                  aria-checked={draft.tocLevel === option.value}
                  onClick={() => handleTocLevelChange(option.value)}
                  className={
                    "rounded-card border px-3.5 py-3 text-left transition " +
                    (draft.tocLevel === option.value
                      ? "border-brand-400 bg-brand-50"
                      : "border-line bg-white hover:border-brand-200")
                  }
                >
                  <p className="text-[12.5px] font-semibold text-ink-800">{option.label}</p>
                  <p className="mt-1 text-[11.5px] leading-snug text-ink-400">{option.help}</p>
                </button>
              ))}
            </div>
            {pendingTocLevel ? (
              <div className="mt-2.5 rounded-card border border-amber-200 bg-amber-50 px-3.5 py-3">
                <p className="text-[12px] font-medium text-amber-800">
                  {pendingTocLevel.prunedCount} Topic-level item
                  {pendingTocLevel.prunedCount === 1 ? "" : "s"} will be removed if you switch to{" "}
                  {pendingTocLevel.level}-Level.
                </p>
                <div className="mt-2 flex gap-2">
                  <Button size="sm" variant="outline" onClick={confirmTocLevelChange}>
                    Switch and remove
                  </Button>
                  <Button size="sm" variant="ghost" onClick={() => setPendingTocLevel(null)}>
                    Cancel
                  </Button>
                </div>
              </div>
            ) : null}
          </div>

          <div>
            <p className="mb-1.5 text-[12.5px] font-medium text-ink-700">
              Learning Approach
              <span className="ml-2 font-normal text-ink-400">
                Optional — select any that fit; leave blank to let the writer decide per section
              </span>
            </p>
            <div className="grid gap-2 sm:grid-cols-2">
              {LEARNING_APPROACH_OPTIONS.map((option) => {
                const checked = draft.learningApproaches.includes(option.value);
                const toggle = () => {
                  const next: LearningApproach[] = checked
                    ? draft.learningApproaches.filter((a) => a !== option.value)
                    : [...draft.learningApproaches, option.value];
                  update({ learningApproaches: next });
                };
                return (
                  <button
                    key={option.value}
                    type="button"
                    onClick={toggle}
                    aria-pressed={checked}
                    className={
                      "flex items-start gap-2.5 rounded-card border px-3.5 py-2.5 text-left transition " +
                      (checked
                        ? "border-brand-400 bg-brand-50"
                        : "border-line bg-white hover:border-brand-200")
                    }
                  >
                    <span
                      className={
                        "mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border " +
                        (checked ? "border-brand-500 bg-brand-500 text-white" : "border-line bg-white")
                      }
                      aria-hidden
                    >
                      {checked ? <CheckCircle2 size={12} /> : null}
                    </span>
                    <span>
                      <span className="block text-[12.5px] font-semibold text-ink-800">
                        {option.label}
                      </span>
                      <span className="block text-[11.5px] leading-snug text-ink-400">
                        {option.help}
                      </span>
                    </span>
                  </button>
                );
              })}
            </div>
          </div>

          <BriefDetailsPanel
            tasks={draft.tasks}
            businessGoal={draft.businessGoal}
            performanceGap={draft.performanceGap}
            companions={draft.companions}
            onChange={update}
          />

          <DesignModelsPanel
            value={draft.designModels}
            onChange={(designModels) => update({ designModels })}
          />

          <StyleGuidePanel
            value={draft.styleGuide}
            onChange={(styleGuide) => update({ styleGuide })}
          />

          <AccessibilityPanel
            value={draft.accessibility}
            onChange={(accessibility) => update({ accessibility })}
          />

          <MetadataPanel
            value={draft.metadataSettings}
            onChange={(metadataSettings) => update({ metadataSettings })}
          />

          <AlwaysOnStandardsCard />

          <div className="grid gap-4 sm:grid-cols-2">
            <RuleList
              label="Do's"
              tone="do"
              items={draft.dos}
              onChange={(dos) => update({ dos })}
              placeholder="Add a do…"
            />
            <RuleList
              label="Don'ts"
              tone="dont"
              items={draft.donts}
              onChange={(donts) => update({ donts })}
              placeholder="Add a don't…"
            />
          </div>

          <div>
            <p className="mb-2.5 text-[12.5px] font-medium text-ink-700">Course Template</p>
            {draft.selectedTemplate ? (
              <div className="flex items-center justify-between gap-3 rounded-card border border-brand-200 bg-brand-50 px-4 py-3.5">
                <div className="flex items-start gap-3">
                  <FileText size={16} className="mt-0.5 shrink-0 text-brand-600" aria-hidden />
                  <div>
                    <p className="text-[11px] font-medium uppercase tracking-wide text-ink-400">
                      Selected Template
                    </p>
                    <p className="mt-0.5 text-[13.5px] font-semibold text-ink">
                      {draft.selectedTemplate.name}
                    </p>
                    <p className="text-[12px] text-ink-500">
                      {draft.selectedTemplate.templateType === "auto"
                        ? "Detecting type…"
                        : draft.selectedTemplate.templateType === "technical"
                          ? "Technical"
                          : "Non-Technical"}
                    </p>
                    <p className="mt-1 flex items-center gap-1 text-[11.5px] text-brand-700">
                      <CheckCircle2 size={12} />
                      {draft.selectedTemplate.templateType === "auto"
                        ? "Type will be detected automatically"
                        : "Template selected"}
                    </p>
                  </div>
                </div>
                <Button variant="outline" size="sm" onClick={() => router.push("/templates?select=1")}>
                  Change Template
                </Button>
              </div>
            ) : (
              <div className="flex items-center justify-between gap-3 rounded-card border border-line bg-cream-50 px-4 py-3.5">
                <div className="flex items-center gap-2.5 text-[12.5px] text-ink-500">
                  <Layers3 size={16} className="shrink-0" aria-hidden />
                  No template selected
                </div>
                <div className="flex items-center gap-3">
                  <button
                    type="button"
                    className="text-[12px] font-medium text-ink-400 underline-offset-2 hover:text-ink-600 hover:underline"
                    onClick={() => update({ selectedTemplate: null })}
                  >
                    Start from Scratch
                  </button>
                  <Button variant="outline" size="sm" onClick={() => router.push("/templates?select=1")}>
                    Select Template
                  </Button>
                </div>
              </div>
            )}
          </div>

          {error ? (
            <p className="rounded-[10px] border border-amber-200 bg-amber-50 px-3 py-2 text-[12px] text-amber-900">
              {error}
            </p>
          ) : null}

          <div className="flex justify-end pt-1">
            <Button onClick={handleContinue} disabled={!canContinue || busy}>
              {busy ? (
                <>
                  <Loader2 size={14} className="animate-spin" />
                  Drafting outline…
                </>
              ) : (
                <>
                  Continue
                  <ArrowRight size={14} />
                </>
              )}
            </Button>
          </div>
        </div>
      </div>
    </section>
  );
}
