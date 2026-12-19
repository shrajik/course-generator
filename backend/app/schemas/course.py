"""User-facing course input and course record."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_LEADING_ORDINAL_RE = re.compile(r"^\s*\d{1,3}[.)]\s+")

from app.schemas.learner import LearnerProfile
from app.schemas.design import DesignModels
from app.schemas.standards import AccessibilitySettings, MetadataSettings, PackagingSettings
from app.schemas.style import StyleGuide
from app.schemas.toc_validation import validate_section_tree

# Content Studio Phase 1 - companion deliverables a course can request
# alongside the course itself (schema only for now: selecting one of these
# does not yet produce a job-aid/quick-reference/manager-guide document -
# that generation step is deliberately a separate, later phase. See
# CourseInput.companions below.
CompanionDeliverable = Literal["job_aid", "quick_ref", "manager_guide"]

TemplateKind = Literal["technical", "non_technical"]

TEMPLATE_IDS: dict[str, str] = {
    "technical": "technical_v1",
    "non_technical": "non_technical_v1",
}

# MOM Phase 5 - learning approaches: HOW a concept is taught, independent of
# content_level (WHICH presentation assets accompany it) and of
# learner_profile (WHO it's tailored for) - see learning_approaches_brief in
# app/agents/prompts.py for exactly what each value asks the writer for, and
# which existing block types it reuses (never a new block type). A course
# can select several; the writer is asked to combine them coherently rather
# than produce one generic section per approach.
LearningApproach = Literal[
    "explanatory",
    "example_driven",
    "scenario_based",
    "situation_based",
    "hands_on",
    "conversational",
]


def _coerce_section_list(value: object) -> object:
    """A bare string list (every TOC persisted before nested sections
    existed) becomes a list of `{"title": ...}` dicts, which pydantic then
    parses as `TocSection`/`ChapterSection` normally - so every
    already-saved `course.json`/`blueprint.json` keeps loading unchanged."""
    if value is None:
        return []
    if isinstance(value, str):
        return [{"title": value}]
    if isinstance(value, list):
        return [{"title": item} if isinstance(item, str) else item for item in value]
    return value


class TocSection(BaseModel):
    """One node of a TOC's nested structure below the chapter - a Section,
    a Subsection, or - at 4-Level depth - a Topic. See `MAX_TOC_DEPTH`
    (app.schemas.toc_validation) for how deep this may nest."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=300)
    sections: list["TocSection"] = Field(default_factory=list)

    @field_validator("title", mode="before")
    @classmethod
    def _strip_leading_ordinal(cls, value: object) -> object:
        if isinstance(value, str):
            return _LEADING_ORDINAL_RE.sub("", value, count=1)
        return value

    @field_validator("sections", mode="before")
    @classmethod
    def _coerce_sections(cls, value: object) -> object:
        return _coerce_section_list(value)


TocSection.model_rebuild()


class TocItem(BaseModel):
    """One chapter of the table of contents."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=300)
    sections: list[TocSection] = Field(default_factory=list)
    notes: str = ""

    @field_validator("title", mode="before")
    @classmethod
    def _strip_leading_ordinal(cls, value: object) -> object:
        # A chapter number is always auto-computed from this entry's
        # position - never typed. If the user pasted a title straight out
        # of a numbered outline ("3. Identity fundamentals..."), stripping
        # that leading ordinal here prevents it from duplicating the real,
        # auto-rendered chapter number everywhere this title is later shown
        # (see app.course.document.builder._strip_leading_ordinal, which
        # does the same thing at display time for titles saved before this
        # validator existed).
        if isinstance(value, str):
            return _LEADING_ORDINAL_RE.sub("", value, count=1)
        return value

    @field_validator("sections", mode="before")
    @classmethod
    def _coerce_sections(cls, value: object) -> object:
        return _coerce_section_list(value)

    @model_validator(mode="after")
    def _validate_toc_structure(self) -> "TocItem":
        validate_section_tree(self.sections)
        return self


class CourseInput(BaseModel):
    """The six MVP inputs."""

    model_config = ConfigDict(extra="forbid")

    course_title: str = Field(min_length=1, max_length=300)
    toc: list[TocItem] = Field(min_length=1)
    target_audience: str = Field(min_length=1, max_length=2000)
    dos: list[str] = Field(default_factory=list)
    donts: list[str] = Field(default_factory=list)
    template: TemplateKind
    language: str = "en"
    tone: str = ""
    # A specific DB-backed or static template id (e.g. "my_template_v2"),
    # overriding the built-in default for `template`. Optional and unset by
    # existing callers, so this is fully backward compatible - see
    # app.course.templates.registry for how it's resolved and
    # app.services.template_service for how such an id comes to exist.
    template_id_override: str | None = None
    # Structured learner demographics/sliders (app/schemas/learner.py). Optional
    # and absent on every course created before the pedagogy layer existed; when
    # it is None the generation prompts are byte-identical to what they were.
    # See app/course/pedagogy.py for how it becomes a constraints brief.
    learner_profile: LearnerProfile | None = None
    # MOM Phase 4 - content level, independent of learner_profile/learning
    # approach (MOM 4.4: these are separate dimensions, never forced into one
    # rigid mode). 2 (the existing default behaviour: text + diagrams/images
    # where the writer judges them useful) keeps every pre-existing course's
    # prompts byte-identical - see content_level_brief in app/agents/prompts.py
    # for the "" it returns at level 2. 1 = text-only, no generated visual
    # assets at all (also enforced structurally, not just by prompt - see
    # CourseService.generate's own generate_images override). 3 is the MOM's
    # own provisional/not-yet-finalised experiential-learning mode (realistic
    # scenarios, hands-on exercises, decisions under incomplete information) -
    # implemented as a prompt-level framing shift for now, not a separate
    # generation pipeline; see content_level_brief's own docstring for exactly
    # what it does and does not yet do.
    content_level: Literal[1, 2, 3] = 2
    # MOM Phase 5 - [] (the pre-existing default: the writer judges which
    # approach fits each section on its own, exactly as before this field
    # existed) keeps every pre-existing course's prompts byte-identical -
    # see learning_approaches_brief in app/agents/prompts.py for the "" it
    # returns for an empty list. Independent of content_level/
    # presentation - a Level 1 (text-only) course can still be
    # conversational or example-driven; selecting "hands_on" doesn't force
    # Level 3 or disable diagrams. A plain list, not a single value -
    # multiple approaches can be combined (see learning_approaches_brief's
    # own "combine coherently, do not repeat" instruction).
    learning_approaches: list[LearningApproach] = Field(default_factory=list)
    # Which instructional-design models to apply (app/schemas/design.py). Also
    # optional: None or an empty list changes nothing about the prompts.
    design_models: DesignModels | None = None
    # The writing style guide and client overrides (app/schemas/style.py).
    # Optional: None keeps today's behaviour exactly.
    style_guide: StyleGuide | None = None
    # Uploaded source documents (see app/services/source_service.py) whose text
    # is the ground truth for this course. Ids of sources the creator owns.
    source_ids: list[str] = Field(default_factory=list, max_length=50)
    # --- Content Studio Phase 1 (backend data-model foundation) -------------
    # [] (the pre-existing default) keeps every pre-existing course's prompts
    # byte-identical - see _brief_details_brief in app/agents/prompts.py for
    # the "" it returns when none of these three fields are set. One task per
    # line, in the UI's own words: "each task becomes at least one learning
    # objective" - never validated against the toc/chapters shape, since a
    # task is a learner outcome, not a content-structure constraint.
    tasks: list[str] = Field(default_factory=list, max_length=20)
    # The business/performance goal the course exists to move - independent
    # of `DesignModels.business_goal` (that field is Kirkpatrick-specific and
    # required only when Kirkpatrick is selected; this one is general-purpose
    # and always optional, left untouched here to avoid any risk to that
    # already-tested validator).
    business_goal: str = Field(default="", max_length=500)
    # Optional: the UI's own placeholder is "left blank, the Analysis phase
    # drafts one" - see _brief_details_brief, which tells the model to draft
    # a gap statement (explicitly flagged as drafted, never stated as fact)
    # only when this is blank.
    performance_gap: str = Field(default="", max_length=1000)
    # Schema only this phase - selecting one does not yet generate the actual
    # companion document (see CompanionDeliverable's own docstring above).
    companions: list[CompanionDeliverable] = Field(default_factory=list)
    # Packaging/delivery-tracking standard (app/schemas/standards.py) - None
    # keeps app.course.compliance's existing "no packaging standard selected"
    # behaviour exactly.
    packaging: PackagingSettings | None = None
    # --- Content Studio Phase 2 (standards & compliance step) ---------------
    # Accessibility target/extra-requirements/brand-colors - None keeps
    # app.course.compliance's existing fixed-target, theme-colors-only
    # behaviour exactly.
    accessibility: AccessibilitySettings | None = None
    # Metadata schema preference/org-tagging/owner override - None keeps the
    # existing "lom" default and no org-tagging/owner-override behaviour.
    metadata: MetadataSettings | None = None

    @field_validator("toc", mode="before")
    @classmethod
    def _coerce_toc(cls, value: object) -> object:
        """Accept a plain list of chapter titles for convenience."""
        if isinstance(value, list):
            return [{"title": item} if isinstance(item, str) else item for item in value]
        return value

    @property
    def template_id(self) -> str:
        return self.template_id_override or TEMPLATE_IDS[self.template]

    def chapter_titles(self) -> list[str]:
        return [item.title for item in self.toc]


CourseStatus = Literal[
    "created",
    "planned",
    "researching",
    "writing",
    "reviewing",
    "assembling",
    "illustrating",
    "ready",
    "failed",
]


class SourceUse(BaseModel):
    """One document a chapter was given passages from while it was written."""

    model_config = ConfigDict(extra="ignore")

    # the global knowledge library, the creator's own upload, or an SME-approved artifact of an earlier course
    origin: Literal["knowledge", "upload", "artifact"]
    source_id: str
    filename: str
    passages: int = 0
    refs: list[str] = Field(default_factory=list)  # e.g. ["G2.5", "G2.7"] - what the writer may cite


class ChapterProgress(BaseModel):
    model_config = ConfigDict(extra="allow")

    chapter_id: str
    title: str
    researched: bool = False
    written: bool = False
    reviewed: bool = False
    review_score: float | None = None
    error: str | None = None
    # Documents searched for this chapter and what they supplied. Empty with
    # `sources_checked` true means nothing matched: the chapter relies on web
    # research only. `sources_checked` false = not looked up yet.
    sources_checked: bool = False
    sources_offered: list[SourceUse] = Field(default_factory=list)


class RunInfo(BaseModel):
    """Live state of the current or last generation run.

    Persisted alongside the course so the progress screen can show a real ETA and
    an interrupted run can be resumed.
    """

    model_config = ConfigDict(extra="allow")

    job_id: str = ""
    # "interrupted" means the backend process died mid-run (found stale by
    # the crash-recovery startup scan) - distinct from "cancelled" (the user
    # asked to stop) and "failed" (the pipeline itself raised). All three are
    # resumable via `GenerateRequest(resume=True)`.
    state: Literal["queued", "running", "done", "failed", "cancelled", "interrupted"] = "queued"
    mode: Literal["background", "sync"] = "background"
    started_at: str = ""
    updated_at: str = ""
    finished_at: str = ""
    chapters_total: int = 0
    chapters_done: int = 0
    # Images run as their own batch after every chapter is written (see
    # CourseService._finalise) - tracked separately from chapters_total/done
    # so the progress UI can show real "N of M images" rather than one
    # opaque "illustrating" phase.
    images_total: int = 0
    images_done: int = 0
    # Post-image "Building Document" sub-stages - tracked separately from
    # images_total/done for the same reason those are tracked separately
    # from chapters_total/done: each is its own batch of real, sometimes
    # slow AI work (see app.services.visual_review/app.course.document.
    # visual_repair), and a user staring at a static "Assembling your final
    # document" label for several minutes after images already hit 100%
    # deserves a real "N of M" counter here too, not an opaque stall.
    visual_review_total: int = 0
    visual_review_done: int = 0
    visual_repair_total: int = 0
    visual_repair_done: int = 0
    writing_mode: str = "parallel"
    eta_seconds: float | None = None
    error: str | None = None
    timings: dict[str, Any] = Field(default_factory=dict)
    # How many times the crash-recovery startup scan has auto-resumed this
    # course after finding it "interrupted" - bounded by
    # Settings.generation_max_auto_resume_retries so a course whose content
    # reliably crashes the process can't auto-resume forever.
    retry_count: int = 0


# Human review workflow - separate from `CourseStatus`, which tracks the AI
# generation pipeline. A course starts as "draft"; the author submits it for
# review ("in_review"); a reviewer either "approve"s it or sends it back with
# "changes_requested" (author edits and resubmits to "in_review" again).
ReviewStatus = Literal["draft", "in_review", "changes_requested", "approved"]


class OverrideEvidence(BaseModel):
    """Structured audit evidence for one of the four admin-only quality-gate
    override actions (see ReviewHistoryEntry.action and
    app.services.course_service's `_approve_with_override`). Only the
    fields relevant to the specific override action taken are populated;
    the rest keep their safe (empty) defaults - never fabricated.

    Wording note: `verification_error`/`evaluation_error` describe a check
    that could not be completed, never a confirmed content defect - see the
    override policy's explicit wording requirement."""

    model_config = ConfigDict(extra="allow")

    # override_approved_blockers
    standards_version: str | None = None
    findings: list[dict[str, Any]] = Field(default_factory=list)
    # override_approved_verification_failed
    verifier: str | None = None
    verification_error: str | None = None
    # override_approved_evaluation_failure
    evaluation_error: str | None = None
    # override_approved_incomplete_chapters
    affected_chapters: list[dict[str, Any]] = Field(default_factory=list)


class ReviewHistoryEntry(BaseModel):
    """One entry in a course's review audit trail (append-only).

    The four `override_approved_*` actions (MOM quality-governance
    follow-up) are admin-only, server-enforced bypasses of one specific
    quality gate each - see `CourseService._approve_with_override` for the
    exact policy each one is scoped to, and `OverrideEvidence` for the
    structured evidence `override_evidence` carries. They are deliberately
    distinct from plain "approved": never collapse one into another, and
    never let a different override action's absence be read as "nothing
    was wrong"."""

    model_config = ConfigDict(extra="allow")

    action: Literal[
        "submitted",
        "approved",
        "changes_requested",
        "override_approved_blockers",
        "override_approved_verification_failed",
        "override_approved_evaluation_failure",
        "override_approved_incomplete_chapters",
    ]
    by: str | None = None  # user id of whoever performed the action
    at: str
    comment: str | None = None
    override_evidence: OverrideEvidence | None = None


class QualitySnapshot(BaseModel):
    """The audit-trail record of the last time this course's quality was
    evaluated (see `CourseRecord.quality_snapshot` below, and
    `app.services.quality_framework.quality_snapshot_from_report`, which is
    the only place that ever constructs one - this module stays a plain
    schema with no app/services dependency, matching every other schema
    file). Distinct from the LIVE `QualityReport` a caller gets from
    `get_quality_report()`, which always reflects the course's CURRENT state
    under whatever standards version the code currently defines - this
    snapshot instead answers "what did evaluation conclude back when this
    course finished generating."

    `outcome` is this COURSE's pass/fail against the (proposed) standards at
    that time - never a claim that the standards themselves are formally
    approved; `standards_status` carries that distinction through unchanged."""

    model_config = ConfigDict(extra="forbid")

    standards_version: str
    standards_status: str
    evaluated_at: str
    outcome: str  # "passed" | "failed"
    hard_failure_count: int
    warning_count: int


# --- phase-gated approval (Content Studio Phase 3, ADDIE only) --------------
# 3 real phases, not a literal 5-tab split - Analysis and Design are both
# produced by the existing blueprint/outline step; Implementation and
# Evaluation are both computed instantly as a derived summary once the
# document is built (app.course.design_models.design_outputs, no separate
# generation call). See CoursePhases' own docstring for the full reasoning.
CoursePhase = Literal["analysis_design", "development", "implementation_evaluation"]
PhaseStatus = Literal["pending", "in_review", "approved"]


class PhaseApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: PhaseStatus = "pending"
    approved_at: str | None = None
    approved_by: str | None = None


class CoursePhases(BaseModel):
    """ADDIE phase-gated approval state (Content Studio Phase 3) - 3 real
    phases: `analysis_design` is approved via the EXISTING `approve_outline`
    Gate 1 (the blueprint already carries both); `development` is approved
    once chapter generation genuinely completes (the real inventory, not
    just `status == "ready"` - see CourseService._finalise); approving
    `development` cascades `implementation_evaluation` straight to
    "in_review", since computing it costs nothing. Only ever set (non-None)
    for a course whose design_models selects "addie" and not "sam" at
    creation time - every other course has `phases is None` and generates/
    approves exactly as it always has, the same backward-compatible
    contract as `outline_approved`."""

    model_config = ConfigDict(extra="forbid")

    analysis_design: PhaseApproval = Field(default_factory=PhaseApproval)
    development: PhaseApproval = Field(default_factory=PhaseApproval)
    implementation_evaluation: PhaseApproval = Field(default_factory=PhaseApproval)


class CourseRecord(BaseModel):
    """Everything we persist about a course besides blueprint/research/chapters."""

    model_config = ConfigDict(extra="allow")

    course_id: str
    document_id: str
    run: RunInfo | None = None
    status: CourseStatus = "created"
    input: CourseInput
    template_id: str
    # The user who created this course (their id, as a string). None for
    # courses created before ownership existed, or when running without a
    # database (no user identity to attach - see USE_DATABASE).
    owner_id: str | None = None
    # Review/approval workflow state - see ReviewStatus above.
    review_status: ReviewStatus = "draft"
    review_comment: str | None = None
    reviewer_id: str | None = None
    reviewed_at: str | None = None
    review_history: list[ReviewHistoryEntry] = Field(default_factory=list)
    # Gate 1: the outline (table of contents) must be signed off before any
    # chapter is written. None means a course created before the gate existed,
    # which generates exactly as it always did; False is "waiting for sign-off".
    outline_approved: bool | None = None
    outline_approved_at: str | None = None
    outline_approved_by: str | None = None
    # ADDIE phase-gated approval state (Content Studio Phase 3) - None for
    # every course that doesn't select ADDIE-without-SAM at creation time.
    phases: CoursePhases | None = None
    created_at: str
    updated_at: str
    chapters: list[ChapterProgress] = Field(default_factory=list)
    has_blueprint: bool = False
    has_document: bool = False
    pdf_path: str | None = None
    last_error: str | None = None
    warnings: list[str] = Field(default_factory=list)
    # MOM Phase 9 follow-up (quality audit TASK 2) - the audit-trail snapshot
    # from the LAST time `CourseService._finalise` evaluated this course's
    # quality (see QualitySnapshot's own docstring in
    # app.services.quality_framework for why this is distinct from the LIVE
    # report `get_quality_report()` recomputes). `None` for a course that
    # has never finished generating, or whose evaluation itself failed -
    # never fabricated. Not in COURSE_RECORD_COLUMN_FIELDS (app/db/service.py),
    # so it flows through the existing generic `metadata_json` sweep in DB
    # mode with no migration, and through the existing whole-record JSON
    # write in filesystem mode - a course saved before this field existed
    # simply has it as None on load, same contract as every other optional
    # CourseRecord field.
    quality_snapshot: QualitySnapshot | None = None


# --- API payloads -----------------------------------------------------------


class CreateCourseRequest(CourseInput):
    """Course creation runs the planner unless `run_planner` is false."""

    run_planner: bool = True


class ImproveTocRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    course_title: str = Field(min_length=1)
    toc: list[TocItem] = Field(default_factory=list)
    audience: str = ""
    template: TemplateKind = "technical"
    dos: list[str] = Field(default_factory=list)
    donts: list[str] = Field(default_factory=list)
    # User's preferred chapter count for the drafted/improved TOC. None means
    # the AI picks a sensible count itself.
    chapter_count: int | None = Field(default=None, ge=1, le=40)
    # How many levels deep the TOC should nest: 3 = Chapter > Section >
    # Subsection (the default), 4 = + Topic. The client explicitly wants
    # only these two options exposed - never 1, 2 or 5 - so this is a
    # closed set, not a bare ge/le range.
    toc_level: int = Field(default=3)
    # A one-off, free-text nudge for THIS particular review call (e.g. "add
    # a chapter on deployment", "merge chapters 2 and 3", "make it more
    # beginner-friendly") - distinct from dos/donts, which are fixed,
    # course-wide preferences set once at creation. Empty = the AI runs its
    # own general critique only, same as before this field existed.
    user_instruction: str = Field(default="", max_length=2000)

    @field_validator("toc", mode="before")
    @classmethod
    def _coerce_toc(cls, value: object) -> object:
        if isinstance(value, list):
            return [{"title": item} if isinstance(item, str) else item for item in value]
        return value

    @field_validator("toc_level")
    @classmethod
    def _validate_toc_level(cls, value: int) -> int:
        if value not in (3, 4):
            raise ValueError("toc_level must be 3 or 4")
        return value


class TocChange(BaseModel):
    model_config = ConfigDict(extra="allow")

    action: str  # add | remove | rename | reorder | split | merge
    target: str = ""
    proposed: str = ""
    reason: str = ""


class ImproveTocResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    suggested_toc: list[TocItem] = Field(default_factory=list)
    changes: list[TocChange] = Field(default_factory=list)
    reasoning: str = ""
    missing_concepts: list[str] = Field(default_factory=list)
    duplicate_topics: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_suggested_toc_structure(self) -> "ImproveTocResponse":
        # Each TocItem already validates its OWN descendants (sections,
        # subsections, topics) via its own model_validator - this call adds
        # the one check nothing else does: duplicate chapter titles and a
        # too-deep tree across the suggested_toc's TOP level itself. A
        # structurally broken suggestion (e.g. two chapters with the same
        # title) must never reach "Apply Changes" - for a real AI call this
        # raises ValidationError, which AzureOpenAIClient.structured's one
        # repair pass catches and asks the model to fix before giving up.
        validate_section_tree(self.suggested_toc, level=1)
        return self


class GenerateRequest(BaseModel):
    """Drive a full or partial generation run."""

    model_config = ConfigDict(extra="forbid")

    chapter_ids: list[str] | None = None
    force: bool = False
    skip_research: bool = False
    generate_images: bool | None = None
    build_document: bool = True
    # background returns immediately with a job id and the caller polls
    # GET /api/courses/{id}; sync blocks until the run finishes.
    mode: Literal["background", "sync"] = "background"
    # Skip chapters that already have artifacts on disk (used when resuming an
    # interrupted run).
    resume: bool = False
    # Deep Research costs minutes per chapter, so it is opt-in per chapter rather
    # than a whole-course mode.
    deep_research_chapter_ids: list[str] | None = None
    # SAM (design_models): each iteration after the first waits for the
    # reviewer's feedback on the previous one, so it must be supplied here.
    sam_feedback: str = Field(default="", max_length=4000)


class GenerateResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    course_id: str
    document_id: str
    status: CourseStatus
    # Additive, read-only reflection of `record.quality_snapshot.outcome`
    # (see QualitySnapshot) - deliberately NOT a new CourseStatus value and
    # never written back anywhere: `status` keeps its existing meaning
    # ("the pipeline ran and a document exists"), this just answers the
    # separate question "did it pass the configured quality gate." `None`
    # when no snapshot exists yet (evaluation itself failed, or - for an
    # older course record - this field didn't exist when it last finished).
    quality_outcome: Literal["passed", "failed"] | None = None
    chapters_generated: list[str] = Field(default_factory=list)
    chapters_failed: list[str] = Field(default_factory=list)
    images_generated: int = 0
    pages: int = 0
    warnings: list[str] = Field(default_factory=list)
    duration_seconds: float = 0.0
    mode: Literal["background", "sync"] = "sync"
    job_id: str = ""
    accepted: bool = False  # true when the run was started in the background
    timings: dict[str, Any] = Field(default_factory=dict)


# --- review/approval workflow -----------------------------------------------


class RequestChangesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    comment: str = Field(min_length=1, max_length=4000, description="Why changes are needed.")


class ApproveCourseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    comment: str | None = Field(default=None, max_length=4000)


class OverrideApprovalRequest(BaseModel):
    """Body for each of the four admin-only override-approve endpoints.
    Deliberately has no field selecting WHICH quality gate to bypass - that
    is fixed by which endpoint/action is called, never a client-supplied
    parameter (see the four `override_approved_*` actions on
    ReviewHistoryEntry) - so the ordinary `/approve` endpoint and its
    `ApproveCourseRequest` stay free of any override parameter."""

    model_config = ConfigDict(extra="forbid")

    comment: str = Field(min_length=1, max_length=4000, description="Why this override is justified.")


class CourseReviewResponse(BaseModel):
    """The review-workflow slice of a CourseRecord, returned by every
    submit/approve/request-changes/status endpoint."""

    model_config = ConfigDict(extra="allow")

    course_id: str
    owner_id: str | None
    review_status: ReviewStatus
    review_comment: str | None
    reviewer_id: str | None
    reviewed_at: str | None
    history: list[ReviewHistoryEntry] = Field(default_factory=list)


# --- activity log ------------------------------------------------------------

ActivityAction = Literal[
    "created",
    "updated",
    "submitted_for_review",
    "changes_requested",
    "approved",
    "outline_approved",
    "exported",
]


class CourseActivityEntry(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    action: ActivityAction
    user_id: str | None
    user_email: str | None
    message: str | None
    created_at: str


class CourseActivityListResponse(BaseModel):
    course_id: str
    activities: list[CourseActivityEntry] = Field(default_factory=list)


class WorkspaceActivityEntry(CourseActivityEntry):
    """One `CourseActivityEntry`, plus which course it happened in - the
    workspace-wide feed (`GET /api/activity`) spans every course the caller
    owns, so each row needs to say where it came from. `document_id` (not
    `course_id`) is what the editor route is keyed by."""

    course_id: str
    document_id: str
    course_title: str


class WorkspaceActivityListResponse(BaseModel):
    activities: list[WorkspaceActivityEntry] = Field(default_factory=list)
