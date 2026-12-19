"""Pipeline orchestration.

    Course Input -> Planner -> Blueprint -> Research -> Writer -> Reviewer
                 -> Course Document -> Images -> (PDF export)

Performance shape of this module:

* **Chapters are written concurrently** (`WRITING_MODE=parallel`, the default).
  Each chapter is given the *planned* summaries of its neighbours from the
  blueprint plus explicit topic boundaries, which removes the dependency that
  previously forced chapters to be written one after another - historically ~80%
  of the wall clock. `WRITING_MODE=sequential` restores the old behaviour for
  A/B comparison of continuity quality.
* **The document is saved after every chapter**, so the editor can be opened on
  chapter 1 while later chapters are still being written.
* **Runs are backgrounded and resumable**: the request returns a job id, progress
  is persisted on the course record, and a re-run with `resume=true` skips
  chapters that already have artifacts.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from app.agents.planner import PlannerAgent
from app.agents.prompts import ContinuityContext
from app.agents.reviewer import ReviewerAgent
from app.agents.writer import WriterAgent, to_generated_chapter
from app.core.concurrency import get_limiter
from app.core.config import Settings, get_settings
from app.core.errors import (
    ConflictError,
    IncompleteChapterInventoryError,
    NotFoundError,
    QualityApprovalBlockedError,
    QualityEvaluationFailedError,
    ValidationFailedError,
)
from app.course.compliance import build_report as build_compliance_report
from app.course.review_brief import approval_blockers
from app.artifacts.reuse import get_artifact_reuse
from app.schemas.research import ChapterResearch
from app.services.audit_service import get_audit_service
from app.services.knowledge_service import get_knowledge_service
from app.services.notification_service import get_notification_service
from app.services.source_service import get_source_service, owner_key_for
from app.core.generation_stream import get_stream_hub, make_stream_sink
from app.core.ids import course_id as new_course_id
from app.core.ids import document_id_for_course, new_id, utc_now_iso
from app.core.logging import get_logger
from app.core.metrics import current_metrics, phase as metrics_phase, run_metrics
from app.course.document.builder import build_document, finalize_toc_page, reflow_document
from app.course.document.diagram_compaction import compact_diagrams_for_spacing
from app.course.document.diagram_splitting import insert_split_diagrams
from app.course.document.layout import image_generation_failed
from app.course.document.visual_repair import audit_and_repair_visuals, retry_failed_visuals
from app.course.text_cleanup import clean_chapter_prose
from app.services.diagram_diversity import balance_diagram_kinds
from app.services.diagram_repair import repair_withheld_diagrams
from app.services.visual_review import VisualReviewService
from app.course.templates.registry import ensure_template_loaded, load_template
from app.services.audience_gate import check_audience_compatibility
from app.schemas.blueprint import BlueprintChapter, CourseBlueprint
from app.schemas.course import (
    ChapterProgress,
    CoursePhase,
    CoursePhases,
    CourseActivityEntry,
    CourseInput,
    CourseRecord,
    GenerateRequest,
    GenerateResponse,
    ImproveTocRequest,
    ImproveTocResponse,
    OverrideEvidence,
    PhaseApproval,
    ReviewHistoryEntry,
    RunInfo,
    SourceUse,
    WorkspaceActivityEntry,
)
from app.schemas.document import Block, CourseDocument
from app.schemas.draft import (
    ChapterInventoryIssue,
    ChapterResearchIssue,
    GeneratedChapter,
    StructuralFinding,
)
from app.schemas.memory import GenerationRunEntry
from app.schemas.review import ChapterReview
from app.schemas.template import CourseTemplate
from app.db.service import get_database_service
from app.services.image_service import ImageService
from app.services.memory_embedding_sync import sync_embedding
from app.services.memory_embedding_text import generation_run_text
from app.services.openai_service import AIClient, get_ai_client
from app.services.pdf_spacing_qa import check_pdf_spacing
from app.services.quality_framework import (
    QualityReport,
    build_course_quality_report,
    quality_gate_evaluation_failed_warning,
    quality_gate_incomplete_inventory_warning,
    quality_gate_warning,
    quality_snapshot_from_report,
)
from app.services.research_service import ResearchService
from app.services.storage_service import StorageService, get_storage

log = get_logger(__name__)


class CourseService:
    def __init__(
        self,
        ai: AIClient | None = None,
        storage: StorageService | None = None,
        settings: Settings | None = None,
        use_db: bool | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.storage = storage or get_storage()
        self.ai = ai or get_ai_client()
        # PostgreSQL is the primary store for course/blueprint/document records;
        # tests without a live database flip this off (see conftest.py).
        self.use_db = self.settings.use_database if use_db is None else use_db
        self.planner = PlannerAgent(self.ai, self.settings)
        self.writer = WriterAgent(self.ai, self.settings)
        self.reviewer = ReviewerAgent(self.ai, self.settings)
        self.research = ResearchService(self.ai, self.storage, self.settings)
        self.images = ImageService(self.ai, self.storage, self.settings)
        # Serialises the incremental document rebuilds triggered by parallel
        # chapter completions.
        self._document_locks: dict[str, asyncio.Lock] = {}
        self._jobs: dict[str, asyncio.Task] = {}

    # --- persistence: course/blueprint/document live in Postgres when enabled,
    # research/chapters/assets/exports always stay on the filesystem (below). Each
    # call opens its own short-lived session - this service is a long-lived
    # singleton and generation runs as a detached background task, so it cannot
    # hold one request-scoped session across its whole lifetime. ------------
    async def _save_course(self, record: CourseRecord) -> CourseRecord:
        if self.use_db:
            async with get_database_service() as db:
                return await db.save_course_record(record)
        return self.storage.save_course(record)

    async def _load_course(self, course_id: str) -> CourseRecord:
        if self.use_db:
            async with get_database_service() as db:
                return await db.load_course_record(course_id)
        return self.storage.load_course(course_id)

    async def _list_courses(
        self,
        limit: int = 100,
        offset: int = 0,
        *,
        owner_id: str | None = None,
        review_statuses: list[str] | None = None,
    ) -> list[CourseRecord]:
        if self.use_db:
            async with get_database_service() as db:
                return await db.list_course_records(
                    limit,
                    offset,
                    owner_id=uuid.UUID(owner_id) if owner_id else None,
                    review_statuses=review_statuses,
                )
        records = [self.storage.load_course(cid) for cid in self.storage.list_course_ids()]
        if owner_id is not None:
            records = [r for r in records if r.owner_id == owner_id]
        if review_statuses is not None:
            records = [r for r in records if r.review_status in review_statuses]
        return records

    async def _save_blueprint(self, course_id: str, blueprint: CourseBlueprint) -> None:
        if self.use_db:
            async with get_database_service() as db:
                await db.save_blueprint(course_id, blueprint)
            return
        self.storage.save_blueprint(course_id, blueprint)

    async def _load_blueprint(self, course_id: str) -> CourseBlueprint:
        if self.use_db:
            async with get_database_service() as db:
                return await db.load_blueprint(course_id)
        return self.storage.load_blueprint(course_id)

    async def _has_blueprint(self, course_id: str) -> bool:
        if self.use_db:
            async with get_database_service() as db:
                return await db.has_blueprint(course_id)
        return self.storage.has_blueprint(course_id)

    async def _save_document(self, document: CourseDocument) -> None:
        if self.use_db:
            async with get_database_service() as db:
                await db.save_document(document)
            return
        self.storage.save_document(document)

    async def _load_document(self, course_id: str) -> CourseDocument:
        if self.use_db:
            async with get_database_service() as db:
                return await db.load_document_for_course(course_id)
        return self.storage.load_document(course_id)

    async def _has_document(self, course_id: str) -> bool:
        if self.use_db:
            async with get_database_service() as db:
                return await db.has_document(course_id)
        return self.storage.has_document(course_id)

    # --- public reads, used by the API routes -------------------------------
    async def list_courses(
        self,
        limit: int = 100,
        offset: int = 0,
        *,
        owner_id: str | None = None,
        review_statuses: list[str] | None = None,
    ) -> list[CourseRecord]:
        return await self._list_courses(
            limit, offset, owner_id=owner_id, review_statuses=review_statuses
        )

    async def get_course_record(self, course_id: str) -> CourseRecord:
        return await self._load_course(course_id)

    async def get_blueprint(self, course_id: str) -> CourseBlueprint:
        return await self._load_blueprint(course_id)

    async def has_blueprint(self, course_id: str) -> bool:
        return await self._has_blueprint(course_id)

    async def has_document(self, course_id: str) -> bool:
        return await self._has_document(course_id)

    async def load_document(self, course_id: str) -> CourseDocument:
        return await self._load_document(course_id)

    # --- phase 0: create ---------------------------------------------------
    async def create_course(
        self, course_input: CourseInput, *, run_planner: bool = True, owner_id: str | None = None
    ) -> CourseRecord:
        # Audience/template gate - see audience_gate's own module docstring
        # for the real, confirmed production failure this closes. Checked
        # BEFORE the course record is created at all (fail fast, no partial
        # state) - a no-op unless the template states a real audience AND
        # the course states one too.
        await ensure_template_loaded(course_input.template_id)
        await check_audience_compatibility(
            self.ai, course_audience=course_input.target_audience, template=load_template(course_input.template_id)
        )
        course_id = new_course_id()
        design = course_input.design_models
        # Content Studio Phase 3 - phase-gated approval is an ADDIE concept;
        # SAM already has its own, different iteration-gating mechanism
        # (_sam_iteration_targets) that this never touches or competes with.
        phases = CoursePhases() if design is not None and design.has("addie") and not design.has("sam") else None
        record = CourseRecord(
            course_id=course_id,
            document_id=document_id_for_course(course_id),
            status="created",
            input=course_input,
            template_id=course_input.template_id,
            owner_id=owner_id,
            outline_approved=False,
            phases=phases,
            created_at=utc_now_iso(),
            updated_at=utc_now_iso(),
        )
        record = await self._save_course(record)
        log.info("Created course %s ('%s')", course_id, course_input.course_title)

        if run_planner:
            try:
                # Planning happens in the create request, so it is measured here
                # rather than in the generation waterfall.
                with run_metrics() as metrics:
                    await self.plan_course(record)
                metrics.log_waterfall(f"planning {course_id}")
            except Exception as exc:  # noqa: BLE001 - keep the course, report the failure
                log.exception("Planning failed for %s", course_id)
                record.last_error = f"planner: {exc}"
                record.warnings.append("Planning failed; blueprint not created.")
                record = await self._save_course(record)
                return record
            record = await self._load_course(course_id)
        return record

    # --- Gate 1: outline sign-off -------------------------------------------
    async def approve_outline(self, course_id: str, actor_id: str | None) -> CourseRecord:
        """Sign off the table of contents so generation may begin."""
        record = await self._load_course(course_id)
        if not record.input.toc:
            raise ValidationFailedError("The outline has no chapters to approve")
        if record.outline_approved:
            return record  # idempotent: approving twice changes nothing
        now = utc_now_iso()
        record.outline_approved = True
        record.outline_approved_at = now
        record.outline_approved_by = actor_id
        # Content Studio Phase 3 - approving the outline already *is*
        # approving Analysis + Design (the blueprint carries both); this
        # reuses this one existing action rather than a parallel endpoint.
        if record.phases is not None and record.phases.analysis_design.status != "approved":
            record.phases.analysis_design = PhaseApproval(status="approved", approved_at=now, approved_by=actor_id)
        record.updated_at = now
        record = await self._save_course(record)
        log.info("Outline approved for %s by %s", course_id, actor_id)
        return record

    # --- Content Studio Phase 3: ADDIE phase-gated approval -----------------
    async def approve_phase(self, course_id: str, phase: CoursePhase, actor_id: str | None) -> CourseRecord:
        """Sign off one ADDIE phase so the next may proceed. See CoursePhases'
        own docstring for why there are 3 real phases, not 5: `analysis_design`
        is approved via `approve_outline` instead (the blueprint already
        carries both, so that's the single source of truth for it, not this
        method) - calling this with that phase is a client error."""
        record = await self._load_course(course_id)
        if record.phases is None:
            raise ConflictError(f"Course '{course_id}' does not have phase-gated approval active")
        if phase == "analysis_design":
            raise ConflictError("Analysis & Design is approved via approve_outline, not approve_phase")

        current = getattr(record.phases, phase)
        if current.status == "approved":
            return record  # idempotent: approving twice changes nothing

        if phase == "development":
            if record.phases.analysis_design.status != "approved":
                raise ConflictError("Analysis & Design must be approved before Development")
            if current.status != "in_review":
                raise ConflictError("Development has not finished generating yet")
        elif phase == "implementation_evaluation":
            if record.phases.development.status != "approved":
                raise ConflictError("Development must be approved before Implementation & Evaluation")

        now = utc_now_iso()
        setattr(record.phases, phase, PhaseApproval(status="approved", approved_at=now, approved_by=actor_id))
        if phase == "development" and record.phases.implementation_evaluation.status == "pending":
            # Free to compute (app.course.design_models.design_outputs is an
            # instant derived summary, no AI call) - no separate "generate"
            # trigger needed, so it's ready to review the moment Development
            # is approved.
            record.phases.implementation_evaluation.status = "in_review"
        record.updated_at = now
        record = await self._save_course(record)
        log.info("Phase %s approved for %s by %s", phase, course_id, actor_id)
        return record

    def _require_outline_approved(self, record: CourseRecord) -> None:
        # None = a course from before the gate existed; never block it.
        if self.settings.require_outline_approval and record.outline_approved is False:
            raise ConflictError(
                "The outline has not been approved yet. Review the table of contents and "
                "approve it before generating the course."
            )

    # --- review/approval workflow -------------------------------------------
    # draft -> in_review -> approved
    #                     -> changes_requested -> in_review (resubmit) -> ...
    # State transitions only; *who* may call these lives at the API layer
    # (app/api/course_authorization.py, app/api/dependencies.require_roles),
    # matching how ownership is checked outside CourseService everywhere else.
    _RESUBMITTABLE_STATUSES = ("draft", "changes_requested")

    async def submit_for_review(self, course_id: str, actor_id: str | None) -> CourseRecord:
        record = await self._load_course(course_id)
        if record.review_status not in self._RESUBMITTABLE_STATUSES:
            raise ConflictError(
                f"Course cannot be submitted for review from status '{record.review_status}'"
            )
        # MOM quality-governance follow-up: `record.status == "ready"` alone
        # does NOT reliably mean every blueprint-planned chapter exists - it
        # only reflects whether the chapters a given `generate()` call
        # targeted succeeded (targeted/partial generation is supported), so
        # a partially-generated course can read "ready" while chapters are
        # still entirely unattempted. This independently verifies the real
        # chapter inventory against `record.chapters` (the stable,
        # blueprint-derived expected set) rather than trusting `status`.
        inventory_issues = await self._verify_inventory(record)
        if inventory_issues:
            raise IncompleteChapterInventoryError(
                f"Course '{course_id}' cannot be submitted for review: "
                f"{len(inventory_issues)} expected chapter(s) are missing or unreadable",
                details={"issues": [i.model_dump(mode="json") for i in inventory_issues]},
            )
        # Content Studio Phase 3 - for an ADDIE course with phase-gating
        # active, every phase must be stepped through in order before the
        # whole-course review workflow (unchanged otherwise) can start.
        if record.phases is not None and record.phases.implementation_evaluation.status != "approved":
            raise ConflictError(
                f"Course '{course_id}' cannot be submitted for review: Implementation & Evaluation "
                "has not been approved yet"
            )
        now = utc_now_iso()
        record.review_status = "in_review"
        # Clear the previous reviewer's note - it's stale once the author has
        # acted on it and resubmitted; the audit trail below keeps it.
        record.review_comment = None
        record.reviewer_id = None
        record.reviewed_at = None
        record.review_history = [
            *record.review_history,
            ReviewHistoryEntry(action="submitted", by=actor_id, at=now),
        ]
        record.updated_at = now
        record = await self._save_course(record)
        log.info("Course %s submitted for review", course_id)
        await self._artifact_memory("submit", record, actor_id)
        try:
            notifier = get_notification_service()
            await notifier.notify(
                await notifier.reviewers(),
                "review_requested",
                f"Review requested: \u201c{record.input.course_title}\u201d",
                "A course was submitted for your review.",
                course_id=course_id,
                link=f"/review/{record.document_id}",
            )
        except Exception as exc:  # noqa: BLE001 - never blocks the submission
            log.warning("Could not notify reviewers for %s: %s", course_id, exc)
        return record

    async def approve_course(
        self, course_id: str, reviewer_id: str, comment: str | None = None
    ) -> CourseRecord:
        """Ordinary approval - deliberately free of any override parameter
        (see OverrideApprovalRequest's own docstring and the four
        `approve_course_override_*` methods below): every quality gate
        below is fully enforced, with no bypass available here."""
        record = await self._load_course(course_id)
        if record.review_status != "in_review":
            raise ConflictError(
                f"Course is not ready for review approval (status '{record.review_status}')"
            )
        inventory_issues, report, eval_error = await self._evaluate_quality_for_approval(record)
        if inventory_issues:
            raise IncompleteChapterInventoryError(
                f"Course '{course_id}' cannot be approved: "
                f"{len(inventory_issues)} expected chapter(s) are missing or unreadable",
                details={"issues": [i.model_dump(mode="json") for i in inventory_issues]},
            )
        if eval_error is not None:
            raise QualityEvaluationFailedError(
                f"Quality evaluation could not be completed for '{course_id}': {eval_error}"
            ) from eval_error
        blocking = report.approval_blocking_findings if report is not None else []
        if blocking:
            raise QualityApprovalBlockedError(
                f"Course '{course_id}' has {len(blocking)} unresolved quality blocker(s)",
                details={"findings": [f.model_dump(mode="json") for f in blocking]},
            )
        # origin/visual-and-flowchart's separate, orthogonal gate - only
        # engages for a course with uploaded sources, checking its
        # fact-check audit rather than structural/code/reviewer findings.
        # Preserved alongside the quality gate above, never replacing it.
        if self.settings.require_findings_resolved:
            blockers = approval_blockers(
                has_sources=bool(record.input.source_ids),
                audit=get_audit_service().load(course_id),
            )
            if blockers:
                raise ConflictError("Final approval is blocked: " + " ".join(blockers))
        now = utc_now_iso()
        record.review_status = "approved"
        record.review_comment = comment
        record.reviewer_id = reviewer_id
        record.reviewed_at = now
        record.review_history = [
            *record.review_history,
            ReviewHistoryEntry(action="approved", by=reviewer_id, at=now, comment=comment),
        ]
        record.updated_at = now
        record = await self._save_course(record)
        log.info("Course %s approved by %s", course_id, reviewer_id)
        await self._artifact_memory("approve", record, reviewer_id, comment)
        await self._tell_author(
            record, "course_approved", f"\u201c{record.input.course_title}\u201d was approved",
            comment or "A reviewer gave it final approval.",
        )
        return record

    async def _verify_inventory(self, record: CourseRecord) -> list[ChapterInventoryIssue]:
        expected_ids = [c.chapter_id for c in record.chapters]
        return self.storage.verify_chapter_inventory(record.course_id, expected_ids)

    def _verify_research_citations(
        self, course_id: str, chapters: list[GeneratedChapter]
    ) -> list[ChapterResearchIssue]:
        """Deterministic, chapter-level check (MOM quality-governance
        follow-up, Phase 3.8C): does this chapter's persisted research
        artifact record at least one non-blank reference URL? A non-blank
        URL is only evidence a reference was recorded - it never proves a
        claim is true or reliably sourced (see
        app.services.quality_framework.research_findings for the exact
        finding this becomes, and ChapterResearchIssue's own docstring).

        Deliberately narrow:
        - A genuinely MISSING research artifact is skipped, not flagged -
          many chapters predate this check and never had one; that is
          legacy-compatible, not a defect.
        - A successfully-loaded `mode == "mock"` artifact is exempt -
          offline/test-pipeline research is not real research.
        - An EXISTING but unreadable/corrupt artifact fails closed
          (`status="unreadable"`) rather than being silently treated as
          "missing" - `has_research` already confirmed its presence, so
          its unreadability is itself the finding."""
        issues: list[ChapterResearchIssue] = []
        for chapter in chapters:
            if not self.storage.has_research(course_id, chapter.chapter_id, chapter.chapter_number):
                continue  # genuinely absent - legacy compatibility, never a finding
            try:
                research = self.storage.load_research(
                    course_id, chapter.chapter_id, chapter.chapter_number
                )
            except (NotFoundError, ValueError, OSError) as exc:
                # Narrow, expected failure modes for an artifact `has_research`
                # just confirmed exists: ValueError covers a JSON parse
                # failure, a text-decoding failure, and a pydantic schema-
                # validation failure (all ValueError subclasses); OSError
                # covers a filesystem read failure; NotFoundError covers the
                # narrow TOCTOU race where the file is removed between the
                # `has_research` check above and this read. Anything else is
                # a genuine bug and must propagate, never be reclassified as
                # "the artifact is corrupt".
                issues.append(
                    ChapterResearchIssue(
                        chapter_id=chapter.chapter_id, status="unreadable", detail=str(exc)[:500]
                    )
                )
                continue
            if research.mode == "mock":
                continue  # offline/test-pipeline research, not real research
            has_citation = any(str(ref.url or "").strip() for ref in research.payload.references)
            if not has_citation:
                issues.append(ChapterResearchIssue(chapter_id=chapter.chapter_id, status="uncited"))
        return issues

    async def _evaluate_quality_for_approval(
        self, record: CourseRecord
    ) -> tuple[list[ChapterInventoryIssue], QualityReport | None, Exception | None]:
        """Never raises - the caller (plain `approve_course` or one of the
        four `approve_course_override_*` methods) decides what each
        category of problem means for it. Always computes all three
        pieces (inventory issues, report, evaluation error) so an override
        has the full picture to build its audit evidence from, even when
        it only ultimately needs one of them."""
        inventory_issues = await self._verify_inventory(record)
        report: QualityReport | None = None
        eval_error: Exception | None = None
        try:
            chapters = self.storage.load_all_chapters(record.course_id)
            document = (
                await self._load_document(record.course_id)
                if await self._has_document(record.course_id)
                else None
            )
            research_issues = self._verify_research_citations(record.course_id, chapters)
            report = build_course_quality_report(
                course_id=record.course_id,
                document_id=document.document_id if document else "",
                chapters=chapters,
                document=document,
                inventory_issues=inventory_issues,
                research_issues=research_issues,
            )
        except Exception as exc:  # noqa: BLE001 - reported to the caller, never swallowed silently
            eval_error = exc
        return inventory_issues, report, eval_error

    async def approval_quality_blockers(self, record: CourseRecord) -> list[str]:
        """What the quality gate would refuse approval for, as sentences: the same check `approve_course`
        runs, so the review screen can show it before anyone clicks Approve. Never raises."""
        from app.course.review_brief import quality_gate_blockers

        try:
            inventory_issues, report, eval_error = await self._evaluate_quality_for_approval(record)
            blocking = report.approval_blocking_findings if report is not None else []
            return quality_gate_blockers(inventory_issues, blocking, eval_error)
        except Exception as exc:  # noqa: BLE001 - the brief still renders without it
            log.warning("Could not evaluate approval blockers for %s: %s", record.course_id, exc)
            return []

    async def approval_review_items(self, record: CourseRecord) -> list[str]:
        """Root-cause fix (visual-accuracy architecture audit): the review
        screen's counterpart to `approval_quality_blockers` above, for the
        genuinely-uncertain middle case that gate deliberately never blocks
        on - `QualityReport.review_findings` (severity == "blocker" AND
        verification_status == "unverified"). Never raises, same contract
        as `approval_quality_blockers`; an evaluation failure here is
        already surfaced separately via that method's own `eval_error`
        handling, so this one simply reports nothing rather than
        duplicating it."""
        from app.course.review_brief import quality_gate_review_items

        try:
            _inventory_issues, report, _eval_error = await self._evaluate_quality_for_approval(record)
            review = report.review_findings if report is not None else []
            return quality_gate_review_items(review)
        except Exception as exc:  # noqa: BLE001 - the brief still renders without it
            log.warning("Could not evaluate review items for %s: %s", record.course_id, exc)
            return []

    # --- admin-only quality-gate overrides ----------------------------------
    # Four distinct, server-enforced bypasses (MOM quality-governance
    # follow-up) - each lifts exactly ONE gate and no other. All four still
    # require `review_status == "in_review"` (the same precondition as plain
    # `approve_course`) and still run every OTHER gate normally: an override
    # for one category never silently waves through a different, unrelated
    # problem - including the source/fact-check audit gate below, which none
    # of the four is scoped to lift. See ReviewHistoryEntry.action /
    # OverrideEvidence for the audit-trail shape this persists.
    async def _approve_with_override(
        self,
        course_id: str,
        admin_id: str,
        reason: str,
        *,
        action: str,
    ) -> CourseRecord:
        if not reason or not reason.strip():
            raise ValidationFailedError("A reason is required to override the quality gate")
        record = await self._load_course(course_id)
        if record.review_status != "in_review":
            raise ConflictError(
                f"Course is not ready for review approval (status '{record.review_status}')"
            )
        inventory_issues, report, eval_error = await self._evaluate_quality_for_approval(record)
        evidence = OverrideEvidence()

        if inventory_issues and action != "override_approved_incomplete_chapters":
            # This override is scoped to a different category - an
            # incomplete inventory is never silently waved through by it.
            raise IncompleteChapterInventoryError(
                f"Course '{course_id}' cannot be approved: "
                f"{len(inventory_issues)} expected chapter(s) are missing or unreadable",
                details={"issues": [i.model_dump(mode="json") for i in inventory_issues]},
            )
        if inventory_issues:
            evidence.affected_chapters = [
                {"chapter_id": i.chapter_id, "status": i.status, "detail": i.detail}
                for i in inventory_issues
            ]
        elif action == "override_approved_incomplete_chapters":
            raise ValidationFailedError(
                "This course's chapter inventory is already complete; use normal approval instead"
            )

        if eval_error is not None:
            if action != "override_approved_evaluation_failure":
                raise QualityEvaluationFailedError(
                    f"Quality evaluation could not be completed for '{course_id}': {eval_error}"
                ) from eval_error
            evidence.evaluation_error = str(eval_error)[:500]
        elif action == "override_approved_evaluation_failure":
            raise ValidationFailedError(
                "Quality evaluation succeeded for this course; use normal approval instead"
            )
        else:
            assert report is not None
            # Inventory issues are handled above, via their own category -
            # never double-counted here as a "confirmed blocker" too.
            remaining = [
                f
                for f in report.approval_blocking_findings
                if f.reason != "incomplete_chapter_inventory"
            ]
            confirmed = [f for f in remaining if f.verification_status == "independently_verified"]
            verification_failed = [f for f in remaining if f.verification_status == "verification_failed"]

            if confirmed and action != "override_approved_blockers":
                raise QualityApprovalBlockedError(
                    f"Course '{course_id}' has {len(confirmed)} confirmed quality blocker(s)",
                    details={"category": "confirmed_blockers", "findings": [f.model_dump(mode="json") for f in confirmed]},
                )
            if verification_failed and action != "override_approved_verification_failed":
                raise QualityApprovalBlockedError(
                    f"Course '{course_id}' has {len(verification_failed)} verification-failed "
                    "quality blocker(s)",
                    details={
                        "category": "verification_failed",
                        "findings": [f.model_dump(mode="json") for f in verification_failed],
                    },
                )
            if action == "override_approved_blockers":
                if not confirmed:
                    raise ValidationFailedError(
                        "No confirmed blocking findings to override; use normal approval instead"
                    )
                evidence.standards_version = report.standards_version
                evidence.findings = [f.model_dump(mode="json") for f in confirmed]
            if action == "override_approved_verification_failed":
                if not verification_failed:
                    raise ValidationFailedError(
                        "No verification-failed findings to override; use normal approval instead"
                    )
                evidence.findings = [f.model_dump(mode="json") for f in verification_failed]
                verifiers = sorted({f.verifier for f in verification_failed if f.verifier})
                evidence.verifier = ", ".join(verifiers) if verifiers else None
                errors = [f.verification_error for f in verification_failed if f.verification_error]
                evidence.verification_error = "; ".join(errors)[:1000] if errors else None

        # None of the four actions above is scoped to the source/fact-check
        # audit gate (origin/visual-and-flowchart) - per this method's own
        # docstring, an override for one category must never silently waive
        # a different, unrelated one. Same check, same failure policy, same
        # error as plain `approve_course` below - just enforced here too.
        if self.settings.require_findings_resolved:
            blockers = approval_blockers(
                has_sources=bool(record.input.source_ids),
                audit=get_audit_service().load(course_id),
            )
            if blockers:
                raise ConflictError("Final approval is blocked: " + " ".join(blockers))

        now = utc_now_iso()
        record.review_status = "approved"
        record.review_comment = reason
        record.reviewer_id = admin_id
        record.reviewed_at = now
        record.review_history = [
            *record.review_history,
            ReviewHistoryEntry(
                action=action, by=admin_id, at=now, comment=reason, override_evidence=evidence
            ),
        ]
        record.updated_at = now
        record = await self._save_course(record)
        log.info("Course %s approved via %s by %s", course_id, action, admin_id)
        return record

    async def approve_course_override_blockers(
        self, course_id: str, admin_id: str, reason: str
    ) -> CourseRecord:
        return await self._approve_with_override(
            course_id, admin_id, reason, action="override_approved_blockers"
        )

    async def approve_course_override_verification_failed(
        self, course_id: str, admin_id: str, reason: str
    ) -> CourseRecord:
        return await self._approve_with_override(
            course_id, admin_id, reason, action="override_approved_verification_failed"
        )

    async def approve_course_override_evaluation_failure(
        self, course_id: str, admin_id: str, reason: str
    ) -> CourseRecord:
        return await self._approve_with_override(
            course_id, admin_id, reason, action="override_approved_evaluation_failure"
        )

    async def approve_course_override_incomplete_chapters(
        self, course_id: str, admin_id: str, reason: str
    ) -> CourseRecord:
        return await self._approve_with_override(
            course_id, admin_id, reason, action="override_approved_incomplete_chapters"
        )

    async def request_changes(
        self, course_id: str, reviewer_id: str, comment: str
    ) -> CourseRecord:
        record = await self._load_course(course_id)
        if record.review_status != "in_review":
            raise ConflictError(
                f"Course is not ready for review (status '{record.review_status}')"
            )
        if not comment.strip():
            raise ValidationFailedError("A reason is required when requesting changes")
        now = utc_now_iso()
        record.review_status = "changes_requested"
        record.review_comment = comment
        record.reviewer_id = reviewer_id
        record.reviewed_at = now
        record.review_history = [
            *record.review_history,
            ReviewHistoryEntry(action="changes_requested", by=reviewer_id, at=now, comment=comment),
        ]
        record.updated_at = now
        record = await self._save_course(record)
        log.info("Course %s sent back for changes by %s", course_id, reviewer_id)
        await self._artifact_memory("request_changes", record, reviewer_id, comment)
        await self._tell_author(
            record, "changes_requested", f"Changes requested on \u201c{record.input.course_title}\u201d", comment
        )
        return record

    # --- artifact memory (Memory 2) ----------------------------------------------
    # The review workflow above decides; artifact memory follows. Submitting captures the course's
    # artifacts for review, approving approves (and locks) them with it, sending back returns them.
    # Like the notifications, this never blocks or changes the workflow: a failure here is logged.
    async def _artifact_memory(self, action: str, record: CourseRecord, actor_id: str | None, comment: str | None = None) -> None:
        if not (self.use_db and self.settings.enable_artifact_memory):
            return
        try:
            from app.artifacts.service import get_artifact_service
            from app.services.document_service import get_document_service

            service = get_artifact_service()
            if action in ("submit", "approve"):
                # On approval the document is captured again first: a reviewer may have edited it under review,
                # and what is approved must be what the reviewer saw last.
                document = await get_document_service().load(record.document_id)
                offered = {p.chapter_id: [ref for use in p.sources_offered for ref in use.refs] for p in record.chapters}
                await service.sync_course(
                    course_id=record.course_id, course_title=record.input.course_title, document=document, offered=offered,
                    generation_run_id=record.run.job_id if record.run else None,
                    model_info={"generated_with": document.meta.generated_with, "template_id": record.template_id}, actor_id=actor_id,
                )
            if action == "approve":
                await service.approve_course(record.course_id, actor_id, comment)
            elif action == "request_changes":
                await service.request_changes_course(record.course_id, actor_id, comment or "")
        except Exception as exc:  # noqa: BLE001 - never blocks the review
            log.warning("Artifact memory could not follow '%s' for %s: %s", action, record.course_id, exc)

    # --- activity log --------------------------------------------------------
    # A thin, additive log alongside the actions above and the API routes that
    # call them - it never gates or changes those actions, just records that
    # they happened. No-ops in filesystem/offline mode (no DB to log to).
    async def record_activity(
        self,
        course_id: str,
        user_id: str | None,
        user_email: str | None,
        action: str,
        message: str | None = None,
    ) -> None:
        if not self.use_db:
            return
        async with get_database_service() as db:
            await db.record_activity(
                course_id,
                uuid.UUID(user_id) if user_id else None,
                user_email,
                action,
                message,
            )

    async def list_activities(
        self, course_id: str, limit: int = 50, offset: int = 0
    ) -> list[CourseActivityEntry]:
        if not self.use_db:
            return []
        async with get_database_service() as db:
            return await db.list_activities(course_id, limit, offset)

    async def list_activities_for_owner(
        self, owner_id: str, limit: int = 50, offset: int = 0
    ) -> list[WorkspaceActivityEntry]:
        """The workspace-wide feed - every activity entry across every
        course `owner_id` owns, newest first. Same DB-only contract as
        `list_activities`: a filesystem-only deployment has no audit log to
        aggregate, so this returns empty rather than raising."""
        if not self.use_db:
            return []
        async with get_database_service() as db:
            return await db.list_activities_for_owner(uuid.UUID(owner_id), limit, offset)

    async def list_generation_runs(
        self, course_id: str, limit: int = 20, offset: int = 0
    ) -> list[GenerationRunEntry]:
        if not self.use_db:
            return []
        async with get_database_service() as db:
            return await db.list_generation_runs(course_id, limit, offset)

    async def count_model_calls_in_window(self, *, model: str, start: datetime, end: datetime) -> int:
        """Admin-only cross-course real call count (see app.api.admin's
        MAI-Image-2.6 cost reconciliation endpoint) - 0 for a
        filesystem-only deployment (use_db False), same "nothing to
        aggregate" contract as list_activities/list_generation_runs above."""
        if not self.use_db:
            return 0
        async with get_database_service() as db:
            return await db.count_model_calls_in_window(model=model, start=start, end=end)

    async def get_latest_model_usage(self, course_id: str) -> dict | None:
        """Admin-only (see app.api.admin's model-usage endpoint) - the full
        per-call AI model usage list from the most recent generation run.
        None when nothing has ever been generated/persisted for this
        course (mock mode, or no run yet) - never fabricated."""
        if not self.use_db:
            return None
        async with get_database_service() as db:
            return await db.get_latest_generation_run_model_usage(course_id)

    async def get_quality_report(self, course_id: str) -> QualityReport:
        """On-demand quality report for a course - available any time after
        generation, not only at the moment `_finalise` runs (see that
        method's own comment on why it isn't snapshotted). Reads only
        already-persisted chapters/document, so it reflects the course's
        CURRENT state, including any hand-edits made since generation."""
        await self.get_course_record(course_id)  # raises NotFoundError if unknown
        try:
            chapters = self.storage.load_all_chapters(course_id)
            document = (
                await self._load_document(course_id) if await self._has_document(course_id) else None
            )
            research_issues = self._verify_research_citations(course_id, chapters)
            return build_course_quality_report(
                course_id=course_id,
                document_id=document.document_id if document else "",
                chapters=chapters,
                document=document,
                research_issues=research_issues,
            )
        except Exception as exc:  # noqa: BLE001 - a crashed computation is its own distinct category
            raise QualityEvaluationFailedError(
                f"Quality evaluation could not be completed for '{course_id}': {exc}"
            ) from exc

    # --- phase 1: plan -----------------------------------------------------
    async def plan_course(self, record: CourseRecord) -> CourseBlueprint:
        with metrics_phase("planner"):
            blueprint = await self.planner.plan(record.input)
            # Planned per-chapter summaries are the contract that lets chapters be
            # written in parallel, so make sure none are missing.
            await self.planner.ensure_planned_summaries(blueprint, record.input)
        await self._save_blueprint(record.course_id, blueprint)
        record.has_blueprint = True
        record.status = "planned"
        record.chapters = [
            ChapterProgress(chapter_id=chapter.id, title=chapter.title)
            for chapter in blueprint.chapters
        ]
        # Content Studio Phase 3 - the blueprint (Analysis + Design content)
        # now exists and is ready to approve. Never regresses an already-
        # approved phase (a later re-plan, if ever called, must not silently
        # unapprove it).
        if record.phases is not None and record.phases.analysis_design.status == "pending":
            record.phases.analysis_design.status = "in_review"
        await self._save_course(record)
        return blueprint

    async def improve_toc(self, request: ImproveTocRequest) -> ImproveTocResponse:
        return await self.planner.improve_toc(request)

    # --- generation entrypoint --------------------------------------------
    async def start_generation(
        self, course_id: str, request: GenerateRequest
    ) -> GenerateResponse:
        """Background by default: return a job id immediately and let the caller poll.

        A 40-minute blocking HTTP request is one proxy timeout away from throwing
        away the whole run; the frontend already polls the course record.
        """
        record = await self._load_course(course_id)
        self._require_outline_approved(record)

        if request.mode == "sync":
            # A real, confirmed gap: a sync-mode call used to run `generate()`
            # with no job_id at all (`job_id=""` is the parameter's own
            # default), which made `_record_generation_run`'s own `if not
            # self.use_db or not job_id: return` guard silently skip
            # persisting that run's history AND its model-usage record (see
            # MOM Phase 2.2) - every sync-mode generation left no audit trail
            # whatsoever. Background mode already mints a job_id up front
            # (`new_id("job")` just below); sync mode now does the same.
            return await self.generate(course_id, request, job_id=new_id("job"))

        existing = self._jobs.get(course_id)
        if existing is not None and not existing.done():
            run = record.run or RunInfo()
            log.info("Generation already running for %s (job %s)", course_id, run.job_id)
            return GenerateResponse(
                course_id=course_id,
                document_id=record.document_id,
                status=record.status,
                mode="background",
                job_id=run.job_id,
                accepted=True,
            )

        # Cross-process guard: `self._jobs` only protects against a second
        # call *within this same process* - it's empty right after a
        # restart, or in a second process entirely. A persisted run that
        # still looks "queued"/"running" AND was updated recently (every
        # chapter/image completion bumps `run.updated_at`) is trusted as
        # genuinely still in flight somewhere and refused here; once it goes
        # stale past `generation_heartbeat_stale_seconds`, it's treated the
        # same way the crash-recovery startup scan treats it - abandoned,
        # safe to start fresh (normally caught earlier by that scan, but
        # this covers the gap between a crash and the next restart).
        if record.run and record.run.state in ("queued", "running") and self._run_heartbeat_fresh(record.run):
            log.info("Generation already running for %s elsewhere (job %s)", course_id, record.run.job_id)
            return GenerateResponse(
                course_id=course_id,
                document_id=record.document_id,
                status=record.status,
                mode="background",
                job_id=record.run.job_id,
                accepted=True,
            )

        job_id = new_id("job")
        record.run = RunInfo(
            job_id=job_id,
            state="queued",
            mode="background",
            started_at=utc_now_iso(),
            updated_at=utc_now_iso(),
            chapters_total=len(request.chapter_ids or record.chapters) or len(record.chapters),
            writing_mode=self.settings.writing_mode,
            # Carried over, not reset - see the matching comment in
            # generate()'s own RunInfo reconstruction.
            retry_count=record.run.retry_count if record.run else 0,
        )
        record.last_error = None
        await self._save_course(record)

        task = asyncio.create_task(self._run_job(course_id, request, job_id))
        self._jobs[course_id] = task
        task.add_done_callback(lambda _: self._jobs.pop(course_id, None))

        return GenerateResponse(
            course_id=course_id,
            document_id=record.document_id,
            status=record.status,
            mode="background",
            job_id=job_id,
            accepted=True,
        )

    async def _run_job(self, course_id: str, request: GenerateRequest, job_id: str) -> None:
        try:
            try:
                await self.generate(course_id, request, job_id=job_id)
            except asyncio.CancelledError:  # pragma: no cover
                await self._patch_run(course_id, state="cancelled")
                raise
            except Exception as exc:  # noqa: BLE001 - a background run must not vanish silently
                log.exception("Background generation failed for %s", course_id)
                await self._patch_run(course_id, state="failed", error=str(exc)[:500])
                try:
                    record = await self._load_course(course_id)
                    record.status = "failed"
                    record.last_error = str(exc)[:500]
                    await self._save_course(record)
                except Exception:  # pragma: no cover
                    pass
                await self._record_generation_run(course_id, job_id, "failed", error=str(exc)[:500])
        finally:
            # Nothing is "currently streaming" once the run (however it
            # ended) is over - bounds the hub's memory and lets a fresh SSE
            # subscriber know there's nothing left to replay.
            get_stream_hub().clear_course(course_id)

    def _run_heartbeat_fresh(self, run: RunInfo) -> bool:
        if not run.updated_at:
            return False
        try:
            updated = datetime.fromisoformat(run.updated_at)
        except ValueError:  # pragma: no cover
            return False
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - updated).total_seconds()
        return age < self.settings.generation_heartbeat_stale_seconds

    async def recover_interrupted_courses(self) -> list[str]:
        """Crash-recovery startup scan (see app/main.py's lifespan). On a
        fresh process, `self._jobs` is empty - any course whose persisted
        run was left "queued"/"running" was therefore orphaned by whatever
        stopped the previous process, not something actually in flight.
        Marks each "interrupted" and, up to
        `settings.generation_max_auto_resume_retries` times total, resumes
        it automatically from its now-consistent per-stage checkpoints (see
        `_generate_chapter`). Past that limit it's left "interrupted" for a
        human to resume via `POST /generate {"resume": true}` - bounds a
        crash-loop for a course whose own content reliably kills the
        process. Best-effort and never raises: one bad course record must
        never block the rest of startup.
        """
        recovered: list[str] = []
        try:
            course_ids = await self._interrupted_course_ids()
        except Exception:  # noqa: BLE001 - startup must not be blocked
            log.exception("Crash-recovery scan could not list courses")
            return recovered
        for course_id in course_ids:
            try:
                record = await self._load_course(course_id)
                if not record.run or record.run.state not in ("queued", "running"):
                    continue
                retry_count = record.run.retry_count
                record.run.state = "interrupted"
                await self._save_course(record)
                recovered.append(course_id)
                log.warning("Course %s was interrupted by a backend restart", course_id)
                if retry_count < self.settings.generation_max_auto_resume_retries:
                    await self._patch_run(course_id, retry_count=retry_count + 1)
                    await self.start_generation(course_id, GenerateRequest(resume=True))
                else:
                    log.warning(
                        "Course %s already auto-resumed %s time(s) - leaving for manual resume",
                        course_id, retry_count,
                    )
            except Exception:  # noqa: BLE001 - one bad course must not sink the scan
                log.exception("Crash-recovery could not process %s", course_id)
        return recovered

    async def _interrupted_course_ids(self) -> list[str]:
        if self.use_db:
            async with get_database_service() as db:
                return await db.list_course_ids_by_run_state(["queued", "running"])
        ids: list[str] = []
        for course_id in self.storage.list_course_ids():
            try:
                record = self.storage.load_course(course_id)
            except Exception:  # noqa: BLE001 - skip an unreadable course record
                continue
            if record.run and record.run.state in ("queued", "running"):
                ids.append(course_id)
        return ids

    async def job_state(self, course_id: str) -> RunInfo | None:
        try:
            record = await self._load_course(course_id)
            return record.run
        except NotFoundError:
            return None

    async def cancel_generation(self, course_id: str) -> bool:
        """Stop a running/queued generation. Returns True if a live task was
        actually cancelled, False if there was nothing in-memory to cancel
        (already finished, or this process didn't start it - e.g. after a
        restart). Either way, a stale "queued"/"running" record is patched
        to "cancelled" so the course record reflects reality.

        No special handling is needed inside the pipeline itself:
        `asyncio.Task.cancel()` raises `CancelledError` at whatever await
        point is currently suspended (an AI call, or a `gather` over chapter/
        image workers - cancelling the outer task cancels every pending
        child too), which propagates up to `_run_job`'s existing
        `except asyncio.CancelledError` handler. `CancelledError` is a
        `BaseException`, not `Exception`, since Python 3.8 - none of the
        pipeline's `except Exception` blocks can accidentally swallow it and
        keep working after a cancel.
        """
        task = self._jobs.get(course_id)
        cancelled_live = False
        if task is not None and not task.done():
            task.cancel()
            cancelled_live = True
        try:
            record = await self._load_course(course_id)
        except NotFoundError:
            return cancelled_live
        if record.run and record.run.state in ("queued", "running"):
            await self._patch_run(course_id, state="cancelled")
        return cancelled_live

    # --- phases 2+3: generate ---------------------------------------------
    async def generate(
        self, course_id: str, request: GenerateRequest, *, job_id: str = ""
    ) -> GenerateResponse:
        started = time.perf_counter()

        with run_metrics() as metrics:
            record = await self._load_course(course_id)
            if not await self._has_blueprint(course_id):
                await self.plan_course(record)
                record = await self._load_course(course_id)
            blueprint = await self._load_blueprint(course_id)
            await ensure_template_loaded(blueprint.template_id or record.template_id)
            template = load_template(blueprint.template_id or record.template_id)

            targets = self._select_chapters(blueprint, request)
            targets = self._sam_iteration_targets(course_id, record, blueprint, request, targets)
            # Kept on the record (an extra field) so every chapter task of this
            # run sees it; cleared when a run carries none.
            record.sam_feedback = request.sam_feedback.strip()
            if request.resume:
                # Stage-level, not chapter-level: a chapter that was written
                # but not yet reviewed (crash mid-review) still goes through
                # `_generate_chapter`, which now resumes it straight into the
                # review stage rather than repaying the write call - see its
                # own docstring. Only a chapter whose persisted progress
                # already shows BOTH written and reviewed is skipped
                # entirely, never one that's merely "has some file."
                progress_by_id = {p.chapter_id: p for p in record.chapters}
                targets = [
                    chapter
                    for chapter in targets
                    if not (
                        (p := progress_by_id.get(chapter.id))
                        and p.written
                        and p.reviewed
                    )
                ]
                log.info("Resuming %s: %s chapters left", course_id, len(targets))
            if not targets:
                if request.resume:
                    return await self._finalise(
                        record=record,
                        blueprint=blueprint,
                        template=template,
                        request=request,
                        generated=[],
                        failed=[],
                        warnings=["Nothing left to generate."],
                        started=started,
                        job_id=job_id,
                        metrics_summary=metrics.summary(),
                        metrics_obj=metrics,
                    )
                raise ValidationFailedError("No matching chapters to generate")

            record.run = RunInfo(
                job_id=job_id or (record.run.job_id if record.run else ""),
                state="running",
                mode=request.mode,
                started_at=record.run.started_at if record.run else utc_now_iso(),
                updated_at=utc_now_iso(),
                chapters_total=len(targets),
                chapters_done=0,
                writing_mode=self.settings.writing_mode,
                # Carried over, not reset - this is the crash-recovery
                # auto-resume counter (see recover_interrupted_courses); a
                # resumed run must not look like a fresh, never-retried one.
                retry_count=record.run.retry_count if record.run else 0,
            )
            await self._save_course(record)

            warnings: list[str] = []

            # --- research (concurrent, cached) ------------------------------
            research_map = {}
            if not request.skip_research:
                record.status = "researching"
                await self._save_course(record)
                research_map = await self.research.research_chapters(
                    course_id=course_id,
                    blueprint=blueprint,
                    chapters=targets,
                    course_input=record.input,
                    force=request.force,
                    deep_chapter_ids=set(request.deep_research_chapter_ids or []),
                )
                for chapter in targets:
                    if chapter.id not in research_map:
                        warnings.append(f"{chapter.id}: research unavailable, wrote without it")

            # --- the creator's own documents (ground truth) ----------------
            research_map, source_warnings = await self._attach_source_excerpts(
                record, targets, research_map
            )
            warnings.extend(source_warnings)

            # --- write + review --------------------------------------------
            record.status = "writing"
            await self._save_course(record)

            written = self._existing_summaries(course_id, targets)
            parallel = self.settings.writing_mode == "parallel"

            if parallel:
                generated, failed = await self._write_parallel(
                    record=record,
                    blueprint=blueprint,
                    template=template,
                    targets=targets,
                    research_map=research_map,
                    written=written,
                    request=request,
                )
            else:
                generated, failed = await self._write_sequential(
                    record=record,
                    blueprint=blueprint,
                    template=template,
                    targets=targets,
                    research_map=research_map,
                    written=written,
                    request=request,
                )

            # --- cross-chapter continuity ---------------------------------
            if parallel and self.settings.continuity_pass and len(generated) > 1:
                warnings.extend(await self._continuity_warnings(course_id, blueprint))

            record = await self._load_course(course_id)
            return await self._finalise(
                record=record,
                blueprint=blueprint,
                template=template,
                request=request,
                generated=generated,
                failed=failed,
                warnings=warnings,
                started=started,
                job_id=job_id,
                metrics_summary=None,
                metrics_obj=metrics,
            )

    # --- writing strategies -----------------------------------------------
    async def _write_parallel(
        self,
        *,
        record: CourseRecord,
        blueprint: CourseBlueprint,
        template: CourseTemplate,
        targets: list[BlueprintChapter],
        research_map: dict,
        written: dict[str, tuple[int, str, str]],
        request: GenerateRequest,
    ) -> tuple[list[str], list[str]]:
        """Every chapter at once, bounded by the writer limiter."""
        limiter = get_limiter("writer", self.settings.concurrency_for("writer"))
        generated: list[str] = []
        failed: list[str] = []
        done = 0
        total = len(targets)

        async def worker(chapter: BlueprintChapter) -> None:
            nonlocal done
            async with limiter.slot():
                continuity = self._continuity_for(chapter, blueprint, written)
                try:
                    artifact = await self._generate_chapter(
                        record=record,
                        blueprint=blueprint,
                        chapter=chapter,
                        template=template,
                        research=research_map.get(chapter.id),
                        continuity=continuity,
                    )
                except Exception as exc:  # noqa: BLE001 - one chapter must not sink the run
                    log.exception("Chapter %s failed", chapter.id)
                    failed.append(chapter.id)
                    await self._mark_progress(record, chapter.id, error=str(exc)[:500])
                    return
                generated.append(chapter.id)
                written[chapter.id] = (chapter.order, chapter.title, artifact.summary)
                done += 1
                # Make the chapter readable in the editor immediately.
                if request.build_document:
                    await self._rebuild_document(record.course_id)
                await self._patch_run(
                    record.course_id,
                    chapters_done=done,
                    chapters_total=total,
                    eta_seconds=self._estimate_eta(done, total),
                )

        with metrics_phase("write+review"):
            await asyncio.gather(*(worker(chapter) for chapter in targets))

        order = {chapter.id: chapter.order for chapter in targets}
        generated.sort(key=lambda cid: order.get(cid, 0))
        failed.sort(key=lambda cid: order.get(cid, 0))
        return generated, failed

    async def _write_sequential(
        self,
        *,
        record: CourseRecord,
        blueprint: CourseBlueprint,
        template: CourseTemplate,
        targets: list[BlueprintChapter],
        research_map: dict,
        written: dict[str, tuple[int, str, str]],
        request: GenerateRequest,
    ) -> tuple[list[str], list[str]]:
        """Original behaviour: each chapter sees the real text of the previous ones."""
        generated: list[str] = []
        failed: list[str] = []
        total = len(targets)

        with metrics_phase("write+review"):
            for index, chapter in enumerate(targets, start=1):
                continuity = self._continuity_for(chapter, blueprint, written)
                try:
                    artifact = await self._generate_chapter(
                        record=record,
                        blueprint=blueprint,
                        chapter=chapter,
                        template=template,
                        research=research_map.get(chapter.id),
                        continuity=continuity,
                    )
                except Exception as exc:  # noqa: BLE001
                    log.exception("Chapter %s failed", chapter.id)
                    failed.append(chapter.id)
                    await self._mark_progress(record, chapter.id, error=str(exc)[:500])
                    continue
                generated.append(chapter.id)
                written[chapter.id] = (chapter.order, chapter.title, artifact.summary)
                if request.build_document:
                    await self._rebuild_document(record.course_id)
                await self._patch_run(
                    record.course_id,
                    chapters_done=index,
                    chapters_total=total,
                    eta_seconds=self._estimate_eta(index, total),
                )
        return generated, failed

    def _continuity_for(
        self,
        chapter: BlueprintChapter,
        blueprint: CourseBlueprint,
        written: dict[str, tuple[int, str, str]],
    ) -> ContinuityContext:
        """Neighbour summaries: the real one when it exists, the planned one otherwise."""
        previous: list[tuple[str, str]] = []
        upcoming: list[tuple[str, str]] = []
        used_planned = False

        for other in sorted(blueprint.chapters, key=lambda c: c.order):
            if other.id == chapter.id:
                continue
            actual = written.get(other.id)
            if actual is not None:
                summary = actual[2]
            else:
                summary = other.summary or other.objective
                used_planned = True
            if not summary:
                continue
            entry = (other.title, summary)
            if other.order < chapter.order:
                previous.append(entry)
            else:
                upcoming.append(entry)

        return ContinuityContext(previous=previous, upcoming=upcoming, planned=used_planned)

    def _progress_for(self, record: CourseRecord, chapter_id: str) -> ChapterProgress:
        for progress in record.chapters:
            if progress.chapter_id == chapter_id:
                return progress
        # Should not happen - `chapters` is seeded from the blueprint at plan
        # time - but a safe "nothing done yet" default is better than a crash.
        return ChapterProgress(chapter_id=chapter_id, title="")

    async def _generate_chapter(
        self,
        *,
        record: CourseRecord,
        blueprint: CourseBlueprint,
        chapter: BlueprintChapter,
        template: CourseTemplate,
        research,
        continuity: ContinuityContext,
    ) -> GeneratedChapter:
        """Write, then review, a chapter - as two independently-resumable
        stages rather than one atomic call. A crash (or cancellation)
        between them must not repay the write AI call on resume, and must
        never leave a `written`/`reviewed` flag persisted for content that
        was not *also* durably saved - every save below happens BEFORE the
        matching `_mark_progress` call, never after (a real, confirmed
        ordering bug in the previous version of this function: `written`
        used to be marked true before the chapter was ever written to
        disk, so a crash during review left the DB claiming work that
        didn't exist anywhere)."""
        hub = get_stream_hub()
        progress = self._progress_for(record, chapter.id)
        existing = (
            self.storage.load_chapter(record.course_id, chapter.id, chapter.order)
            if self.storage.has_chapter(record.course_id, chapter.id, chapter.order)
            else None
        )
        try:
            if progress.written and existing is not None:
                # Already written and durably saved in an earlier attempt -
                # resume straight into review, never repaying the write call.
                blocks = [Block.model_validate(b) for b in existing.blocks]
                summary = existing.summary
            else:
                blocks, summary = await self.writer.write_chapter(
                    blueprint=blueprint,
                    chapter=chapter,
                    template=template,
                    course_input=self._run_input(record),
                    research=research,
                    continuity=continuity,
                    on_delta=make_stream_sink(record.course_id, chapter.id, "writing"),
                )
                blocks = clean_chapter_prose(blocks)
                self.storage.save_chapter(
                    record.course_id,
                    to_generated_chapter(
                        chapter=chapter,
                        blocks=blocks,
                        summary=summary,
                        review=None,
                        revisions=0,
                        model="mock" if self.ai.is_mock else self.settings.writer_model,
                    ),
                )
                await self._mark_progress(
                    record, chapter.id, researched=research is not None, written=True
                )

            if progress.reviewed and existing is not None:
                # Review already ran and was persisted - never re-run it.
                return existing

            review: ChapterReview | None = None
            structural_findings: list[StructuralFinding] = []
            revisions = 0
            try:
                # ChapterReview is a critique object (scores/issues), not prose,
                # so there's nothing meaningful to stream token-by-token here -
                # just mark the phase so the UI can say "Reviewing" for real,
                # exactly when the reviewer call actually starts.
                hub.start(record.course_id, chapter.id, "reviewing")
                review, structural_findings = await self.reviewer.review_chapter(
                    blueprint=blueprint,
                    chapter=chapter,
                    template=template,
                    course_input=self._run_input(record),
                    blocks=blocks,
                    continuity=continuity,
                    research=research,
                )
                while review.needs_revision() and revisions < self.settings.max_review_revisions:
                    revisions += 1
                    log.info("Revising %s (pass %s)", chapter.id, revisions)
                    blocks, summary = await self.writer.revise_chapter(
                        blueprint=blueprint,
                        chapter=chapter,
                        template=template,
                        course_input=self._run_input(record),
                        research=research,
                        continuity=continuity,
                        review=review,
                        blocks=blocks,
                        summary=summary,
                        on_delta=make_stream_sink(record.course_id, chapter.id, "reviewing"),
                    )
                    hub.start(record.course_id, chapter.id, "reviewing")
                    review, structural_findings = await self.reviewer.review_chapter(
                        blueprint=blueprint,
                        chapter=chapter,
                        template=template,
                        course_input=self._run_input(record),
                        blocks=blocks,
                        continuity=continuity,
                        research=research,
                    )
            except Exception as exc:  # noqa: BLE001 - review is advisory, not fatal
                log.warning("Review failed for %s: %s", chapter.id, exc)

            artifact = to_generated_chapter(
                chapter=chapter,
                blocks=blocks,
                summary=summary,
                review=review,
                revisions=revisions,
                model="mock" if self.ai.is_mock else self.settings.writer_model,
                structural_findings=structural_findings,
            )
            self.storage.save_chapter(record.course_id, artifact)
            await self._mark_progress(
                record,
                chapter.id,
                reviewed=review is not None,
                review_score=review.scores.overall() if review else None,
            )
            return artifact
        finally:
            hub.finish(record.course_id, chapter.id)

    async def _continuity_warnings(
        self, course_id: str, blueprint: CourseBlueprint
    ) -> list[str]:
        chapters = self.storage.load_all_chapters(course_id)
        summaries = [
            (chapter.chapter_id, chapter.title, chapter.summary)
            for chapter in chapters
            if chapter.summary
        ]
        if len(summaries) < 2:
            return []
        try:
            with metrics_phase("continuity"):
                report = await self.reviewer.review_continuity(
                    blueprint=blueprint, summaries=summaries
                )
        except Exception as exc:  # noqa: BLE001 - advisory only
            log.warning("Continuity pass failed for %s: %s", course_id, exc)
            return []
        return report.warnings()

    # --- finalisation ------------------------------------------------------
    async def _finalise(
        self,
        *,
        record: CourseRecord,
        blueprint: CourseBlueprint,
        template: CourseTemplate,
        request: GenerateRequest,
        generated: list[str],
        failed: list[str],
        warnings: list[str],
        started: float,
        job_id: str,
        metrics_summary: dict | None = None,
        metrics_obj=None,
    ) -> GenerateResponse:
        pages = 0
        images = 0

        if request.build_document:
            record.status = "assembling"
            await self._save_course(record)
            document = await self._rebuild_document(record.course_id)
            if document is None:
                document = await self.build_course_document(record.course_id)

            generate_images = (
                self.settings.enable_image_generation
                if request.generate_images is None
                else request.generate_images
            )
            # MOM Phase 4 - Content Level 1 (text-only) structural backstop:
            # the writer is already prompted not to plan any image block (see
            # content_level_brief in app/agents/prompts.py), but this is a
            # second, independent guarantee that no visual generation runs at
            # all for a Level 1 course even if the model asks for one anyway
            # or the request explicitly passed generate_images=True. Always
            # wins over the request's own override - Content Level is the
            # user's explicit choice for THIS course, not a default to be
            # silently overridden per-call.
            if record.input.content_level == 1:
                generate_images = False
            if generate_images:
                # Course-level diagram-kind diversity: relabels a bounded
                # number of genuinely over-used diagram_kind blocks BEFORE
                # they're generated, so the corrected kind is what actually
                # renders - see app.services.diagram_diversity's own module
                # docstring for why this (not continuity_pass above, which
                # only warns about prose) is the real fix for "the
                # generator keeps producing the same flowchart/SmartArt
                # types". Never touches an already-generated block (resume-
                # safe by construction - see its own docstring); zero AI
                # calls when nothing is actually over-used.
                try:
                    warnings.extend(await balance_diagram_kinds(document, ai=self.ai, settings=self.settings))
                except Exception as exc:  # noqa: BLE001 - advisory only, never blocks generation
                    log.warning("Diagram diversity pass failed for %s: %s", record.course_id, exc)
                # Images run after the document is already readable, so they are
                # never what the user is waiting on to start editing.
                record.status = "illustrating"
                images_total = len(
                    self.images.missing_image_blocks(document, force=request.force)
                )
                record.run = record.run or RunInfo()
                record.run.images_total = images_total
                record.run.images_done = 0
                await self._save_course(record)

                images_done = 0
                save_lock = self._document_locks.setdefault(record.course_id, asyncio.Lock())

                async def _on_image_done(block, ok: bool) -> None:  # noqa: ANN001 - Block, local closure
                    nonlocal images_done
                    images_done += 1
                    # Each image's result is durably saved the moment it
                    # finishes, not batched - a crash partway through the
                    # batch no longer loses every image that already
                    # succeeded (see ImageService.generate_missing's own
                    # docstring on `on_progress`). Mutates the SAME `record`
                    # object the rest of `_finalise` goes on to use (not a
                    # separately-loaded copy via `_patch_run`) - otherwise
                    # the terminal RunInfo save at the end of this function
                    # would read back the stale pre-loop `images_done=0` and
                    # clobber every one of these updates. Serialised through
                    # the same lock that already guards concurrent document
                    # rebuilds for this course.
                    async with save_lock:
                        # Reflow BEFORE this intermediate save, not only once
                        # after the whole batch finishes below - a real,
                        # confirmed bug: a block's `layout.y`/`layout.height`
                        # is set from a pre-generation placeholder estimate
                        # (DEFAULT_IMAGE_ASPECT, a squat 16:9 guess - see
                        # app.course.document.layout.image_box_height), but
                        # the figure actually renders (both here and in any
                        # client that reads the document mid-batch, e.g. the
                        # editor/preview) from the block's REAL now-generated
                        # content.width/height - which can be far taller (a
                        # tall flow_chart diagram, easily 2-3x a 16:9 guess).
                        # Without reflowing first, this per-image save
                        # durably persists exactly that mismatch - the real
                        # image rendering tall while every block after it on
                        # the page still sits at its old, too-high position -
                        # so anyone who loads the document in that window
                        # sees the next block's text rendered on top of the
                        # image instead of below it. The old code only
                        # reflowed once after `generate_missing` fully
                        # returned (still done below, now a cheap no-op
                        # confirmation pass); every save in between is also a
                        # point the document can be read from (incremental
                        # persistence's whole purpose), so it needs the same
                        # guarantee of self-consistent layout.
                        reflow_document(document, template)
                        await self._save_document(document)
                        record.run.images_done = images_done
                        record.run.updated_at = utc_now_iso()
                        await self._save_course(record)

                # Sources-leaked-into-diagrams follow-up: the real cited
                # source titles/filenames this chapter actually drew on,
                # keyed by chapter_id - built from `sources_offered`, which
                # `_record_sources` already persists on this SAME `record`
                # for the progress screen (see that method's own docstring).
                # Reusing it here (rather than a new tracking mechanism)
                # threads a real, already-computed signal into diagram
                # content-QA so a node/edge label that's literally one of
                # these titles can be caught deterministically - see
                # `ImageService.generate_missing`'s own docstring on this
                # parameter.
                cited_source_titles_by_chapter = {
                    progress.chapter_id: [
                        use.filename for use in progress.sources_offered if use.filename
                    ]
                    for progress in record.chapters
                    if progress.sources_offered
                }
                with metrics_phase("images"):
                    images = await self.images.generate_missing(
                        document=document,
                        template=template,
                        force=request.force,
                        on_progress=_on_image_done,
                        job_id=job_id,
                        course_audience=record.input.target_audience,
                        cited_source_titles_by_chapter=cited_source_titles_by_chapter,
                    )

                # Withheld-diagram repair: every diagram/flow-chart/SmartArt
                # block normal generation withheld (a confirmed quality
                # rejection, never just "not generated yet") gets one bounded,
                # explicitly-informed second attempt here, rather than
                # shipping as a permanent blank gap - see
                # app.services.diagram_repair's own module docstring for why
                # this is a genuine correction, not a blind retry.
                try:
                    warnings.extend(
                        await repair_withheld_diagrams(
                            document, template, images=self.images, course_title=document.course_title,
                            cited_source_titles_by_chapter=cited_source_titles_by_chapter,
                        )
                    )
                except Exception as exc:  # noqa: BLE001 - advisory only, never blocks generation
                    log.warning("Diagram repair pass failed for %s: %s", record.course_id, exc)

                # A failed picture shrinks to a one-line strip, so the pages
                # need re-flowing then too, not only when something succeeded
                # - re-checked AFTER the repair pass above so a now-fixed
                # block's real (larger) size is what gets laid out, not its
                # old blank-strip placeholder.
                if images or any(image_generation_failed(block) for _, block in document.iter_blocks()):
                    reflow_document(document, template)

                # Multi-diagram splitting: a diagram DiagramService already
                # split (see app.services.diagram_service._linear_chain_
                # split) has its second half waiting as a transient payload
                # on the first half's own block - insert it as its own
                # sibling block now, before the repair/compaction passes
                # below see the document, so they account for the real,
                # final block count rather than a stale pre-split one.
                with metrics_phase("diagram_splitting"):
                    split_report = insert_split_diagrams(document, template, storage=self.storage)
                if split_report.inserted:
                    log.info(
                        "Diagram splitting for %s: %s diagram(s) split into a second linked block",
                        record.course_id, len(split_report.inserted),
                    )

                async def _on_repair_progress(done: int, total: int) -> None:
                    # Lightweight: only the progress counters, not a full
                    # document reflow+save - see this function's own
                    # docstring in visual_repair.py for why a partially-
                    # applied document mid-batch wouldn't be meaningful to
                    # persist anyway (insertions land after the WHOLE
                    # concurrent batch returns, not as each one finishes).
                    async with save_lock:
                        record.run.visual_repair_total = total
                        record.run.visual_repair_done = done
                        record.run.updated_at = utc_now_iso()
                        await self._save_course(record)

                # Post-pagination visual repair: only NOW, with every
                # originally-planned visual generated and the document
                # paginated with their real (not estimated) heights, can a
                # page's own page_visual_fraction be measured accurately -
                # audit every page and top up any still-deficient ones (see
                # app.course.document.visual_repair for why this can't
                # happen any earlier in the pipeline).
                repair = await audit_and_repair_visuals(
                    document, template, images=self.images, ai=self.ai,
                    job_id=job_id, on_progress=_on_repair_progress,
                )
                if repair.repaired:
                    log.info(
                        "Visual repair for %s: %s page(s) repaired, %s still deficient",
                        record.course_id, len(repair.repaired), len(repair.still_deficient),
                    )
                # One bounded extra attempt at every block that genuinely
                # FAILED to generate (shows the compact "Visual unavailable"
                # strip) - see app.course.document.visual_repair.
                # retry_failed_visuals's own module-level comment for the
                # real, confirmed client-facing bug this fixes (a transient
                # provider rate-limit that never got a second chance). Run
                # right here, after every originally-planned visual's first
                # attempt has already had time to either succeed or
                # permanently fail.
                with metrics_phase("visual_retry"):
                    retry = await retry_failed_visuals(
                        document, template, images=self.images, job_id=job_id,
                    )
                if retry.retried:
                    log.info(
                        "Visual retry for %s: %s block(s) recovered, %s still failed",
                        record.course_id, len(retry.retried), len(retry.still_failed),
                    )
                # Diagram compaction: a page can still be left with a large
                # trailing gap even after the above - a flow_chart diagram
                # only a little too tall for its slot forced the whole
                # group (it + its lead-in text) onto a fresh page, wasting
                # the original page's remainder (see
                # app.course.document.diagram_compaction's own docstring).
                # Re-renders the SAME already-stored spec more compactly
                # (tighter spacing only, never smaller text) - no new AI
                # call - and re-paginates.
                with metrics_phase("diagram_compaction"):
                    compaction = await compact_diagrams_for_spacing(document, template, storage=self.storage)
                if compaction.compacted:
                    log.info(
                        "Diagram compaction for %s: %s diagram(s) compacted to recover page space",
                        record.course_id, len(compaction.compacted),
                    )
                # Check every real picture and diagram against its text, and
                # regenerate only the ones that fail.
                if self.settings.enable_visual_review:
                    async def _on_review_progress(block, done: int, total: int) -> None:  # noqa: ANN001 - Block, local closure
                        async with save_lock:
                            record.run.visual_review_total = total
                            record.run.visual_review_done = done
                            record.run.updated_at = utc_now_iso()
                            await self._save_course(record)

                    try:
                        visual_report = await VisualReviewService(
                            ai=self.ai, settings=self.settings, storage=self.storage, images=self.images
                        ).review_document(
                            document, template, fix=True, job_id=job_id, on_progress=_on_review_progress,
                        )
                        if visual_report.counts()["regenerated"]:
                            reflow_document(document, template)
                        warnings.extend(visual_report.warnings())
                    except Exception as exc:  # noqa: BLE001 - a review problem never fails the course
                        log.warning("Visual review failed for %s: %s", record.course_id, exc)
                        warnings.append("The visual check could not be run.")
                with metrics_phase("finalization"):
                    await self._save_document(document)
                    # QA gate: now that every image is in and the document is
                    # reflowed with real (not estimated) heights, catch a page
                    # a large image's real size left mostly blank, or a fully
                    # blank page - see app.services.pdf_spacing_qa's own
                    # docstring for the regression this closes. Advisory only
                    # (reuses the existing warnings channel, same as the
                    # continuity/quality-gate checks below) - it never blocks
                    # or retries generation; the fix lives in the layout engine
                    # itself (app.course.document.layout) plus the diagram
                    # compaction pass just above, both applied to every course
                    # automatically, so there is nothing further to re-apply here.
                    spacing_report = check_pdf_spacing(document)
                    if not spacing_report.ok:
                        log.warning("PDF spacing QA for %s:\n%s", record.course_id, spacing_report.summary())
                        warnings.append(
                            f"PDF spacing check found {len(spacing_report.findings)} page(s) with excess "
                            f"blank space and {len(spacing_report.blank_pages)} fully blank page(s) - see logs."
                        )
            # Real TOC page numbers: only knowable now that every page
            # number in the document is truly final - unconditional
            # (unlike the image-only steps above), since even a text-only
            # (Content Level 1) course's chapters are already laid out onto
            # real pages at this point. See finalize_toc_page's own
            # docstring for why this must be the two-pass build's second
            # pass, and why it's safe to call exactly here.
            with metrics_phase("finalization"):
                finalize_toc_page(
                    document, self.storage.load_all_chapters(record.course_id), template, storage=self.storage
                )
                await self._save_document(document)
            # The finished course is checked against the creator's own
            # documents - or, with none uploaded, against its own research
            # notes instead (see AuditService.run/research_evidence_library):
            # either way, never skipped outright just because it was never
            # given a source document.
            if self.settings.enable_fact_check:
                with metrics_phase("fact_check"):
                    warnings.extend(await self._audit_after_generation(record, document))

            # Create Course screen's "Always on" card (Methodologies 3.3):
            # "Quality Matters-style review across 8 checks ... never shown as
            # final" - root-cause fix for a real, confirmed gap: this exact
            # checklist (app.course.compliance._qa_checks) previously only
            # ran on demand, when a person opened GET /documents/{id}/
            # compliance - never automatically, so a course nobody opened
            # that report for could ship with a genuine failing check (e.g.
            # no learning objectives, no assessment anywhere) and nothing
            # would ever surface it. No AI call (same pure, already-tested
            # function the on-demand report uses) - unconditional, same
            # advisory pattern as the PDF spacing QA gate above: logged and
            # surfaced as a warning, never blocking or retrying generation.
            with metrics_phase("compliance_qa"):
                try:
                    compliance_report = build_compliance_report(
                        document,
                        schema=(record.input.metadata.schema_preference if record.input.metadata else None)
                        or "lom",
                        language=record.input.language,
                        profile=record.input.learner_profile,
                        packaging=record.input.packaging,
                        accessibility=record.input.accessibility,
                        metadata_settings=record.input.metadata,
                    )
                    failing = [c for c in compliance_report.qa_checks if c.status == "fail"]
                    if failing:
                        log.warning(
                            "Compliance QA for %s: %s",
                            record.course_id,
                            "; ".join(f"{c.name} - {c.note}" for c in failing),
                        )
                        warnings.append(
                            f"Quality self-check found {len(failing)} failing item(s) "
                            f"({', '.join(c.name for c in failing)}) - see the compliance report for detail."
                        )
                except Exception as exc:  # noqa: BLE001 - advisory only, never fatal to generation
                    log.warning("Compliance QA failed for %s: %s", record.course_id, exc)

            pages = len(document.pages)
            record.has_document = True

            # MOM Phase 9 - final document completeness gate. Reuses the
            # EXISTING `warnings` channel (already shown to the user for
            # continuity/research issues above) rather than a new status or
            # a new field: `status` keeps meaning "the pipeline ran and a
            # document exists" (its established, already-tested meaning
            # across the rest of this service), while a quality-gate hard
            # failure is surfaced as a specific, visible warning so a course
            # with real, unresolved gaps is never indistinguishable from a
            # clean one just because it reached "ready". The full structured
            # findings remain available on demand via `get_quality_report`
            # (no AI calls, reads only already-persisted data) rather than
            # being snapshotted here, so they can never go stale relative to
            # a later hand-edit.
            quality_report: QualityReport | None = None
            with metrics_phase("quality_report"):
                try:
                    quality_chapters = self.storage.load_all_chapters(record.course_id)
                    # MOM quality-governance follow-up: this gate is advisory
                    # (never fatal to generation, exactly as before), so an
                    # incomplete inventory is surfaced as a visible, distinct
                    # warning here - never as a raised IncompleteChapterInventoryError,
                    # which is reserved for the hard submission/approval gates.
                    inventory_issues = await self._verify_inventory(record)
                    quality_report = build_course_quality_report(
                        course_id=record.course_id,
                        document_id=document.document_id,
                        chapters=quality_chapters,
                        document=document,
                        inventory_issues=inventory_issues,
                    )
                    gate_warning = quality_gate_warning(quality_report)
                    if gate_warning:
                        warnings.append(gate_warning)
                    inventory_warning = quality_gate_incomplete_inventory_warning(inventory_issues)
                    if inventory_warning:
                        warnings.append(inventory_warning)
                except Exception as exc:  # noqa: BLE001 - the gate is advisory, never fatal to generation
                    # An evaluation that could not run must never be silently
                    # indistinguishable from "evaluated and clean" - this used to
                    # only log server-side, so the course shipped with zero
                    # quality-related warnings on a genuine evaluation failure.
                    log.warning("Quality report failed for %s: %s", record.course_id, exc)
                    warnings.append(quality_gate_evaluation_failed_warning(exc))

            # TASK 2 (quality audit follow-up) - the audit trail snapshot:
            # standards version/status, when this was evaluated, and the
            # outcome, persisted alongside the course record (see
            # CourseRecord.quality_snapshot and COURSE_RECORD_COLUMN_FIELDS
            # in app/db/service.py - any new CourseRecord field not in that
            # frozenset flows into the existing `metadata_json` column
            # automatically, no migration needed). `None` when evaluation
            # itself failed - never fabricate an outcome that wasn't
            # actually produced.
            if quality_report is not None:
                record.quality_snapshot = quality_snapshot_from_report(quality_report)

        record.status = "failed" if failed and not generated else "ready"
        record.last_error = f"chapters failed: {', '.join(failed)}" if failed else None
        record.warnings = warnings
        # Content Studio Phase 3 - `development` only advances once the REAL
        # chapter inventory is complete, never just because this particular
        # generate() call reports "ready" - a targeted/partial run can set
        # that status without every blueprint-planned chapter existing (see
        # submit_for_review's own identical caution). Never regresses an
        # already-approved phase.
        if (
            record.phases is not None
            and record.status == "ready"
            and record.phases.development.status == "pending"
        ):
            inventory_issues = await self._verify_inventory(record)
            if not inventory_issues:
                record.phases.development.status = "in_review"
        if record.status == "ready":
            await self._tell_author(
                record, "generation_done", f"\u201c{record.input.course_title}\u201d is ready",
                f"{len(generated)} chapter(s) written." + (f" {warnings[-1]}" if warnings else ""),
            )

        summary = metrics_summary
        model_usage: list[dict[str, Any]] = []
        if metrics_obj is not None:
            if summary is None:
                summary = metrics_obj.summary()
                metrics_obj.log_waterfall(f"course {record.course_id}")
            # The full per-call list (see CallRecord) - `summary` above is
            # only ever a rolled-up aggregate (counts/totals/top-5-slowest),
            # not enough to answer "which model actually wrote chapter 3" -
            # see MOM Phase 2.2 (AI Model Transparency). Persisted as-is into
            # GenerationRun.payload_json below; never logged or exposed to a
            # non-admin caller (see the admin-gated model-usage endpoint).
            model_usage = [dataclasses.asdict(call) for call in metrics_obj.calls]

        record.run = RunInfo(
            job_id=job_id or (record.run.job_id if record.run else ""),
            state="failed" if record.status == "failed" else "done",
            mode=request.mode,
            started_at=record.run.started_at if record.run else utc_now_iso(),
            updated_at=utc_now_iso(),
            finished_at=utc_now_iso(),
            chapters_total=len(generated) + len(failed),
            chapters_done=len(generated),
            # Carried over, not reset - set earlier in THIS SAME call once
            # the image batch's size was known (see images_total/images_done
            # above) and across resumed runs (crash-recovery's retry_count).
            images_total=record.run.images_total if record.run else 0,
            images_done=record.run.images_done if record.run else 0,
            writing_mode=self.settings.writing_mode,
            eta_seconds=0.0,
            error=record.last_error,
            timings=summary or {},
            retry_count=record.run.retry_count if record.run else 0,
        )
        await self._save_course(record)
        await self._record_generation_run(
            record.course_id,
            job_id or record.run.job_id,
            record.run.state,
            generated=generated,
            failed=failed,
            warnings=warnings,
            error=record.last_error,
            model_usage=model_usage,
        )

        return GenerateResponse(
            course_id=record.course_id,
            document_id=record.document_id,
            status=record.status,
            quality_outcome=record.quality_snapshot.outcome if record.quality_snapshot else None,
            chapters_generated=generated,
            chapters_failed=failed,
            images_generated=images,
            pages=pages,
            warnings=warnings,
            duration_seconds=round(time.perf_counter() - started, 2),
            mode=request.mode,
            job_id=job_id,
            accepted=False,
            timings=summary or {},
        )

    async def _record_generation_run(
        self,
        course_id: str,
        job_id: str,
        state: str,
        *,
        generated: list[str] | None = None,
        failed: list[str] | None = None,
        warnings: list[str] | None = None,
        error: str | None = None,
        model_usage: list[dict[str, Any]] | None = None,
    ) -> None:
        """One row per generation attempt (see GenerationRun/generation_runs) -
        best-effort and never allowed to affect the run it's recording.

        `model_usage` (see CallRecord/MOM Phase 2.2) is the full per-call AI
        model usage list for this run - admin-only; see
        app.api.admin's model-usage endpoint, which is the only reader of
        this field. Never surfaced to a non-admin caller or logged here."""
        if not self.use_db or not job_id:
            return
        try:
            async with get_database_service() as db:
                result = await db.record_generation_run(
                    course_id,
                    job_id=job_id,
                    state=state,
                    payload={
                        "chapters_generated": generated or [],
                        "chapters_failed": failed or [],
                        "warnings": warnings or [],
                        "model_usage": model_usage or [],
                    },
                    error=error,
                )
        except Exception as exc:  # noqa: BLE001 - history must never break generation
            log.warning("Could not record generation run history for %s: %s", course_id, exc)
            return
        if result is not None:
            run, course_title = result
            # Only a compact, bounded representation is embedded - never the
            # raw payload_json, which can list every chapter in the course.
            await sync_embedding("generation_run", run.id, generation_run_text(course_title, run))

    # --- document ---------------------------------------------------------
    def _document_lock(self, course_id: str) -> asyncio.Lock:
        lock = self._document_locks.get(course_id)
        if lock is None:
            lock = asyncio.Lock()
            self._document_locks[course_id] = lock
        return lock

    async def _rebuild_document(self, course_id: str) -> CourseDocument | None:
        """Rebuild and save the document from whatever chapters exist so far.

        Called after every chapter so the editor has something to open early.
        Failures are logged, never fatal - the final assembly will try again.
        """
        async with self._document_lock(course_id):
            try:
                return await self.build_course_document(course_id)
            except NotFoundError:
                return None
            except Exception as exc:  # noqa: BLE001
                log.warning("Incremental document rebuild failed for %s: %s", course_id, exc)
                return None

    async def build_course_document(self, course_id: str) -> CourseDocument:
        blueprint = await self._load_blueprint(course_id)
        await ensure_template_loaded(blueprint.template_id)
        template = load_template(blueprint.template_id)
        chapters = self.storage.load_all_chapters(course_id)
        if not chapters:
            raise NotFoundError(
                f"Course '{course_id}' has no generated chapters yet - run generation first"
            )
        # Root-cause fix for a real, confirmed bug ("edit the TOC, click
        # Generate, the chapter is numbered 3 instead of 1"): each
        # GeneratedChapter's own `chapter_number` is set ONCE, at the
        # moment it was written, from the blueprint's `order` AT THAT TIME
        # (see writer.py) - persisted to that chapter's own JSON file and
        # never touched again. `load_all_chapters` (storage_service.py)
        # then sorts by that same, potentially stale field. If the TOC is
        # edited afterwards (reordering/removing chapters), the blueprint's
        # own `order` for each surviving chapter_id changes, but an
        # already-written chapter's persisted number does not - so the
        # document kept showing the OLD number from before the edit. The
        # blueprint just loaded above is the authoritative, CURRENT source
        # of truth for chapter order (editing the TOC updates it, not the
        # individual chapter files) - re-deriving each chapter's number
        # from it here, every time the document is built, is what makes a
        # TOC edit actually take effect without needing to rewrite every
        # chapter's own file.
        current_order_by_chapter_id = {chapter.id: chapter.order for chapter in blueprint.chapters}
        for chapter in chapters:
            current_order = current_order_by_chapter_id.get(chapter.chapter_id)
            if current_order is not None:
                chapter.chapter_number = current_order
        chapters.sort(key=lambda c: c.chapter_number)
        existing = (
            await self._load_document(course_id) if await self._has_document(course_id) else None
        )
        document = build_document(
            course_id=course_id,
            blueprint=blueprint,
            template=template,
            chapters=chapters,
            existing=existing,
            storage=self.storage,
        )
        # Carry generated image paths across rebuilds so we don't pay twice.
        if existing is not None:
            self._carry_over_assets(existing, document)
        await self._save_document(document)
        return document

    @staticmethod
    def _carry_over_assets(old: CourseDocument, new: CourseDocument) -> None:
        from app.schemas.blocks import BlockType, merge_content

        by_prompt = {}
        for _, block in old.iter_blocks():
            if block.type is BlockType.IMAGE and block.content.get("path"):
                key = (block.content.get("purpose", ""), block.content.get("caption", ""))
                by_prompt[key] = block.content
        for _, block in new.iter_blocks():
            if block.type is not BlockType.IMAGE or block.content.get("path"):
                continue
            key = (block.content.get("purpose", ""), block.content.get("caption", ""))
            previous = by_prompt.get(key)
            if previous:
                block.content = merge_content(
                    block.type,
                    block.content,
                    {
                        "path": previous.get("path"),
                        "asset_id": previous.get("asset_id"),
                        "generated": True,
                        "width": previous.get("width"),
                        "height": previous.get("height"),
                    },
                )

    # --- helpers ----------------------------------------------------------
    async def _tell_author(
        self, record: CourseRecord, kind: str, title: str, message: str
    ) -> None:
        """Tell the course's author something happened to it. Best-effort."""
        try:
            notifier = get_notification_service()
            person = await notifier.recipient(record.owner_id)
            if person is not None:
                await notifier.notify(
                    [person], kind, title, message,  # type: ignore[arg-type]
                    course_id=record.course_id,
                    link=f"/editor/{record.document_id}",
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not notify the author of %s: %s", record.course_id, exc)

    async def _audit_after_generation(self, record: CourseRecord, document) -> list[str]:
        """Fact-check the finished course; never let it fail the generation."""
        try:
            report = await get_audit_service().run(
                document=document,
                owner_key=owner_key_for(record.owner_id),
                source_ids=record.input.source_ids,
            )
        except Exception as exc:  # noqa: BLE001 - an audit problem is a warning, not a failed course
            log.warning("Fact check failed for %s: %s", record.course_id, exc)
            return ["The fact check could not be run."]
        counts = report.summary()["by_severity"]
        serious = counts["high"] + counts["medium"]  # type: ignore[index]
        if serious:
            return [f"Fact check: {serious} statement(s) need review against the source documents."]
        return []

    async def _attach_source_excerpts(
        self,
        record: CourseRecord,
        targets: list[BlueprintChapter],
        research_map: dict,
    ) -> tuple[dict, list[str]]:
        """Give each chapter the best passages of what it may draw on besides the
        web: the course's own uploaded sources, and the global knowledge library.

        Attached for this run only (never stored with the cached research), so a
        changed document is picked up next time. The library is searched for
        every course; for most chapters nothing in it is relevant enough, and
        then nothing is added.
        """
        has_course_sources = bool(record.input.source_ids)
        library = get_knowledge_service()
        reuse = get_artifact_reuse()
        reusable = await reuse.available()
        if not has_course_sources and not await library.ahas_documents() and not reusable:
            for chapter in targets:
                self._record_sources(record, chapter.id, [], [])
            return research_map, []
        owner = owner_key_for(record.owner_id)
        sources = get_source_service()
        result = dict(research_map)
        warnings: list[str] = []
        for chapter in targets:
            query = " ".join(
                [chapter.title, chapter.objective, *chapter.key_concepts, *(s.title for s in chapter.sections)]
            )
            excerpts = []
            if has_course_sources:
                try:
                    excerpts = await sources.excerpts_for(owner, record.input.source_ids, query)
                    if not excerpts:
                        warnings.append(f"{chapter.id}: no passage of the uploaded sources matched this chapter")
                except Exception as exc:  # noqa: BLE001 - sources must never fail generation
                    log.warning("Source retrieval failed for %s/%s: %s", record.course_id, chapter.id, exc)
                    warnings.append(f"{chapter.id}: uploaded sources could not be searched")
            knowledge = []
            try:
                knowledge = await library.asearch(query, trace=(record.course_id, chapter.id))
            except Exception as exc:  # noqa: BLE001 - the library must never fail generation
                log.warning("Knowledge search failed for %s/%s: %s", record.course_id, chapter.id, exc)
            artifacts = []
            if reusable:
                artifacts, knowledge = await self._reusable_artifacts(record, chapter, query, library, knowledge)
            self._record_sources(record, chapter.id, excerpts, knowledge, artifacts)
            if not excerpts and not knowledge and not artifacts:
                continue
            research = result.get(chapter.id)
            research = (
                research.model_copy()
                if research is not None
                else ChapterResearch(chapter_id=chapter.id, chapter_title=chapter.title, mode="sources")
            )
            research.source_excerpts = excerpts
            research.knowledge_excerpts = knowledge
            research.artifact_excerpts = artifacts
            result[chapter.id] = research
        return result, warnings

    @staticmethod
    def _run_input(record: CourseRecord) -> CourseInput:
        """The course input the writers see: the stored one, plus - for a SAM
        iteration - the reviewer's feedback on the previous iteration, stated
        as something the writer must apply. The stored input is never changed."""
        feedback = str(getattr(record, "sam_feedback", "") or "").strip()
        if not feedback:
            return record.input
        return record.input.model_copy(
            update={"dos": [*record.input.dos, f"Apply this reviewer feedback from the previous iteration: {feedback}"]}
        )

    def _sam_iteration_targets(
        self,
        course_id: str,
        record: CourseRecord,
        blueprint: CourseBlueprint,
        request: GenerateRequest,
        targets: list[BlueprintChapter],
    ) -> list[BlueprintChapter]:
        """SAM never delivers the whole course in one pass: a run builds one
        module, and the next waits for the reviewer's feedback on it."""
        design = record.input.design_models
        if design is None or not design.has("sam") or request.chapter_ids or request.resume:
            return targets
        pending = [
            chapter
            for chapter in targets
            if not self.storage.has_chapter(course_id, chapter.id, chapter.order)
        ]
        if not pending:
            return targets  # everything is built; a full regeneration is the user's call
        already_built = len(blueprint.chapters) - len(pending)
        if already_built > 0 and not request.sam_feedback.strip():
            raise ConflictError(
                "SAM builds one module per iteration. Provide the reviewer's feedback on the "
                "previous iteration (sam_feedback) before generating the next one."
            )
        return [pending[0]]

    @staticmethod
    def _select_chapters(
        blueprint: CourseBlueprint, request: GenerateRequest
    ) -> list[BlueprintChapter]:
        if not request.chapter_ids:
            return list(blueprint.chapters)
        wanted = set(request.chapter_ids)
        unknown = wanted - set(blueprint.chapter_ids())
        if unknown:
            raise ValidationFailedError(
                f"Unknown chapter ids: {', '.join(sorted(unknown))}",
                details={"available": blueprint.chapter_ids()},
            )
        return [chapter for chapter in blueprint.chapters if chapter.id in wanted]

    def _existing_summaries(
        self, course_id: str, targets: list[BlueprintChapter]
    ) -> dict[str, tuple[int, str, str]]:
        """Summaries of chapters already on disk, for continuity context."""
        target_ids = {chapter.id for chapter in targets}
        summaries: dict[str, tuple[int, str, str]] = {}
        for chapter in self.storage.load_all_chapters(course_id):
            if chapter.chapter_id in target_ids:
                continue  # about to be regenerated
            summaries[chapter.chapter_id] = (
                chapter.chapter_number,
                chapter.title,
                chapter.summary,
            )
        return summaries

    def _estimate_eta(self, done: int, total: int) -> float | None:
        """Remaining seconds, from this run's own measured pace."""
        metrics = current_metrics()
        if metrics is None or done <= 0 or done >= total:
            return 0.0 if done >= total else None
        elapsed_per_chapter = metrics.elapsed / done
        remaining = total - done
        if self.settings.writing_mode == "parallel":
            # Chapters finish in waves, so the remaining time scales with the
            # number of waves left rather than the number of chapters left.
            concurrency = max(1, self.settings.concurrency_for("writer"))
            waves_left = -(-remaining // concurrency)
            return round(elapsed_per_chapter * waves_left, 1)
        return round(elapsed_per_chapter * remaining, 1)

    async def _reusable_artifacts(self, record: CourseRecord, chapter, query: str, library, knowledge: list) -> tuple[list, list]:
        """SME-approved artifacts of other courses for this chapter, plus the knowledge they were written
        from if it is still published - within the knowledge budget, so reuse never inflates the prompt."""
        try:
            offer = await get_artifact_reuse().offer(
                query, course_id=record.course_id, chapter_id=chapter.id, knowledge=library, already_offered={e.ref for e in knowledge}
            )
        except Exception as exc:  # noqa: BLE001 - reuse must never fail generation
            log.warning("Artifact reuse failed for %s/%s: %s", record.course_id, chapter.id, exc)
            return [], knowledge
        room = self.settings.knowledge_excerpt_chars - sum(len(e.text) for e in knowledge)
        extra = []
        for passage in offer.linked_knowledge:
            if len(passage.text) <= room:
                extra.append(passage)
                room -= len(passage.text)
        return offer.artifacts, [*knowledge, *extra]

    @staticmethod
    def _record_sources(record: CourseRecord, chapter_id: str, uploads: list, knowledge: list, artifacts: list = ()) -> None:
        """Note on the chapter's progress which documents it was given passages
        from, so the progress screen can say where its content comes from."""
        used: dict[tuple[str, str], SourceUse] = {}
        for origin, excerpts in (("upload", uploads), ("knowledge", knowledge)):
            for excerpt in excerpts:
                entry = used.setdefault(
                    (origin, excerpt.source_id),
                    SourceUse(origin=origin, source_id=excerpt.source_id, filename=excerpt.filename),
                )
                entry.passages += 1
                entry.refs.append(excerpt.ref)
        for artifact in artifacts:
            entry = used.setdefault(("artifact", artifact.artifact_id), SourceUse(origin="artifact", source_id=artifact.artifact_id, filename=artifact.title))
            entry.passages += 1
            entry.refs.append(artifact.ref)
        for progress in record.chapters:
            if progress.chapter_id == chapter_id:
                progress.sources_checked = True
                progress.sources_offered = list(used.values())
                break

    async def _mark_progress(self, record: CourseRecord, chapter_id: str, **fields) -> None:
        for progress in record.chapters:
            if progress.chapter_id == chapter_id:
                for key, value in fields.items():
                    if value is not None:
                        setattr(progress, key, value)
                break
        await self._save_course(record)

    async def _patch_run(self, course_id: str, **fields) -> None:
        """Update the persisted run record without clobbering concurrent writes."""
        try:
            record = await self._load_course(course_id)
        except NotFoundError:  # pragma: no cover
            return
        run = record.run or RunInfo()
        for key, value in fields.items():
            setattr(run, key, value)
        run.updated_at = utc_now_iso()
        record.run = run
        await self._save_course(record)


_service: CourseService | None = None


def get_course_service() -> CourseService:
    global _service
    if _service is None:
        _service = CourseService()
    return _service


def reset_course_service() -> None:
    global _service
    _service = None
