"use client";

/**
 * The Create Course form and the TOC editor are two screens over one draft.
 * The draft lives in React state and is mirrored to sessionStorage so a refresh
 * on the TOC screen does not lose the user's input. The backend remains the
 * source of truth from the moment the course is created.
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import {
  LEVEL_OPTIONS,
  type AccessibilitySettings,
  type CompanionDeliverable,
  type ContentLevel,
  type DesignModels,
  type LearnerProfile,
  type LearningApproach,
  type MetadataSettings,
  type PackagingSettings,
  type StyleGuide,
  type TemplateKind,
  type TocItem,
  type TocLevel,
} from "@/lib/types/course";
import type { CourseTemplateType } from "@/lib/api/course-templates";

/** The uploaded reference document (or the hardcoded "Default Template")
 * chosen on Create Course, if any - see CreateCourseForm's "Course Template"
 * section. Distinct from `template` (TemplateKind) below, which is what the
 * generation pipeline actually reads; picking one auto-sets `template` to
 * match its type so the pipeline keeps getting a valid value without the
 * user being asked to choose it directly.
 *
 * `templateType: "auto"` is the Default Template before its type has been
 * resolved - it has none of its own, so it's classified (Technical vs
 * Non-Technical) from the course title/audience the moment both exist; see
 * TemplatesPage.handleUse and CreateCourseForm.handleContinue. */
export interface SelectedCourseTemplate {
  id: string;
  name: string;
  templateType: CourseTemplateType | "auto";
  /** The registry id (`uploaded:{uuid}`) sent to the backend as
   * template_id_override. Null for the Default Template, and for an upload
   * the parser could not turn into a usable template - both fall back to the
   * built-in template for `templateType`. */
  templateId?: string | null;
}

/** The inputs a drafted TOC was generated from - lets the Create Course
 * screen tell "still the same course, just fine-tuning" apart from "this is
 * actually a new/different course" and decide whether to re-draft. */
export interface TocDraftedFor {
  courseTitle: string;
  targetAudience: string;
  template: TemplateKind;
  /** Serialized learner profile: changing the archetype changes the
   * instructional model, so the drafted outline is no longer current. */
  learnerProfile: string;
  /** The chapter-count preference the outline was drafted for - changing it
   * must re-draft, the same as changing the title or audience. */
  chapterCount: number | null;
  /** The TOC depth the outline was drafted for - changing it must re-draft,
   * same as chapterCount above. */
  tocLevel: TocLevel;
}

export interface CourseDraft {
  courseTitle: string;
  targetAudience: string;
  dos: string[];
  donts: string[];
  template: TemplateKind;
  /** Null means "Start from Scratch" (or nothing chosen yet). */
  selectedTemplate: SelectedCourseTemplate | null;
  /** Panels A-C of the creator interface. Null until the designer opens the
   * Learner Profile section, which keeps it genuinely optional end to end. */
  learnerProfile: LearnerProfile | null;
  /** MOM Phase 4 - Content Level. Always sent explicitly (not omitted) so
   * the choice is visible in the payload even at its default value. */
  contentLevel: ContentLevel;
  /** MOM Phase 5 - HOW each concept is taught. Empty means "let the writer
   * judge per section", the pre-existing default behaviour. */
  learningApproaches: LearningApproach[];
  /** Instructional-design models. Null until one is picked, so a course made
   * without touching it generates exactly as before. */
  designModels: DesignModels | null;
  /** Writing style guide and client overrides. Null = not chosen. */
  styleGuide: StyleGuide | null;
  /** Content Studio Phase 2 - packaging/delivery-tracking standard. Null = not chosen. */
  packaging: PackagingSettings | null;
  /** Content Studio Phase 2 - accessibility target/extras/brand colours. Null = not chosen. */
  accessibility: AccessibilitySettings | null;
  /** Content Studio Phase 2 - metadata schema preference/org tagging/owner. Null = not chosen. */
  metadataSettings: MetadataSettings | null;
  /** Content Studio Phase 1/4 - tasks the learner must be able to do; each
   * becomes at least one learning objective. */
  tasks: string[];
  /** Content Studio Phase 1/4 - the business/performance goal this course
   * exists to move (independent of DesignModels.business_goal). */
  businessGoal: string;
  /** Content Studio Phase 1/4 - optional; left blank, the Analysis phase drafts one. */
  performanceGap: string;
  /** Content Studio Phase 1/4 - companion deliverables requested alongside
   * the course (schema only - does not yet generate the document). */
  companions: CompanionDeliverable[];
  /** User's preferred chapter count for the TOC. Null = let the AI decide. */
  chapterCount: number | null;
  /** Table of Contents depth: 3-Level (Chapter > Section > Subsection, the
   * default) or 4-Level (+ Topic). Never 1, 2 or 5 - see TocLevel. */
  tocLevel: TocLevel;
  toc: TocItem[];
  /** Null means `toc` was never AI-drafted (e.g. built by hand, or stale from
   * a previous course) - see CreateCourseForm's regeneration check. */
  tocDraftedFor: TocDraftedFor | null;
  /** Set once the course exists in the backend. */
  courseId: string | null;
  documentId: string | null;
}

export const DEFAULT_DOS = [
  "Use simple explanations",
  "Include practical examples",
  "Add exercises and quizzes",
  "Make it engaging",
];

export const DEFAULT_DONTS = [
  "Don't use too much jargon",
  "Don't make it too theoretical",
  "Don't skip fundamentals",
  "Don't overload with code",
];

export const EMPTY_DRAFT: CourseDraft = {
  courseTitle: "",
  targetAudience: LEVEL_OPTIONS[1].value,
  dos: DEFAULT_DOS,
  donts: DEFAULT_DONTS,
  template: "technical",
  selectedTemplate: null,
  learnerProfile: null,
  contentLevel: 2,
  learningApproaches: [],
  designModels: null,
  styleGuide: null,
  packaging: null,
  accessibility: null,
  metadataSettings: null,
  tasks: [],
  businessGoal: "",
  performanceGap: "",
  companions: [],
  chapterCount: null,
  tocLevel: 3,
  toc: [],
  tocDraftedFor: null,
  courseId: null,
  documentId: null,
};

const STORAGE_KEY = "course-creator:draft";

interface CourseDraftContextValue {
  draft: CourseDraft;
  hydrated: boolean;
  update: (patch: Partial<CourseDraft>) => void;
  reset: () => void;
}

const CourseDraftContext = createContext<CourseDraftContextValue | null>(null);

export function CourseDraftProvider({ children }: { children: React.ReactNode }) {
  const [draft, setDraft] = useState<CourseDraft>(EMPTY_DRAFT);
  const [hydrated, setHydrated] = useState(false);

  useEffect(() => {
    try {
      const stored = window.sessionStorage.getItem(STORAGE_KEY);
      if (stored) setDraft({ ...EMPTY_DRAFT, ...(JSON.parse(stored) as CourseDraft) });
    } catch {
      /* corrupt storage is not worth surfacing */
    }
    setHydrated(true);
  }, []);

  useEffect(() => {
    if (!hydrated) return;
    try {
      window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(draft));
    } catch {
      /* storage may be unavailable in private mode */
    }
  }, [draft, hydrated]);

  const update = useCallback((patch: Partial<CourseDraft>) => {
    setDraft((current) => ({ ...current, ...patch }));
  }, []);

  const reset = useCallback(() => setDraft(EMPTY_DRAFT), []);

  const value = useMemo(
    () => ({ draft, hydrated, update, reset }),
    [draft, hydrated, update, reset],
  );

  return <CourseDraftContext.Provider value={value}>{children}</CourseDraftContext.Provider>;
}

export function useCourseDraft(): CourseDraftContextValue {
  const context = useContext(CourseDraftContext);
  if (!context) throw new Error("useCourseDraft must be used inside CourseDraftProvider");
  return context;
}
