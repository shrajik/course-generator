"""One common Reviewer for both templates.

Deterministic template checks run locally (cheap, reliable); judgement calls -
accuracy, clarity, tone, repetition - go to the model. Both results are merged
into a single ChapterReview.

Two performance decisions live here:
* the model receives a text-only projection of the chapter rather than the full
  block JSON, because input size is latency;
* after a parallel run, one extra call checks the whole course for the failure
  mode parallel writing can introduce (repetition and broken transitions).
"""

from __future__ import annotations

import ast
import re

from app.agents import prompts
from app.agents.prompts import ContinuityContext
from app.core.concurrency import get_limiter
from app.core.config import Settings, get_settings
from app.core.errors import CodeExecutionUnavailableError, ValidationFailedError
from app.core.ids import utc_now_iso
from app.core.logging import get_logger
from app.course.design_models import design_issues
from app.course.pedagogy import BANNED_OBJECTIVE_VERBS, BLOOM_VERBS
from app.course.style_guide import style_issues
from app.course.templates.blueprint.checks import blueprint_review
from app.schemas.blocks import TEXTUAL_BLOCK_TYPES, VISUAL_BLOCK_TYPES, BlockType
from app.schemas.blueprint import BlueprintChapter, ChapterSection, CourseBlueprint
from app.schemas.course import CourseInput
from app.schemas.design import DesignModels
from app.schemas.document import Block
from app.schemas.draft import StructuralFinding
from app.schemas.learner import LearnerProfile
from app.schemas.research import ChapterResearch
from app.schemas.review import ChapterReview, ContinuityReport, ReviewIssue, SectionCheck
from app.schemas.style import StyleGuide
from app.schemas.template import CourseTemplate
from app.services import plagiarism_qa
from app.services.code_execution import CodeExecutionService, get_code_execution_service
from app.services.memory_service import MemoryService, get_memory_service
from app.services.openai_service import AIClient, get_ai_client

log = get_logger(__name__)

# VISUAL_BLOCK_TYPES (app.schemas.blocks): a diagram/illustration/concept
# visual, a table, or a code sample (always paired with its own explanation,
# per WRITER_SYSTEM) - deliberately not every non-text type: a heading,
# callout, quiz or divider adds structure but not something a learner
# actually *looks at*, so none of them reset the "wall of text" run below -
# only these do.
# Roughly one rendered page's worth of running paragraph text (see
# app.course.document.layout's own page-content-height accounting) - a
# stretch of text-only blocks longer than this with no visual between them
# reads as a page the learner just scrolls through, which is exactly the
# "wall of text" the 60/40 text-to-visual balance requirement exists to
# prevent (see the approved content-density requirement).
_MAX_TEXT_ONLY_RUN_WORDS = 500
# A chapter's overall visual density floor: roughly one visual per this many
# words of running text, averaged across the whole chapter - deliberately
# stricter than _MAX_TEXT_ONLY_RUN_WORDS above, so the two checks catch
# genuinely different failure modes rather than one subsuming the other: a
# chapter whose every individual gap is "fine" (under the wall-of-text
# limit) can still be consistently thinner than this average, e.g. several
# ~480-word gaps in a row - never one egregious run, but still not enough
# visuals overall for how much text there is.
_WORDS_PER_EXPECTED_VISUAL = 400


class ReviewerAgent:
    def __init__(
        self,
        ai: AIClient | None = None,
        settings: Settings | None = None,
        memory: MemoryService | None = None,
        code_execution: CodeExecutionService | None = None,
    ) -> None:
        self.ai = ai or get_ai_client()
        self.settings = settings or get_settings()
        self.memory = memory or get_memory_service()
        # Injectable so tests exercise the sandboxed-execution check with an
        # httpx.MockTransport-backed CodeExecutionService instead of a live
        # executor container - same pattern already used by test_code_cells.py.
        self.code_execution = code_execution or get_code_execution_service()

    async def review_chapter(
        self,
        *,
        blueprint: CourseBlueprint,
        chapter: BlueprintChapter,
        template: CourseTemplate,
        course_input: CourseInput,
        blocks: list[Block],
        continuity: ContinuityContext,
        research: ChapterResearch | None = None,
    ) -> tuple[ChapterReview, list[StructuralFinding]]:
        log.info(
            "TEMPLATE_SENT_TO_REVIEWER template_id=%s chapter=%s required_sections=%s",
            template.template_id,
            chapter.id,
            len(template.required_sections()),
        )
        payload = [block.model_dump(mode="json") for block in blocks]
        reviewer_call_failed: StructuralFinding | None = None
        try:
            memory = await self.memory.build_context(
                stage="reviewer",
                course_title=blueprint.course_title,
                chapter_title=chapter.title,
                template=template,
            )
            # Root-cause fix (see `reviewer_concurrency`'s own docstring in
            # app.core.config): a real adaptive limiter now backs `phase=
            # "reviewer"`, so a 429 here genuinely reduces how many chapters'
            # reviews run at once, the same real throttling `writer`/
            # `research`/`plagiarism_web_check` already get.
            limiter = get_limiter("reviewer", self.settings.concurrency_for("reviewer"))
            async with limiter.slot():
                review = await self.ai.structured(
                    schema=ChapterReview,
                    system=prompts.REVIEWER_SYSTEM,
                    user=prompts.reviewer_user(
                        blueprint,
                        chapter,
                        template,
                        payload,
                        course_input=course_input,
                        continuity=continuity,
                        limit=self.settings.reviewer_context_chars,
                        memory=memory.render(),
                        research=research,
                    ),
                    model=self.settings.reviewer_model,
                    purpose=f"reviewer:{chapter.id}",
                    phase="reviewer",
                )
            review.reviewed_at = utc_now_iso()
        except Exception as exc:  # noqa: BLE001 - the reviewer call itself (memory
            # context, the model call, or a malformed structured response) must
            # never be mistaken for "reviewed and found clean" - the OLD bug this
            # fixes: the caller's own advisory except-block (CourseService.
            # _generate_chapter) left `review=None`, silently skipping BOTH this
            # LLM judgement AND every deterministic check below for the whole
            # chapter, with only a server log line - never visible on the course,
            # never blocking anything. A blank `ChapterReview()` here lets every
            # check below still run against the REAL blocks, and this finding
            # (fail-closed, exactly like `_verification_failed_finding` below)
            # ensures the failure survives into the quality report and blocks
            # approval until a fresh review succeeds or an admin override is used.
            log.warning("Reviewer call failed for %s: %s", chapter.id, exc)
            review = ChapterReview(reviewed_at=utc_now_iso())
            reviewer_call_failed = StructuralFinding(
                check="reviewer_call_failed",
                description=(
                    f"The reviewer could not evaluate this chapter: {str(exc)[:_DIAGNOSTIC_CHARS]} "
                    "- this chapter's content has NOT been reviewed; treat it as unverified, "
                    "never as confirmed clean."
                ),
                dimension="accuracy",
                severity="blocker",
                reason="reviewer_call_failed",
                verification_status="verification_failed",
                verifier="reviewer_call",
                verification_error=str(exc)[:_DIAGNOSTIC_CHARS],
            )
        if reviewer_call_failed is None:
            # The teacher's per-section verdicts become issues on exact blocks, and a floor under the
            # model's own repetition check: a block that repeats an earlier one almost word for word.
            apply_section_checks(review, blocks)
            review.issues.extend(_duplicate_text_issues(blocks))
        structural_findings = self._apply_structural_checks(
            review, template, blocks, course_input.learner_profile, course_input, chapter
        )
        # Sandboxed code-cell execution (separate from _apply_structural_checks,
        # which must stay synchronous/backward-compatible - see its own
        # docstring): runs on every review pass, including each revision, so
        # a rewritten cell is always re-executed rather than trusting a
        # verdict about the code that used to be there. Runs regardless of
        # whether the reviewer call above succeeded - it depends only on
        # `blocks`/`settings`, never on `review`.
        code_cell_findings = await _verify_code_cells(
            blocks, code_execution=self.code_execution, settings=self.settings
        )
        structural_findings = structural_findings + code_cell_findings
        # Plagiarism / copyright QA (app.services.plagiarism_qa - FRD
        # FR-QA-01/FR-QA-02/FR-QA-03). Layer 1 (deterministic source-overlap)
        # runs unconditionally, like code-cell execution above: it depends
        # only on `blocks`/`research`, never on `review`. Layer 2 (the AI
        # web-search judgment) is gated behind a successful reviewer call,
        # same as every other AI-judgment issue added to `review.issues`
        # elsewhere in this method, and never re-checks a block layer 1
        # already confirmed bad - see plagiarism_qa's own docstring.
        plagiarism_flagged, plagiarism_findings = plagiarism_qa.check_source_overlap(blocks, research)
        structural_findings = structural_findings + plagiarism_findings
        if reviewer_call_failed is None:
            review.issues.extend(
                await plagiarism_qa.check_web_overlap(
                    blocks, ai=self.ai, settings=self.settings, already_flagged=plagiarism_flagged
                )
            )
        if reviewer_call_failed is not None:
            structural_findings.append(reviewer_call_failed)
        for finding in code_cell_findings:
            # Only an ACTUAL content defect (the cell itself doesn't run) is
            # revision-worthy - an infrastructure failure or a budget-capped
            # skip is not something rewriting the chapter can fix, so those
            # must never force the full-chapter-rewrite retry loop.
            if finding.check in _CODE_CELL_REVISION_TRIGGERING_CHECKS:
                if finding.description not in review.missing_required_blocks:
                    review.missing_required_blocks.append(finding.description)
        # Keep the reviewer honest: structural gaps always block approval.
        if review.missing_required_blocks:
            review.approved = False
        log.info(
            "Reviewed %s: approved=%s score=%.1f issues=%s",
            chapter.id,
            review.approved,
            review.scores.overall(),
            len(review.issues),
        )
        return review, structural_findings

    async def review_continuity(
        self,
        *,
        blueprint: CourseBlueprint,
        summaries: list[tuple[str, str, str]],
    ) -> ContinuityReport:
        """One call over the whole course after the chapters are written."""
        limiter = get_limiter("reviewer", self.settings.concurrency_for("reviewer"))
        async with limiter.slot():
            report = await self.ai.structured(
                schema=ContinuityReport,
                system=prompts.CONTINUITY_SYSTEM,
                user=prompts.continuity_user(blueprint, summaries),
                model=self.settings.reviewer_model,
                purpose="continuity",
                phase="reviewer",
            )
        report.reviewed_at = utc_now_iso()
        log.info(
            "Continuity pass: approved=%s issues=%s", report.approved, len(report.issues)
        )
        return report

    @staticmethod
    def _apply_structural_checks(
        review: ChapterReview,
        template: CourseTemplate,
        blocks: list[Block],
        profile: LearnerProfile | None = None,
        course_input: CourseInput | None = None,
        chapter: BlueprintChapter | None = None,
    ) -> list[StructuralFinding]:
        """Mutates `review` exactly as before (unchanged contract: every
        deterministic gap still lands in `review.missing_required_blocks`,
        which is what drives the existing retry/auto-revision loop in
        CourseService._generate_chapter - untouched by this change) and
        additionally RETURNS the subset of those gaps that came from a real
        deterministic check here, as typed `StructuralFinding`s, so a
        caller can persist them separately (see GeneratedChapter.
        structural_findings) without having to guess which of
        `missing_required_blocks`' plain strings were deterministic versus
        the reviewer MODEL's own self-reported text (also merged into that
        same list, exactly as before) - that distinction can't be
        recovered from the flat list alone once merged.

        `design`/`style` (merge of origin/visual-and-flowchart) are
        deliberately NOT separate parameters here - `course_input` already
        carries `design_models`/`style_guide`, so every caller only ever
        needs to pass ONE course-shaped argument, never three overlapping
        ones. Derived internally, just below, from `course_input` alone."""
        present_types = {block.type for block in blocks}
        present_sections = {block.meta.section_key for block in blocks if block.meta.section_key}

        deterministic: list[StructuralFinding] = []
        missing: list[str] = list(review.missing_required_blocks)

        for block_type in template.required_block_types:
            if block_type not in present_types:
                text = f"block type '{block_type.value}'"
                missing.append(text)
                deterministic.append(
                    StructuralFinding(check="missing_block_type", description=text, dimension="completeness")
                )
        for section in template.required_sections():
            allowed = set(section.block_types) or set(BlockType)
            if section.key not in present_sections and not (allowed & present_types):
                text = f"section '{section.key}'"
                missing.append(text)
                deterministic.append(
                    StructuralFinding(check="missing_section", description=text, dimension="completeness")
                )
        for text in _visual_balance_issues(blocks):
            missing.append(text)
            deterministic.append(
                StructuralFinding(check="visual_balance", description=text, dimension="visual")
            )
        # Template blueprint rules: required visuals, their placement and captions, copied example
        # wording, unresolved placeholders. A no-op for templates without a blueprint.
        blueprint_missing, blueprint_issues = blueprint_review(blocks, template)
        for text in blueprint_missing:
            missing.append(text)
            deterministic.append(
                StructuralFinding(check="template_blueprint", description=text, dimension="completeness")
            )
        review.issues.extend(blueprint_issues)
        content_level = course_input.content_level if course_input is not None else 2
        for text in _content_level_3_issues(blocks, content_level):
            missing.append(text)
            deterministic.append(
                StructuralFinding(check="content_level_3", description=text, dimension="pedagogy")
            )
        learning_approaches = course_input.learning_approaches if course_input is not None else []
        for text in _hands_on_issues(blocks, learning_approaches):
            missing.append(text)
            deterministic.append(
                StructuralFinding(check="learning_approach_hands_on", description=text, dimension="pedagogy")
            )
        for text in _scenario_approach_issues(blocks, learning_approaches):
            missing.append(text)
            deterministic.append(
                StructuralFinding(check="learning_approach_scenario", description=text, dimension="pedagogy")
            )
        for text in _example_driven_issues(blocks, learning_approaches, template.kind):
            missing.append(text)
            deterministic.append(
                StructuralFinding(check="learning_approach_example_driven", description=text, dimension="pedagogy")
            )
        for text in _section_completeness_issues(blocks):
            missing.append(text)
            deterministic.append(
                StructuralFinding(check="section_completeness", description=text, dimension="completeness")
            )
        for text in _objective_traceability_issues(blocks):
            missing.append(text)
            deterministic.append(
                StructuralFinding(
                    check="objective_traceability",
                    description=text,
                    dimension="assessment",
                    # Keyword-overlap is a heuristic, not an exact match (see
                    # the check's own docstring) - it still drives the normal
                    # full-chapter-rewrite retry loop via
                    # `missing_required_blocks` above, but explicitly never
                    # escalates to the hard "blocker" severity that would
                    # permanently block human approval on a heuristic's
                    # possible false positive; every other pre-existing
                    # structural check leaves `severity` unset precisely
                    # because THEY are exact, not approximate.
                    severity="major",
                )
            )
        for finding in _nested_heading_structure_findings(blocks, chapter):
            missing.append(finding.description)
            deterministic.append(finding)
        # Deduplicate while preserving order.
        review.missing_required_blocks = list(dict.fromkeys(missing))

        # Pedagogy/style violations carry a block_index, so they route to the
        # surgical revision path (writer.revise_chapter) rather than forcing a
        # whole-chapter rewrite the way `missing_required_blocks` does.
        effective_profile = profile if profile is not None else (
            course_input.learner_profile if course_input is not None else None
        )
        # Derived from `course_input` alone (see this function's own
        # docstring) rather than taken as separate parameters - the merge
        # of origin/visual-and-flowchart's four new issue-producing calls.
        design = course_input.design_models if course_input is not None else None
        style = course_input.style_guide if course_input is not None else None
        review.issues.extend(_pedagogy_issues(blocks, effective_profile, style))
        review.issues.extend(style_issues(blocks, style))
        review.issues.extend(design_issues(blocks, design))
        review.issues.extend(_standards_issues(blocks, effective_profile, design))
        review.issues.extend(_diagram_context_issues(blocks))
        review.issues.extend(_bullet_infographic_issues(blocks))

        return deterministic


# Code-execution verification follow-up (quality governance). Deliberately a
# separate, standalone async function - never folded into
# `_apply_structural_checks`, which several tests call synchronously today
# and whose own contract explicitly stays unchanged by this feature. Only
# these three checks represent an actual CONTENT defect the writer could fix
# by rewriting the chapter; the executor being unavailable or a cell being
# skipped under the per-chapter budget are never content defects, so they
# must never trigger the existing missing_required_blocks retry loop (see
# the caller in review_chapter).
_CODE_CELL_REVISION_TRIGGERING_CHECKS = frozenset(
    {
        "code_cell_no_code",
        "code_cell_execution_failed",
        "code_cell_execution_timeout",
        "code_cell_unsupported_language",
    }
)

# Truncation length for stderr/diagnostic text folded into a finding
# description - the sandbox's own `minimal_env` (code-executor/app/sandbox.py)
# already keeps real secrets/backend credentials out of the executed
# process's environment in the first place (a structural guarantee this
# function doesn't re-implement), so this bound exists only to keep a
# verbose or repetitive stack trace from producing an unbounded finding, the
# same convention already used elsewhere for `verification_error`.
_DIAGNOSTIC_CHARS = 500


async def _verify_code_cells(
    blocks: list[Block],
    *,
    code_execution: CodeExecutionService,
    settings: Settings,
) -> list[StructuralFinding]:
    """Runs every `code_cell` block through the sandboxed executor and
    classifies the result - never `code` (see `CodeContent`'s own docstring:
    static samples are explicitly allowed to be fragments that cannot run on
    their own) and never writes `block.content["execution"]` (that field's
    contract, per `CodeCellContent`'s own docstring, is "only ever set by
    the Run action" - this produces a separate, review-time-only finding
    instead, so verification can never be mistaken for the editor's
    user-triggered run).

    A successful run only proves the program executed without a reported
    error - never that it correctly demonstrates the concept it was written
    to teach. There is normally no ground truth to check that against: the
    writer is explicitly told never to invent expected output (see
    `code_cell_guidance` in app.agents.prompts), so a clean run with no
    declared expectation produces no finding at all, the same convention
    every other clean structural check already follows. The one exception
    (quality-governance follow-up, Phase 3.8B) is a HUMAN-declared
    `CodeCellContent.expected_stdout` - never writer-supplied, see that
    field's own docstring - compared against the real `stdout` only when
    the run succeeded and the captured output was not truncated."""
    if not settings.enable_code_cell_execution_verification:
        return []

    cells = [(index, block) for index, block in enumerate(blocks) if block.type is BlockType.CODE_CELL]
    if not cells:
        return []

    budget = settings.code_execution_max_cells_per_chapter
    checked, skipped = cells[:budget], cells[budget:]

    findings: list[StructuralFinding] = []
    if skipped:
        findings.append(
            StructuralFinding(
                check="code_cell_execution_skipped",
                description=(
                    f"code cell verification: this chapter has {len(cells)} runnable code "
                    f"cells, over the per-chapter budget of {budget} - block(s) "
                    f"{', '.join(str(index) for index, _ in skipped)} were not executed and "
                    "their correctness is unknown, not confirmed."
                ),
                dimension="accuracy",
                # Never "independently_verified" (the default every other
                # structural check gets): a skipped cell is explicitly NOT
                # verified, not a confirmed defect - this is honest about
                # that rather than relying on the blanket default.
                severity="major",
                reason="code_cell_execution_skipped",
                verification_status="unverified",
            )
        )

    limiter = get_limiter("code_execution", settings.concurrency_for("code_execution"))
    executor_unavailable_detail: str | None = None

    for index, block in checked:
        if executor_unavailable_detail is not None:
            # The executor already failed for an earlier cell THIS review
            # pass - every remaining cell would fail identically, so this
            # avoids N redundant timeout-prone HTTP calls while remaining
            # equally honest: nothing here was skipped out of neglect.
            findings.append(
                _verification_failed_finding(index, executor_unavailable_detail)
            )
            continue

        language = str(block.content.get("language") or "").strip()
        code = str(block.content.get("code") or "")

        if not code.strip():
            findings.append(
                StructuralFinding(
                    check="code_cell_no_code",
                    description=f"code cell verification: block {index} has no code in it.",
                    dimension="completeness",
                )
            )
            continue

        try:
            async with limiter.slot():
                try:
                    resolved = await code_execution.resolve_language(language)
                except CodeExecutionUnavailableError as exc:
                    executor_unavailable_detail = str(exc)[:_DIAGNOSTIC_CHARS]
                    findings.append(_verification_failed_finding(index, executor_unavailable_detail))
                    continue

                if resolved is None:
                    findings.append(
                        StructuralFinding(
                            check="code_cell_unsupported_language",
                            description=(
                                f"code cell verification: block {index} requests "
                                f"language {language!r}, which this deployment's sandboxed "
                                "executor does not support - use one of the supported "
                                "runnable languages, or a static `code` block instead."
                            ),
                            dimension="accuracy",
                        )
                    )
                    continue

                try:
                    result = await code_execution.execute(resolved.id, code)
                except CodeExecutionUnavailableError as exc:
                    executor_unavailable_detail = str(exc)[:_DIAGNOSTIC_CHARS]
                    findings.append(_verification_failed_finding(index, executor_unavailable_detail))
                    continue
                except ValidationFailedError as exc:
                    # By construction the only ValidationFailedError execute()
                    # can still raise here (empty-code and unsupported-language
                    # were already handled above) is the code-size ceiling.
                    findings.append(
                        StructuralFinding(
                            check="code_cell_execution_failed",
                            description=(
                                f"code cell verification: block {index} could not be submitted "
                                f"for execution: {str(exc)[:_DIAGNOSTIC_CHARS]}"
                            ),
                            dimension="accuracy",
                        )
                    )
                    continue
        except Exception as exc:  # noqa: BLE001 - a bug in this check must never
            # discard the whole chapter's AI review (which the OUTER caller in
            # course_service.py already treats as entirely advisory) nor crash
            # the report computation - fail closed on just this one cell,
            # same as every other verifier-crash path in this codebase.
            log.warning("Unexpected code-cell verification error for block %s: %s", index, exc)
            findings.append(_verification_failed_finding(index, str(exc)[:_DIAGNOSTIC_CHARS]))
            continue

        if result.status == "success":
            # Correctness check (quality-governance follow-up, Phase 3.8B):
            # ONLY against a HUMAN-declared `expected_stdout` (see
            # CodeCellContent's own field docstring for why this is never
            # writer-supplied) - a successful run alone still proves nothing
            # beyond "it ran" otherwise. Skipped entirely when the captured
            # output was truncated: a partial capture is not a trustworthy
            # basis for either a match or a mismatch claim, never guessed at.
            expected = block.content.get("expected_stdout")
            if expected is not None and str(expected).strip() and not result.truncated:
                actual = (result.stdout or "").strip()
                if actual != str(expected).strip():
                    findings.append(
                        StructuralFinding(
                            check="code_cell_output_mismatch",
                            description=(
                                f"code cell verification: block {index} ran without error, but its "
                                "output does not match the expected output declared for it. "
                                f"Expected: {str(expected).strip()[:_DIAGNOSTIC_CHARS]!r}. "
                                f"Actual: {actual[:_DIAGNOSTIC_CHARS]!r}."
                            ),
                            dimension="accuracy",
                        )
                    )
            continue  # a genuine match, or no declared expectation, needs no finding
        if result.status == "timeout":
            findings.append(
                StructuralFinding(
                    check="code_cell_execution_timeout",
                    description=(
                        f"code cell verification: block {index} did not finish within the "
                        f"time budget ({result.execution_time:g}s) - this does not prove the "
                        "program is conceptually wrong, only that it did not complete in time."
                    ),
                    dimension="accuracy",
                )
            )
            continue
        # result.status == "error": a real compile or runtime failure.
        stderr = (result.stderr or "").strip()[:_DIAGNOSTIC_CHARS]
        stage = "compile" if result.phase == "compile" else "run"
        findings.append(
            StructuralFinding(
                check="code_cell_execution_failed",
                description=(
                    f"code cell verification: block {index} failed to {stage} in the "
                    f"sandboxed executor"
                    + (f": {stderr}" if stderr else ".")
                ),
                dimension="accuracy",
            )
        )
    return findings


def _verification_failed_finding(index: int, detail: str) -> StructuralFinding:
    """The executor itself could not be asked (down, busy, unreachable) -
    distinct from a confirmed content defect: this never implies the code is
    wrong, and (per the fail-closed policy already established for every
    other verifier in app.services.quality_framework) still blocks approval
    at blocker severity until a fresh recomputation succeeds or an admin
    override is used - it is never escalated into a whole-report
    QualityEvaluationFailedError, since this is a per-cell verifier failure,
    not the quality-report computation itself crashing."""
    return StructuralFinding(
        check="code_cell_execution_unavailable",
        description=(
            f"code cell verification: block {index} could not be verified - the sandboxed "
            f"code executor was not available: {detail}"
        ),
        dimension="accuracy",
        verification_status="verification_failed",
        verifier="code_execution",
        verification_error=detail,
    )


def _block_word_count(block: Block) -> int:
    if block.type not in TEXTUAL_BLOCK_TYPES:
        return 0
    return len(str(block.content.get("text", "")).split())


# An objective's verb is the word the learner is measured on, so a banned verb
# only counts in that position - "understand" inside explanatory prose is
# perfectly fine. Matches "...will be able to understand..." and an item that
# opens with the verb outright.
_BANNED_VERB_RE = re.compile(
    r"(?:\b(?:able to|will|shall|can|should|to)\s+|^)"
    r"(" + "|".join(re.escape(verb) for verb in BANNED_OBJECTIVE_VERBS) + r")\b",
    re.IGNORECASE,
)

# House-style slips worth reporting but not worth a rewrite (severity minor,
# so they never trigger `needs_revision` on their own).
_STYLE_SLIPS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:e\.g\.|i\.e\.)", re.IGNORECASE), 'write "for example" or "that is"'),
    (re.compile(r"\bclick on\b", re.IGNORECASE), 'write "click", not "click on"'),
    (re.compile(r"\bplease\b", re.IGNORECASE), 'drop "please" from instructional copy'),
    (re.compile(r"\bthank you\b", re.IGNORECASE), 'drop "thank you" from instructional copy'),
    (
        re.compile(r"\b(?:you|users?|learners?|students?)\s+should\b", re.IGNORECASE),
        'use "must" for a required action; keep "should" for optional advice only',
    ),
)


def _pedagogy_issues(
    blocks: list[Block], profile: LearnerProfile | None, style: StyleGuide | None = None
) -> list[ReviewIssue]:
    """Deterministic checks for the rules the pedagogy brief states.

    Only runs when the course carries a learner profile: courses created
    before that feature never asked for these rules, so holding their content
    to them would raise issues the author never agreed to.
    """
    if profile is None:
        return []

    issues: list[ReviewIssue] = []
    for index, block in enumerate(blocks):
        if block.type is BlockType.LEARNING_OBJECTIVES:
            for item in block.content.get("items", []) or []:
                match = _BANNED_VERB_RE.search(str(item).strip())
                if match is None:
                    continue
                issues.append(
                    ReviewIssue(
                        severity="major",
                        category="pedagogy",
                        block_index=index,
                        description=(
                            f'Learning objective uses the unmeasurable verb '
                            f'"{match.group(1)}": {str(item).strip()[:160]}'
                        ),
                        suggestion=(
                            "Rewrite it with one verb from the approved Bloom's bank that "
                            "matches the cognitive level the task actually requires."
                        ),
                    )
                )

        words = _block_word_count(block)
        if words > profile.chunk_word_cap:
            issues.append(
                ReviewIssue(
                    severity="major",
                    category="chunk_size",
                    block_index=index,
                    description=(
                        f"This {block.type.value} block runs to {words} words, over the "
                        f"{profile.chunk_word_cap}-word delivery chunk cap."
                    ),
                    suggestion=(
                        "Split it into separate blocks, each with its own descriptive "
                        "heading, so no single block exceeds the cap."
                    ),
                )
            )

        # The MSTP slips are that guide's rules; a CMOS course has its own
        # checks (app/course/style_guide.py) and e.g. "e.g." is acceptable there.
        if block.type in TEXTUAL_BLOCK_TYPES and (style is None or style.base == "mstp"):
            text = str(block.content.get("text", ""))
            remedies = [remedy for pattern, remedy in _STYLE_SLIPS if pattern.search(text)]
            if remedies:
                issues.append(
                    ReviewIssue(
                        severity="minor",
                        category="style",
                        block_index=index,
                        description="House style (Microsoft Writing Style Guide) slip.",
                        suggestion="; ".join(remedies) + ".",
                    )
                )
    return issues


# Verbs allowed in a learning objective (Bloom's approved bank).
_APPROVED_OBJECTIVE_VERBS = {verb for verbs in BLOOM_VERBS.values() for verb in verbs}
_ABLE_TO_VERB_RE = re.compile(r"\bable to\s+([a-z']+)", re.IGNORECASE)
# Levels whose assessment may never be a multiple-choice quiz (Methodologies,
# Bloom rule 3: "never MCQ for Evaluate/Create").
_HIGH_LEVELS = ("Evaluate", "Create")
_NON_QUIZ_ASSESSMENTS = {
    BlockType.EXERCISE, BlockType.CHALLENGE, BlockType.CASE_STUDY, BlockType.REFLECTION,
}


def _objective_verb(item: str) -> str:
    match = _ABLE_TO_VERB_RE.search(item)
    if match:
        return match.group(1).casefold()
    words = item.strip().split(" ")
    return words[0].casefold().strip(".,:;") if words and words[0] else ""


def _standards_issues(
    blocks: list[Block], profile: LearnerProfile | None, design: DesignModels | None
) -> list[ReviewIssue]:
    """Accessibility and assessment-matching rules from the client's standards.

    Like `_pedagogy_issues`, this runs only for a course that opted in (a
    learner profile or a design model): older courses never agreed to these.
    """
    chosen = design is not None and bool(design.models)
    if profile is None and not chosen:
        return []
    bloom_checked_elsewhere = design is not None and design.has("bloom")

    issues: list[ReviewIssue] = []

    def add(severity: str, category: str, index: int, description: str, suggestion: str) -> None:
        issues.append(
            ReviewIssue(
                severity=severity,
                category=category,
                block_index=index,
                description=description,
                suggestion=suggestion,
            )
        )

    # Images need alt text, or an explicit "decorative" mark.
    for index, block in enumerate(blocks):
        if block.type is not BlockType.IMAGE or block.content.get("kind") == "toc":
            continue
        if block.content.get("decorative") or str(block.content.get("alt") or "").strip():
            continue
        add("major", "accessibility", index, "Image has no alt text.",
            "Write a short alt text describing what the image shows, or mark it decorative.")

    # Heading levels may not skip (H2 straight to H4).
    previous = 0
    for index, block in enumerate(blocks):
        if block.type is not BlockType.HEADING:
            continue
        level = int(block.content.get("level", 2) or 2)
        if previous and level > previous + 1:
            add("major", "accessibility", index,
                f"Heading level jumps from H{previous} to H{level}.",
                f"Use H{previous + 1} here so the heading hierarchy has no skipped level.")
        previous = level

    # Objectives: every verb must come from the approved bank (Bloom's own
    # check covers this when Bloom is selected, so it is not reported twice).
    levels: list[str] = []
    for index, block in enumerate(blocks):
        if block.type is not BlockType.LEARNING_OBJECTIVES:
            continue
        for item in block.content.get("items", []) or []:
            text = str(item)
            verb = _objective_verb(text)
            if _BANNED_VERB_RE.search(text) or not verb:
                continue  # unmeasurable verbs are reported by _pedagogy_issues
            if verb in _APPROVED_OBJECTIVE_VERBS:
                levels.extend(level for level, verbs in BLOOM_VERBS.items() if verb in verbs)
            elif profile is not None and not bloom_checked_elsewhere:
                add("minor", "pedagogy", index,
                    f'Objective verb "{verb}" is not in the approved Bloom bank: {text[:140]}',
                    "Use one verb from the approved bank that matches the task's cognitive level.")

    # A Create/Evaluate objective cannot be assessed by a quiz alone.
    if any(level in _HIGH_LEVELS for level in levels):
        kinds = {b.type for b in blocks}
        if BlockType.QUIZ in kinds and not (kinds & _NON_QUIZ_ASSESSMENTS):
            add("major", "assessment", -1,
                "An Evaluate or Create objective is assessed only by a multiple-choice quiz.",
                "Add a case study with justification (Evaluate) or an open-ended project or "
                "exercise (Create).")
    return issues


# Industry-research gap G1 (docs/INDUSTRY_RESEARCH_AND_GAP_ANALYSIS.md): a
# chapter can state a learning objective and never actually test it - the
# objectives read well but nothing in the chapter proves the learner met
# them. Every other BLOOM_VERBS verb and BANNED_OBJECTIVE_VERBS entry is a
# generic instructional word (describe/apply/understand/...), never a topic
# word, so excluding them from the overlap check leaves only the words that
# actually name what the objective is ABOUT - the same reasoning
# `_table_restates_earlier_text_issues` above already relies on for its own
# bag-of-words overlap, just with a stopword list instead of a frequency
# threshold, since objectives are short.
_OBJECTIVE_STOPWORDS: frozenset[str] = frozenset(
    {verb for verbs in BLOOM_VERBS.values() for verb in verbs}
    | {verb.casefold() for verb in BANNED_OBJECTIVE_VERBS}
    | {
        "a", "an", "the", "to", "of", "in", "on", "for", "and", "or", "with",
        "how", "what", "why", "when", "where", "this", "that", "these", "those",
        "is", "are", "be", "by", "from", "its", "it", "able", "course",
        "chapter", "learner", "learners", "you", "your", "will",
    }
)
# Below this many distinctive words, a vague objective ("Understand the
# basics") can't be matched to anything meaningfully - skipped, not flagged,
# since the heuristic has nothing reliable to check.
_OBJECTIVE_MIN_SIGNIFICANT_WORDS = 3
# A real shared topic, not exact phrasing, is the bar: two overlapping
# content words (e.g. "rate limiting") is already a strong signal a quiz/
# exercise is actually about this objective, not a coincidence.
_OBJECTIVE_MIN_SHARED_WORDS = 2


def _assessable_text(blocks: list[Block]) -> str:
    """Every word a learner is actually tested on: quiz questions/options/
    explanations, plus exercise instructions/steps/expected outcomes. Case
    studies and stories are deliberately excluded - they're practice
    scenarios, not the "quiz question or exercise" the research finding
    names as proof an objective was assessed."""
    parts: list[str] = []
    for block in blocks:
        if block.type is BlockType.QUIZ:
            for question in block.content.get("questions", []) or []:
                parts.append(str(question.get("question") or ""))
                parts.append(str(question.get("explanation") or ""))
                parts.extend(str(option) for option in question.get("options", []) or [])
        elif block.type is BlockType.EXERCISE:
            parts.append(str(block.content.get("instructions") or ""))
            parts.extend(str(step) for step in block.content.get("steps", []) or [])
            parts.append(str(block.content.get("expected_outcome") or ""))
    return " ".join(parts)


def _objective_traceability_issues(blocks: list[Block]) -> list[str]:
    """Every stated learning objective should be tested by at least one quiz
    question or exercise - otherwise the chapter promises something it never
    actually assesses (P0-1 in the research report). A chapter with no quiz
    or exercise at all is a separate, already-reported gap (template
    required-block-type/section checks), so this stays silent rather than
    flagging every objective again on top of that."""
    assessable_words = _significant_words(_assessable_text(blocks)) - _OBJECTIVE_STOPWORDS
    if not assessable_words:
        return []
    missing: list[str] = []
    for block in blocks:
        if block.type is not BlockType.LEARNING_OBJECTIVES:
            continue
        for item in block.content.get("items", []) or []:
            text = str(item).strip()
            if not text:
                continue
            words = _significant_words(text) - _OBJECTIVE_STOPWORDS
            if len(words) < _OBJECTIVE_MIN_SIGNIFICANT_WORDS:
                continue
            if len(words & assessable_words) < _OBJECTIVE_MIN_SHARED_WORDS:
                missing.append(
                    "learning objective is not tested by any quiz question or exercise: "
                    f"{text[:140]}"
                )
    return missing


def _visual_balance_issues(blocks: list[Block]) -> list[str]:
    """Deterministic text-to-visual pacing check (approved content-density
    requirement: a chapter should read as roughly 60% text / 40% visual,
    never a long unbroken stretch of prose). Two independent checks:

    1. The longest run of text-only blocks with no visual breaking it up -
       catches one egregious "wall of text" section even in an otherwise
       well-paced chapter.
    2. The chapter's overall visual count against its total text length -
       catches a chapter that's thin on visuals throughout without any one
       run being long enough to trip check 1.

    Both are counted from the real written blocks, not guessed from
    `estimated_words` - this runs after the chapter exists, so there's no
    reason to estimate what can be measured directly. Treated exactly like
    a missing required block (blocks approval, drives a revision) because a
    text-heavy chapter is a structural problem, not a matter of taste the
    model should be trusted to self-police via prompt wording alone."""
    issues: list[str] = []
    total_text_words = 0
    visual_count = 0
    running_words = 0
    worst_run = 0

    for block in blocks:
        if block.type in VISUAL_BLOCK_TYPES:
            visual_count += 1
            running_words = 0
            continue
        words = _block_word_count(block)
        total_text_words += words
        if block.type in TEXTUAL_BLOCK_TYPES:
            running_words += words
            worst_run = max(worst_run, running_words)
        # Any other block type (heading, callout, quiz, summary, divider,
        # ...) neither resets nor grows the run - it adds structure, not
        # something a learner looks at, so it doesn't count as visual relief.

    if worst_run > _MAX_TEXT_ONLY_RUN_WORDS:
        issues.append(
            f"visual balance: a stretch of about {worst_run} words of running text has no "
            "diagram, illustration, table or code example breaking it up - roughly a full page "
            "of text-only reading. Add a visual (or split the section and place one between the "
            "halves) so this chapter doesn't read as a wall of text."
        )

    expected_visuals = total_text_words // _WORDS_PER_EXPECTED_VISUAL
    if expected_visuals >= 2 and visual_count < expected_visuals - 1:
        issues.append(
            f"visual balance: this chapter has about {total_text_words} words of text but only "
            f"{visual_count} visual block(s) (diagram/illustration/table/code) - a chapter this "
            f"long needs roughly {expected_visuals} spread through it, not clustered in one "
            "place, to keep a roughly 60/40 text-to-visual balance."
        )
    return issues


# A paragraph this short reads as a stray caption fragment, not the real
# lead-in sentence the client's own complaint asked for ("a brief
# explanatory sentence... before or after the diagram").
_MIN_DIAGRAM_CONTEXT_WORDS = 8


def _diagram_context_issues(blocks: list[Block]) -> list[ReviewIssue]:
    """Client-reported complaint: "wherever block diagrams or flowcharts are
    included, a brief explanatory sentence should ideally be provided before
    or after the diagram to help readers understand it... this context is
    missing in a few places." Runs unconditionally - unlike `_pedagogy_
    issues`/`_standards_issues`, which only apply to a course that opted into
    a learner profile/design model - because a diagram dropped onto the page
    with no surrounding prose at all is a basic content-quality gap every
    course should be held to, not a standards preference some courses never
    agreed to.

    Flags a genuine structured diagram/flowchart/SmartArt (`image` block
    with `kind` `diagram` or `concept_experience` - deliberately never a
    photographic `illustration`, which this complaint was never aimed at,
    and never a `decorative` image, which carries no content to explain) when
    NEITHER its immediately preceding nor its immediately following block in
    reading order is a real textual block (`TEXTUAL_BLOCK_TYPES` - a bare
    heading or callout doesn't count as the explanatory sentence the client
    asked for) carrying at least `_MIN_DIAGRAM_CONTEXT_WORDS` words.

    The flagged `block_index` is deliberately the NEAREST adjacent textual
    block, never the diagram's own index: `Reviewer.review_to_notes` feeds
    this straight into `WriterAgent._revise_blocks`'s surgical path, which can
    only REPLACE an existing block at a given index (see `BlockReplacement`'s
    own docstring) - it can never insert a brand new one. Pointing at the
    diagram itself would have the revision model either leave it alone (the
    issue never actually gets fixed) or overwrite the diagram block's own
    content with prose (destroying the diagram to "fix" the complaint about
    it). Expanding an existing adjacent paragraph to add the lead-in sentence
    is the only fix this mechanism can safely make - so when neither neighbour
    is even a textual-type block to expand (a diagram boxed in by headings/
    other visuals on both sides), this deterministic check has no safe
    surgical target and is silently skipped rather than flagged - a genuinely
    isolated diagram like that is rare, and forcing it through here would
    mean either a wrong fix or (via `missing_required_blocks`) an expensive
    whole-chapter rewrite over one sentence, which this reviewer's own
    `revise_chapter` docstring says to avoid wherever a cheaper fix exists."""
    issues: list[ReviewIssue] = []
    last = len(blocks) - 1
    for index, block in enumerate(blocks):
        if block.type is not BlockType.IMAGE:
            continue
        if (block.content.get("kind") or "") not in ("diagram", "concept_experience"):
            continue
        if block.content.get("decorative"):
            continue
        prev_block = blocks[index - 1] if index > 0 else None
        next_block = blocks[index + 1] if index < last else None
        prev_ok = (
            prev_block is not None and prev_block.type in TEXTUAL_BLOCK_TYPES
            and _block_word_count(prev_block) >= _MIN_DIAGRAM_CONTEXT_WORDS
        )
        next_ok = (
            next_block is not None and next_block.type in TEXTUAL_BLOCK_TYPES
            and _block_word_count(next_block) >= _MIN_DIAGRAM_CONTEXT_WORDS
        )
        if prev_ok or next_ok:
            continue
        if prev_block is not None and prev_block.type in TEXTUAL_BLOCK_TYPES:
            target_index = index - 1
        elif next_block is not None and next_block.type in TEXTUAL_BLOCK_TYPES:
            target_index = index + 1
        else:
            continue
        issues.append(
            ReviewIssue(
                severity="major",
                category="clarity",
                block_index=target_index,
                description=(
                    "The diagram/flowchart next to this paragraph has no explanatory sentence "
                    "introducing or explaining it - a reader lands on the figure with no lead-in."
                ),
                suggestion=(
                    "Expand this paragraph to add a short sentence that introduces or explains "
                    "the diagram/flowchart right next to it, so it isn't dropped in with no context."
                ),
            )
        )
    return issues


# A bullet/numbered list line: an optional leading marker (-, *, a bullet
# character, or "1."/"1)"), then the item's own text. Group 1 is the marker
# (its first character tells `_bullet_infographic_issues` whether the author
# already signalled a real order), group 2 is the item text.
_BULLET_LINE_RE = re.compile(r"^\s*((?:[-*•])|(?:\d{1,2}[.)]))\s+(.+?)\s*$")
_MIN_INFOGRAPHIC_ITEMS = 2
_MAX_INFOGRAPHIC_ITEMS = 6
_MAX_INFOGRAPHIC_ITEM_WORDS = 8


def _bullet_infographic_issues(blocks: list[Block]) -> list[ReviewIssue]:
    """Client-reported complaint: "Some bullet points could be better
    presented as infographics to improve visual appeal and readability.
    However, they are still being displayed as plain text in certain
    sections." Runs unconditionally, same reasoning as
    `_diagram_context_issues` just above.

    Flags a `paragraph` block whose ENTIRE text is nothing but a short
    (2-6 line) bulleted/numbered list, where every item is itself SHORT (at
    most `_MAX_INFOGRAPHIC_ITEM_WORDS` words) - the exact shape the writer's
    own prompt already calls out as a `smart_art`/`honeycomb`/
    `chevron_process` candidate ("a SHORT list (2-6) of named items"), just
    never actually converted this time. Deliberately narrow: a paragraph
    that merely contains one incidental dash, or a numbered list of full
    SENTENCES (real explanatory steps, not short named items), is left
    alone - converting prose-as-steps into a diagram would paraphrase or
    compress real content, which this check must never risk; only a block
    that is unambiguously ALREADY just a bare list of short names/labels
    qualifies, so turning it into a diagram is a pure presentation change,
    never a content change. `LEARNING_OBJECTIVES`/`REFLECTION`/`SUMMARY`
    are deliberately out of scope - those are purpose-built structural
    checklists every course is expected to show as a plain list, not
    candidates for this complaint.

    `block_index` points at the paragraph's own index - unlike
    `_diagram_context_issues`, this fix genuinely replaces THIS block (not
    an adjacent one), which `BlockReplacement` already supports (`revision_
    user`'s own prompt explicitly allows a type change "if the reviewer
    explicitly asked for it" - this issue's `suggestion` does exactly
    that). The suggested `diagram_kind` is chosen deterministically here,
    not left to the revision model's own judgement: `chevron_process` when
    the items are numbered (the author already signalled a real order),
    `honeycomb` otherwise (the writer's own documented fallback for "no
    item has a genuine icon-able identity" - safe for arbitrary short
    labels this check can't itself tell apart from a true smart_art
    candidate)."""
    issues: list[ReviewIssue] = []
    for index, block in enumerate(blocks):
        if block.type is not BlockType.PARAGRAPH:
            continue
        text = str(block.content.get("text", ""))
        lines = [line for line in text.splitlines() if line.strip()]
        if not lines:
            continue
        matches = [_BULLET_LINE_RE.match(line) for line in lines]
        if not all(matches):
            continue
        if not (_MIN_INFOGRAPHIC_ITEMS <= len(matches) <= _MAX_INFOGRAPHIC_ITEMS):
            continue
        items = [match.group(2).strip() for match in matches]
        if any(len(item.split()) > _MAX_INFOGRAPHIC_ITEM_WORDS for item in items):
            continue
        numbered = matches[0].group(1)[0].isdigit()
        diagram_kind = "chevron_process" if numbered else "honeycomb"
        issues.append(
            ReviewIssue(
                severity="major",
                category="clarity",
                block_index=index,
                description=(
                    "This block is just a short bulleted list of named items, displayed as "
                    "plain text - it would read far more clearly as a small infographic."
                ),
                suggestion=(
                    f'Convert this "paragraph" block into an "image" block with '
                    f'image_kind="diagram", diagram_kind="{diagram_kind}". Keep every item\'s '
                    f"exact wording as its own node label - never drop, merge, or invent an item. "
                    f"The items are: {'; '.join(items)}."
                ),
            )
        )
    return issues


# ---------------------------------------------------------------------------
# teacher checks: the reviewer's per-section verdicts, made actionable
# ---------------------------------------------------------------------------

_SECTION_FAILURES: tuple[tuple[str, str, str, str], ...] = (
    # (field, category, severity, what a failure means)
    ("on_topic", "relevance", "major", "is not relevant to this course and chapter"),
    ("explains_heading", "clarity", "major", "does not actually explain what its heading promises"),
    ("meets_objective", "objective", "major", "does not serve the chapter objective"),
    ("accurate", "accuracy", "blocker", "contains information that is wrong"),
)


def _sections(blocks: list[Block]) -> list[tuple[int, int]]:
    """(heading index, end index exclusive) for every heading-led section."""
    starts = [index for index, block in enumerate(blocks) if block.type is BlockType.HEADING]
    return [(start, starts[n + 1] if n + 1 < len(starts) else len(blocks)) for n, start in enumerate(starts)]


def _target_block(blocks: list[Block], start: int, end: int, wanted: int) -> int:
    """The block an issue points at: the reviewer's choice when it lies inside
    the section, else the section's first block of prose."""
    if start < wanted < end:
        return wanted
    for index in range(start + 1, end):
        if blocks[index].type in TEXTUAL_BLOCK_TYPES:
            return index
    return start + 1 if start + 1 < end else start


def apply_section_checks(review: ChapterReview, blocks: list[Block]) -> None:
    """Turn the reviewer's per-section verdicts into issues on exact blocks.

    A failed check becomes a major (or, for accuracy, blocker) issue carrying
    the index of the block to rewrite, so the surgical revision changes only
    that block. A section the reviewer returned no verdict for is recorded in
    `unchecked_sections` and reported as a minor issue - it is never counted
    as having passed.
    """
    checks: dict[int, SectionCheck] = {}
    by_heading = {
        str(block.content.get("text") or "").strip().lower(): index
        for index, block in enumerate(blocks)
        if block.type is BlockType.HEADING
    }
    for check in review.section_checks:
        index = check.heading_index
        if not (0 <= index < len(blocks) and blocks[index].type is BlockType.HEADING):
            index = by_heading.get(check.heading.strip().lower(), -1)
        if index >= 0:
            checks.setdefault(index, check)

    for start, end in _sections(blocks):
        if end - start <= 1:
            continue  # a heading with nothing under it is the structure check's business
        heading = str(blocks[start].content.get("text") or "").strip()
        check = checks.get(start)
        answered = check is not None and any(
            getattr(check, field) is not None for field, *_ in _SECTION_FAILURES
        )
        if check is None or not answered:
            review.unchecked_sections.append(heading)
            review.issues.append(
                ReviewIssue(
                    severity="minor",
                    category="unchecked",
                    block_index=start,
                    description=f'The reviewer returned no verdict for section "{heading}", so it is unchecked.',
                    suggestion="Review this section by hand.",
                )
            )
            continue
        target = _target_block(blocks, start, end, check.problem_block)
        detail = f": {check.problem}" if check.problem else "."
        for field, category, severity, meaning in _SECTION_FAILURES:
            if getattr(check, field) is False:
                review.issues.append(
                    ReviewIssue(
                        severity=severity,
                        category=category,
                        block_index=target,
                        description=f'Section "{heading}" {meaning}{detail}',
                        suggestion=check.fix or "Rewrite this block so the section does its job.",
                    )
                )
        if check.unsupported is True:
            review.issues.append(
                ReviewIssue(
                    severity="major",
                    category="unsupported",
                    block_index=target,
                    description=f'Section "{heading}" states facts the research does not cover, so they are unverified{detail}',
                    suggestion=check.fix or "Remove the unverified specifics or state only what the research supports.",
                )
            )
        repeated = check.repeats_block
        if repeated is not None and 0 <= repeated < start:
            review.issues.append(
                ReviewIssue(
                    severity="major",
                    category="repetition",
                    block_index=target,
                    description=f'Section "{heading}" re-teaches what block {repeated} already covered{detail}',
                    suggestion=check.fix or "Replace the repeated material with something the learner has not seen yet.",
                )
            )


_DUP_RUN = 5
_DUP_SHARE = 0.85
_DUP_WORD_RE = re.compile(r"[a-z0-9']+")


def _runs_of(text: str) -> set[tuple[str, ...]]:
    words = _DUP_WORD_RE.findall(text.lower())
    return {tuple(words[i : i + _DUP_RUN]) for i in range(max(0, len(words) - _DUP_RUN + 1))}


def _duplicate_text_issues(blocks: list[Block]) -> list[ReviewIssue]:
    """A floor under the reviewer's meaning-based repetition check: a block
    that is almost word for word an earlier one is a duplicate whatever the
    model said. Paraphrased repetition is judged by the reviewer itself."""
    seen: list[tuple[int, set[tuple[str, ...]]]] = []
    issues: list[ReviewIssue] = []
    for index, block in enumerate(blocks):
        if block.type not in TEXTUAL_BLOCK_TYPES:
            continue
        runs = _runs_of(str(block.content.get("text") or ""))
        if len(runs) < 6:
            continue
        for earlier, earlier_runs in seen:
            if len(runs & earlier_runs) / len(runs) >= _DUP_SHARE:
                issues.append(
                    ReviewIssue(
                        severity="major",
                        category="repetition",
                        block_index=index,
                        description=f"This block repeats block {earlier} almost word for word.",
                        suggestion="Replace it with the next step of the explanation instead of saying it again.",
                    )
                )
                break
        seen.append((index, runs))
    issues.extend(_table_restates_earlier_text_issues(blocks))
    return issues


def _table_text(block: Block) -> str:
    """A table's caption + every column header + every cell, flattened into
    one string."""
    content = block.content
    parts = [str(content.get("caption") or "")]
    parts.extend(str(c) for c in content.get("columns") or [])
    for row in content.get("rows") or []:
        cells = row.get("cells") if isinstance(row, dict) else getattr(row, "cells", [])
        parts.extend(str(cell) for cell in (cells or []))
    return " ".join(parts)


# A TABLE restating an earlier callout/paragraph needs a DIFFERENT technique
# from `_runs_of`'s contiguous-5-word-run check above, not just a wider type
# filter on the same one (checked, real finding, do not "simplify" this
# back to one shared function without re-reading this comment): the exact
# same facts, reorganised from flowing prose into discrete table cells
# (connective words like "Symptom-"/"Fix-"/colons/semicolons dropped, each
# clause split across its own cell), breaks almost every contiguous 5-word
# run even when the underlying wording is otherwise identical - confirmed
# directly: a real client-reported duplicate ("Common Mistake" callout
# restated in a later Mistake/Symptom/Fix table) measured only ~0.39 run
# overlap, the correctness threshold, well under `_DUP_SHARE`. A plain
# bag-of-words Jaccard-style overlap survives that reordering, since it
# never depends on word ADJACENCY - only real content words, filtered
# through the same `_DUP_WORD_RE` tokenizer, so "symptom"/"fix" column
# headers (both already present in the callout's own prose) don't
# artificially count against the match.
_TABLE_DUP_WORD_SHARE = 0.6
_TABLE_DUP_MIN_WORDS = 8


def _significant_words(text: str) -> set[str]:
    return set(_DUP_WORD_RE.findall(text.lower()))


def _table_restates_earlier_text_issues(blocks: list[Block]) -> list[ReviewIssue]:
    """A TABLE whose own words mostly already appeared in an earlier
    TEXTUAL_BLOCK_TYPES block is very likely the same content restated, not
    a genuinely new comparison/reference table - see this function's own
    module-level comment above for why this needs its own, different
    technique from the contiguous-run check just above."""
    seen_words: list[tuple[int, set[str]]] = []
    issues: list[ReviewIssue] = []
    for index, block in enumerate(blocks):
        if block.type is BlockType.TABLE:
            table_words = _significant_words(_table_text(block))
            if len(table_words) >= _TABLE_DUP_MIN_WORDS:
                for earlier, earlier_words in seen_words:
                    shared = len(table_words & earlier_words) / len(table_words)
                    if shared >= _TABLE_DUP_WORD_SHARE:
                        issues.append(
                            ReviewIssue(
                                severity="major",
                                category="repetition",
                                block_index=index,
                                description=(
                                    f"This table restates block {earlier}'s own content instead of "
                                    "adding something new."
                                ),
                                suggestion=(
                                    "Replace it with a table that compares or extends what block "
                                    f"{earlier} already said, or remove it."
                                ),
                            )
                        )
                        break
        if block.type in TEXTUAL_BLOCK_TYPES:
            words = _significant_words(str(block.content.get("text") or ""))
            if len(words) >= _TABLE_DUP_MIN_WORDS:
                seen_words.append((index, words))
    return issues


# MOM Phase 4 - Content Level 3 ("experiential") is a prompt-level framing
# shift (see content_level_brief), but a framing shift alone can be ignored
# by the model with nothing to catch it - this is the actual generation
# validation path the MOM requires: a deterministic, post-hoc check that the
# chapter really contains the experiential elements the level promises,
# reusing the EXISTING EXERCISE/CHALLENGE/CASE_STUDY/STORY schemas (no new
# block type, no new content field) and the EXISTING missing_required_blocks
# -> full-rewrite retry path (see CourseService._generate_chapter's
# `max_review_revisions` loop) rather than a parallel validation system.
#
# "Worked, hands-on practice" maps onto ExerciseContent's own fields:
# `expected_outcome` is the required expected output, and `steps`/`hints`
# are the required step-by-step/constraint guidance - a block with neither
# is just a labelled heading, exactly what the MOM says not to accept.
# "Realistic scenario with a decision and a reflection" maps onto
# CaseStudyContent's `context`+`challenge` (the situation and its decision
# point) plus `outcome`/`lessons` (the evaluation/reflection), or StoryContent's
# `text`+`takeaway` for a lighter-weight narrative scenario.
def _content_level_3_issues(blocks: list[Block], content_level: int) -> list[str]:
    if content_level != 3:
        return []

    has_worked_exercise = False
    for block in blocks:
        if block.type not in (BlockType.EXERCISE, BlockType.CHALLENGE):
            continue
        content = block.content
        if str(content.get("expected_outcome", "")).strip() and (
            content.get("steps") or content.get("hints")
        ):
            has_worked_exercise = True
            break

    has_realistic_scenario = False
    for block in blocks:
        if block.type is BlockType.CASE_STUDY:
            content = block.content
            if (
                str(content.get("context", "")).strip()
                and str(content.get("challenge", "")).strip()
                and (content.get("outcome") or content.get("lessons"))
            ):
                has_realistic_scenario = True
                break
        elif block.type is BlockType.STORY:
            content = block.content
            if str(content.get("text", "")).strip() and str(content.get("takeaway", "")).strip():
                has_realistic_scenario = True
                break

    issues: list[str] = []
    if not has_worked_exercise:
        issues.append(
            "content level 3 (experiential): this chapter needs at least one `exercise` or "
            "`challenge` block with a concrete `expected_outcome` plus `steps` or `hints` - a "
            "hands-on activity with real instructions and a worked, checkable result, not just "
            "a heading."
        )
    if not has_realistic_scenario:
        issues.append(
            "content level 3 (experiential): this chapter needs at least one `case_study` block "
            "(with `context`, `challenge`, and an `outcome` or `lessons`) or `story` block (with "
            "`text` and a `takeaway`) presenting a realistic scenario or situation-based decision, "
            "not purely abstract explanation."
        )
    return issues


# Learning-approach deterministic enforcement (quality-governance follow-up,
# Phase 3.10b). Deliberately TWO separate, standalone functions - never
# folded into `_content_level_3_issues` (unmodified, same signature, same
# content_level==3-only trigger as before this phase) and never merged with
# each other into one function returning ambiguously-sourced text: each
# gets its own fixed `StructuralFinding.check` tag at its own call site in
# `_apply_structural_checks`, matching every other check in this module -
# the tag is never inferred from the returned description text.
#
# Each reuses the SAME structural shapes `_content_level_3_issues` already
# established (worked exercise; realistic scenario) - duplicated here
# rather than shared, specifically so this phase can never change that
# function's own tested behaviour. The two trigger conditions are
# orthogonal (content_level==3 vs a requested learning_approaches entry)
# and can both fire on the same chapter without conflict - they just
# produce separately-worded, separately-tagged findings.
def _hands_on_issues(blocks: list[Block], learning_approaches: list[str]) -> list[str]:
    if "hands_on" not in learning_approaches:
        return []

    has_worked_exercise = False
    for block in blocks:
        if block.type not in (BlockType.EXERCISE, BlockType.CHALLENGE):
            continue
        content = block.content
        if str(content.get("expected_outcome", "")).strip() and (
            content.get("steps") or content.get("hints")
        ):
            has_worked_exercise = True
            break
    if has_worked_exercise:
        return []

    return [
        "learning approach 'hands_on': this chapter needs at least one `exercise` or "
        "`challenge` block with a concrete `expected_outcome` plus `steps` or `hints` - a "
        "hands-on activity with real instructions and a worked, checkable result, not just "
        "a heading."
    ]


# `situation_based` scope note (read before changing this check): its own
# prompt guidance (learning_approaches_brief in app.agents.prompts) asks
# for a situation with AT LEAST TWO evaluated responses - this check
# verifies only the presence of a real scenario block, the same minimum
# bar `scenario_based` gets, never the two-response structure itself,
# which has no dedicated schema field to check deterministically. That
# limitation is stated directly in the finding text ONLY when the minimum
# bar itself is unmet (so a revision pass receives an honest instruction
# about what's actually being asked for) - it is NEVER added as its own
# separate, unconditional issue, so a chapter that already satisfies the
# minimum bar is not flagged or sent to a pointless revision over a scope
# limitation it cannot fix.
def _scenario_approach_issues(blocks: list[Block], learning_approaches: list[str]) -> list[str]:
    approaches = [a for a in ("scenario_based", "situation_based") if a in learning_approaches]
    if not approaches:
        return []

    has_realistic_scenario = False
    for block in blocks:
        if block.type is BlockType.CASE_STUDY:
            content = block.content
            if (
                str(content.get("context", "")).strip()
                and str(content.get("challenge", "")).strip()
                and (content.get("outcome") or content.get("lessons"))
            ):
                has_realistic_scenario = True
                break
        elif block.type is BlockType.STORY:
            content = block.content
            if str(content.get("text", "")).strip() and str(content.get("takeaway", "")).strip():
                has_realistic_scenario = True
                break
    if has_realistic_scenario:
        return []

    names = "'/'".join(approaches)
    text = (
        f"learning approach '{names}': this chapter needs at least one `case_study` block "
        "(with `context`, `challenge`, and an `outcome` or `lessons`) or `story` block (with "
        "`text` and a `takeaway`) presenting a realistic scenario - not purely abstract "
        "explanation."
    )
    if "situation_based" in approaches:
        text += (
            " (This is the minimum structural bar for 'situation_based' - it does NOT verify "
            "evaluating at least two plausible responses, which remains unverified regardless "
            "of this finding.)"
        )
    return [text]


# `example_driven` parity fix (follow-up to this phase): `hands_on` and
# `scenario_based`/`situation_based` above already get a real presence-
# forcing retry gate; `example_driven` had none at all - a real, confirmed
# asymmetry, not a deliberate design choice. Scoped to `template.kind ==
# "technical"` ONLY: WRITER_SYSTEM's own guidance for this approach allows a
# `callout`/`paragraph` walkthrough instead of a `code`/`code_cell` block
# "otherwise" (i.e. for a non-technical topic) - there is no schema field
# that reliably distinguishes "this paragraph is a genuine worked-example
# walkthrough" from "this paragraph is ordinary prose", so checking for one
# on a non-technical chapter would be guessing, not verifying (the exact
# same caution `_scenario_approach_issues` already applies to
# `situation_based`'s unverifiable two-response requirement, one function
# up). A technical chapter's worked example, by contrast, has one real,
# writer-controlled, schema-enforced signal: a `code`/`code_cell` block
# with actual code text - that minimum bar is what this checks, nothing
# more (never a judgement on whether the example is good, only whether one
# exists at all, exactly like `_hands_on_issues`/`_scenario_approach_issues`
# above).
def _example_driven_issues(blocks: list[Block], learning_approaches: list[str], template_kind: str) -> list[str]:
    if "example_driven" not in learning_approaches:
        return []
    if template_kind != "technical":
        return []

    for block in blocks:
        if block.type in (BlockType.CODE, BlockType.CODE_CELL) and str(block.content.get("code", "")).strip():
            return []

    return [
        "learning approach 'example_driven': this technical chapter needs at least one "
        "`code`/`code_cell` block with real code - a genuinely worked example, not just a "
        "labelled heading."
    ]


# MOM Phase 7 - section completeness: the OBJECTIVE half of completeness
# checking (see chapter_contract_brief in app.agents.prompts for the
# meaning-dependent half, handled by the reviewer model's own judgement).
# These three failure modes are structural, not matters of interpretation -
# an empty heading, a chapter that just stops, or Python that doesn't parse
# are true regardless of what the chapter was supposed to be about, so they
# don't need - and shouldn't wait on - a model call to catch.
_PLACEHOLDER_HEADING_TEXT = {
    "",
    "todo",
    "tbd",
    "tba",
    "untitled",
    "untitled section",
    "section title",
    "placeholder",
    "[placeholder]",
    "heading",
    "title",
}


_MIN_NESTED_SECTION_WORDS = 8


def _flatten_expected_headings(
    sections: list[ChapterSection], *, level: int
) -> list[tuple[int, str]]:
    """Walk a chapter's nested TOC structure (Section/Subsection/Topic) into
    a flat, ordered list of (expected_level, title) pairs."""
    expected: list[tuple[int, str]] = []
    for section in sections:
        expected.append((level, section.title))
        expected.extend(_flatten_expected_headings(section.sections, level=level + 1))
    return expected


def _heading_positions(blocks: list[Block]) -> list[tuple[int, int, str]]:
    """(block_index, level, normalized title) for every HEADING block."""
    return [
        (index, int(block.content.get("level") or 0), str(block.content.get("text") or "").strip())
        for index, block in enumerate(blocks)
        if block.type is BlockType.HEADING
    ]


def _nested_section_word_count(blocks: list[Block], heading_index: int, heading_level: int) -> int:
    """Real content between a heading and the next heading of equal or
    shallower level (or the end of the chapter) - a non-HEADING block with
    no `text` field (an image, table, exercise, etc.) still counts as real
    content, it just isn't text to word-count."""
    total = 0
    for block in blocks[heading_index + 1 :]:
        if block.type is BlockType.HEADING and int(block.content.get("level") or 0) <= heading_level:
            break
        text = block.content.get("text")
        if isinstance(text, str) and text.strip():
            total += len(text.split())
        else:
            total += _MIN_NESTED_SECTION_WORDS
    return total


def _nested_heading_structure_findings(
    blocks: list[Block], chapter: BlueprintChapter | None
) -> list[StructuralFinding]:
    """Deterministic (never AI-judged) proof that a 3/4-Level TOC's nested
    section/subsection/topic structure genuinely landed in the generated
    chapter as real headings, in the right order, at the right levels, each
    with real content under it - backs up WRITER_SYSTEM's own instruction
    rather than trusting it blindly (app.agents.prompts.WRITER_SYSTEM).
    A no-op for a flat/legacy chapter (no nested `sections`), so every
    pre-existing course is completely unaffected."""
    if chapter is None or not any(section.sections for section in chapter.sections):
        return []
    expected = _flatten_expected_headings(chapter.sections, level=2)
    by_title = {
        text.strip().lower(): (index, level) for index, level, text in _heading_positions(blocks)
    }

    findings: list[StructuralFinding] = []
    last_block_index = -1
    for expected_level, title in expected:
        hit = by_title.get(title.strip().lower())
        if hit is None:
            findings.append(
                StructuralFinding(
                    check="missing_nested_heading",
                    description=(
                        f"nested heading '{title}' (expected at level {expected_level}) is missing"
                    ),
                    dimension="completeness",
                )
            )
            continue
        block_index, actual_level = hit
        if actual_level != expected_level:
            findings.append(
                StructuralFinding(
                    check="incorrect_heading_level",
                    description=(
                        f"heading '{title}' is level {actual_level}, expected level {expected_level}"
                    ),
                    dimension="completeness",
                )
            )
        if block_index < last_block_index:
            findings.append(
                StructuralFinding(
                    check="heading_out_of_order",
                    description=f"heading '{title}' appears out of the TOC's own order",
                    dimension="completeness",
                )
            )
        else:
            last_block_index = block_index
        if _nested_section_word_count(blocks, block_index, actual_level) < _MIN_NESTED_SECTION_WORDS:
            findings.append(
                StructuralFinding(
                    check="empty_heading_section",
                    description=f"heading '{title}' has no real explanation under it",
                    dimension="completeness",
                )
            )
    return findings


def _section_completeness_issues(blocks: list[Block]) -> list[str]:
    issues: list[str] = []

    for index, block in enumerate(blocks):
        if block.type is BlockType.HEADING:
            text = str(block.content.get("text", "")).strip()
            if text.lower() in _PLACEHOLDER_HEADING_TEXT:
                issues.append(
                    f"section completeness: block {index} is a heading with no real title "
                    f"({text!r}) - give it a specific, descriptive heading or remove it."
                )

    # A chapter that ends on a heading (or on a heading followed only by
    # dividers) started a section and never filled it in.
    for block in reversed(blocks):
        if block.type is BlockType.DIVIDER:
            continue
        if block.type is BlockType.HEADING:
            issues.append(
                "section completeness: the chapter ends immediately after a heading with no "
                "content following it - finish that section instead of leaving it empty."
            )
        break

    for index, block in enumerate(blocks):
        if block.type is not BlockType.CODE:
            continue
        language = str(block.content.get("language", "")).strip().lower()
        code = str(block.content.get("code", "")).strip()
        if not code:
            issues.append(
                f"section completeness: block {index} is a code block with no code in it."
            )
        elif language in ("python", "py"):
            try:
                ast.parse(code)
            except SyntaxError as exc:
                issues.append(
                    f"section completeness: block {index}'s Python code does not parse "
                    f"({exc.msg} at line {exc.lineno}) - fix the syntax error."
                )

    # Required-content-block emptiness (quality-governance follow-up, Phase
    # 3.9a): structurally present but genuinely empty, the same class of
    # defect as a placeholder heading or a code block with no code above -
    # true regardless of content_level/learning_approaches, so unlike
    # `_content_level_3_issues` this never checks WHICH fields are set
    # (expected_outcome+steps/hints for a level-3 exercise), only whether
    # the block's OWN core content is blank. Each check targets exactly the
    # field(s) with no schema default distinguishing them as optional (see
    # each block's own content model) - never a field the schema itself
    # already treats as optional, which would make valid optional content
    # mandatory with no evidence for it.
    for index, block in enumerate(blocks):
        if block.type is BlockType.LEARNING_OBJECTIVES:
            items = block.content.get("items") or []
            if not any(str(item).strip() for item in items):
                issues.append(
                    f"section completeness: block {index} is a learning objectives block "
                    "with no real objectives listed - add at least one, or remove the block."
                )
        elif block.type is BlockType.QUIZ:
            questions = block.content.get("questions") or []
            if not questions:
                issues.append(
                    f"section completeness: block {index} is a quiz with no questions in it."
                )
        elif block.type is BlockType.SUMMARY:
            # `next_steps` is deliberately NOT checked here - nothing in the
            # template/prompt contracts evidences it as always required
            # (unlike `key_takeaways`, a summary's own defining content), so
            # flagging it would make valid optional content mandatory with
            # no evidence for that requirement.
            takeaways = block.content.get("key_takeaways") or []
            if not any(str(item).strip() for item in takeaways):
                issues.append(
                    f"section completeness: block {index} is a summary with no key "
                    "takeaways listed - a summary with nothing to take away isn't "
                    "summarizing anything."
                )
        elif block.type in (BlockType.EXERCISE, BlockType.CHALLENGE):
            # Both block types share ExerciseContent (see BLOCK_CONTENT_MODELS)
            # and `_content_level_3_issues` already treats them identically -
            # this does too. Only `instructions` - the one ExerciseContent
            # field with no schema default (see its own class), unlike
            # `steps`/`hints`/`expected_outcome`, which the schema itself
            # already treats as optional-by-default and which
            # `_content_level_3_issues` below already has its own, stricter,
            # level-3-specific requirement for (never duplicated here).
            instructions = str(block.content.get("instructions", "")).strip()
            if not instructions:
                kind = "exercise" if block.type is BlockType.EXERCISE else "challenge"
                issues.append(
                    f"section completeness: block {index} is an {kind} with no "
                    "instructions - a learner can't do an exercise that doesn't say what "
                    "to do."
                )

    return issues
