"""Post-pagination visual audit and repair.

`page_visual_fraction` (app.course.document.layout) measures a page's real
visual/text balance from its actual rendered heights, and `flow_blocks`'s
own keep-together rule stops a visual from being separated from its lead-in
text - both already existed before this module. What was still missing:
nothing ever ACTED on a page that measured as deficient - the number was
only ever logged. This module is that action: for every content page that's
still thin on visuals after normal generation, plan a visual specifically
for THAT page's own text, generate it through the exact same
DiagramService/ConceptVisualService/ImageService pipeline every other
visual in this codebase already goes through (never a separate, parallel
generation system), insert it, and re-paginate - bounded to a few passes,
every page that still can't be repaired reported by name and reason rather
than silently left as-is.
"""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable

from pydantic import BaseModel, Field

from app.core.concurrency import get_limiter
from app.core.logging import get_logger
from app.core.metrics import phase as metrics_phase
from app.course.document.builder import reflow_document
from app.course.document.layout import image_generation_failed, page_visual_fraction
from app.course.document.layout_validator import validate_document
from app.core.ids import block_id as new_block_id
from app.schemas.blocks import TEXTUAL_BLOCK_TYPES, BlockType
from app.schemas.document import Block, BlockLayout, BlockMeta, BlockStyle, CourseDocument, Page
from app.schemas.template import CourseTemplate
from app.services.image_service import ImageService, chapter_section_context
from app.services.openai_service import AIClient

log = get_logger(__name__)

# A page below this visual-area fraction is "deficient". Deliberately well
# under the 40% target, not equal to it - the tolerance the brief asks for:
# a page at 30-40% is a reasonable, natural outcome of real content and
# must not trigger regeneration just to chase an exact number, but a page
# at 0-10% (no visual at all, or a token one) is a genuine gap.
MIN_VISUAL_FRACTION = 0.20

# Below this many words, a page's own text isn't substantial enough to plan
# a genuinely relevant visual for - forcing one on here is exactly the
# "irrelevant image inserted just to fill space" the brief says not to do.
MIN_WORDS_TO_ILLUSTRATE = 60

# A page made up ONLY of these has nothing a visual would explain, however
# long it is - a quiz's questions, a summary's bullet list, a divider.
_NON_ILLUSTRABLE_TYPES = {
    BlockType.QUIZ,
    BlockType.SUMMARY,
    BlockType.DIVIDER,
    BlockType.EXERCISE,
    BlockType.CHALLENGE,
    BlockType.REFLECTION,
    BlockType.LEARNING_OBJECTIVES,
}

MAX_REPAIR_PASSES = 2


def _block_word_count(block: Block) -> int:
    if block.type not in TEXTUAL_BLOCK_TYPES:
        return 0
    return len(str(block.content.get("text", "")).split())


def page_needs_visual(page_blocks: list[Block]) -> bool:
    """True when `page_blocks` (one page's worth) is both visually thin AND
    has real text a visual could actually explain - the two independent
    conditions that keep this from ever firing on a legitimately text-only
    page (a quiz, a short summary) just because its fraction happens to be
    low."""
    if not page_blocks:
        return False
    if page_visual_fraction(page_blocks) >= MIN_VISUAL_FRACTION:
        return False
    if sum(_block_word_count(b) for b in page_blocks) < MIN_WORDS_TO_ILLUSTRATE:
        return False
    illustrable_types = {b.type for b in page_blocks} - _NON_ILLUSTRABLE_TYPES
    return bool(illustrable_types)


def _page_text(page_blocks: list[Block]) -> str:
    parts = []
    for block in page_blocks:
        if block.type is BlockType.HEADING:
            parts.append(str(block.content.get("text", "")))
        elif block.type in TEXTUAL_BLOCK_TYPES:
            parts.append(str(block.content.get("text", "")))
    return "\n\n".join(p for p in parts if p.strip())


class PageVisualPlan(BaseModel):
    """What the repair planner decides this one page's missing visual
    should be - the same shape of decision WRITER_SYSTEM makes for a whole
    chapter, scoped down to a single already-written page's own text."""

    needs_visual: bool = True
    reason_if_not: str = ""
    purpose: str = ""
    prompt: str = ""
    caption: str = ""
    kind: str = "illustration"  # "illustration" | "diagram" | "concept_experience"
    diagram_kind: str = ""
    illustration_style: str = ""
    expected_labels: list[str] = Field(default_factory=list)


REPAIR_PLANNER_SYSTEM = """\
You look at ONE already-written page from an educational course and decide \
whether it needs a visual, and if so, exactly what kind - the same kind of \
call a course's own writer already makes for a whole chapter, just scoped \
to this one page's own text. Never invent facts beyond what the page text \
says.

First decide: does this page's content have anything a visual could \
actually explain? Say `needs_visual: false` (with a one-line \
`reason_if_not`) for a page that's pure narrative, motivation, opinion, or \
otherwise has no concept/process/structure/scene worth depicting - do not \
force an image onto text that has nothing to show.

When it does need one, pick exactly one `kind`:
- A programming/DSA/databases/networks/OS/system-design/cloud/AI-ML/
  software-engineering topic centred on ONE nameable technical concept with
  real internal structure (a class and its objects, a data structure, a
  protocol, a pipeline, a state machine) -> "concept_experience". Leave
  `diagram_kind` blank.
- Steps that happen in order, a procedure, a decision point -> "diagram"
  with `diagram_kind: flow_chart` (or `process`/`cycle` for a repeating
  sequence, `swimlane` if which role/system does each step matters,
  `data_flow_diagram` for a system/pipeline walkthrough with external
  callers and data stores).
- A thing made of parts, or things related to each other, for a
  NON-technical or biology/life-science subject -> "diagram" with
  `diagram_kind: schematic` (a real physical arrangement), `concept_map`
  (abstract relationships), `hierarchy` (parent/child), `comparison` (two+
  things side by side), or `er_diagram` (a genuine database schema).
- Physics, chemistry or math needing to show the real apparatus, molecule,
  scene or graph, OR any subject needing an actual illustrative picture
  (anatomy, a historical scene, a geographic/geological scene, a
  well-known technical-architecture illustration) -> "illustration" with
  `illustration_style: "textbook"`. If the picture needs specific words
  rendered in it, list each one exactly spelled in `expected_labels` -
  otherwise leave it empty and let the picture be text-free.
- Nothing else fits, or you're unsure -> "illustration", `illustration_style`
  left blank.

Never diagram/illustrate the course or page itself, only the subject
matter. `purpose` is one line on why this visual helps; `prompt` is the
precise brief the actual generator will use (every component/step/scene
detail it needs, not just a style description); `caption` is a short
reader-facing line shown under the visual.
"""


def _build_repair_block(plan: PageVisualPlan, template: CourseTemplate, reference: Block) -> Block:
    kind = plan.kind if plan.kind in ("diagram", "concept_experience") else "illustration"
    content: dict = {
        "purpose": plan.purpose,
        "prompt": plan.prompt,
        "caption": plan.caption,
        "kind": kind,
        "diagram_kind": plan.diagram_kind.strip().lower().replace(" ", "_") if kind == "diagram" else "",
        "illustration_style": plan.illustration_style.strip().lower() if kind == "illustration" else "",
        "expected_labels": [label.strip() for label in plan.expected_labels if label.strip()],
    }
    return Block(
        id=new_block_id(),
        type=BlockType.IMAGE,
        content=content,
        style=BlockStyle.model_validate(template.style_for(BlockType.IMAGE)),
        layout=BlockLayout(),
        meta=BlockMeta(
            chapter_id=reference.meta.chapter_id,
            chapter_number=reference.meta.chapter_number,
            section_key=reference.meta.section_key,
            origin="inserted",
        ),
    )


def _insertion_index(page_blocks: list[Block]) -> int:
    """Right after the last textual block on the page - a visual added
    during repair pairs with whatever explanation is already there, the
    same "visual follows the text it illustrates" convention every other
    visual in this codebase already follows. Falls back to the very end of
    the page when there's no textual block to anchor to (a page of only
    headings/callouts, say)."""
    last_text_index = -1
    for index, block in enumerate(page_blocks):
        if block.type in TEXTUAL_BLOCK_TYPES:
            last_text_index = index
    return last_text_index + 1 if last_text_index >= 0 else len(page_blocks)


def _heading_scoped_text(page_blocks: list[Block], insertion_index: int) -> str:
    """The text of the ONE heading-delimited section the repaired visual
    will actually land in - from the heading immediately before
    `insertion_index` through to `insertion_index` itself - not the whole
    page's text from its first heading on.

    Real, confirmed bug this fixes: a page can carry more than one
    heading (always possible for a template's own adjacent sections, and
    routine now that nested TOCs put Section/Subsection/Topic headings a
    few short paragraphs apart - see app.schemas.course.TocSection). The
    old `_page_text(page_blocks)` call handed the planner EVERY heading on
    the page concatenated together, so its one purpose/prompt/caption
    described whichever heading happened to read as the page's overall
    topic (almost always the first) - never necessarily the heading the
    new image actually ends up sitting next to. Two images repaired onto
    two different multi-heading pages could then end up captioned
    identically, each describing the wrong (shared, first) heading rather
    than its own.

    Falls back to the whole page (`page_blocks[:insertion_index]`) when no
    heading precedes the insertion point - a page with only one heading,
    which is what every page already was before nested TOCs existed, so
    that case is completely unaffected: the "scoped" text and the old
    whole-page text are the same text."""
    heading_start = 0
    for index in range(insertion_index - 1, -1, -1):
        if page_blocks[index].type is BlockType.HEADING:
            heading_start = index
            break
    return _page_text(page_blocks[heading_start:insertion_index])


class RepairReport(BaseModel):
    passes_run: int = 0
    repaired: list[dict] = Field(default_factory=list)
    skipped: list[dict] = Field(default_factory=list)
    failed: list[dict] = Field(default_factory=list)
    still_deficient: list[dict] = Field(default_factory=list)
    # Structural findings (overflow/overlap/orphan-page) from validating the
    # FINAL, already-reflowed document - see app.course.document.layout_validator.
    # Empty means the rendered output actually passed validation, not just
    # that the repair loop believes it did.
    validation_findings: dict[int, list[str]] = Field(default_factory=dict)


async def _plan_and_generate_one_page(
    *,
    page: Page,
    document: CourseDocument,
    template: CourseTemplate,
    images: ImageService,
    ai: AIClient,
    chapter_title: str,
    section_title: str,
    key_concept: str,
    job_id: str,
) -> tuple[Page, Block | None, dict | None]:
    """The expensive, network-bound work for ONE deficient page - planning
    (one AI call) and, if a visual is genuinely called for, generating it
    (the same ImageService path every other visual in this codebase goes
    through). Returns `(page, new_block_or_None, failure_reason_or_None)`
    and never mutates `document`/`report` itself - every caller runs a
    batch of these concurrently (see `audit_and_repair_visuals`) and
    applies the results (inserting blocks, appending to the report)
    sequentially afterward, in fixed page order, so there is nothing here
    that needs a lock: each task only ever touches its OWN page's
    not-yet-inserted candidate block, never another task's.
    """
    insertion_index = _insertion_index(page.blocks)
    # Scoped to the one heading the new visual will actually land under -
    # see _heading_scoped_text's own docstring for the real, confirmed bug
    # (mismatched/duplicate captions on a multi-heading page) this avoids.
    scoped_text = _heading_scoped_text(page.blocks, insertion_index)[:4000]
    try:
        plan = await ai.structured(
            schema=PageVisualPlan,
            system=REPAIR_PLANNER_SYSTEM,
            user=(
                f"COURSE TITLE: {document.course_title}\n\nPAGE {page.page_number} TEXT:\n"
                f"{scoped_text}"
            ),
            model=images.settings.diagram_model,
            purpose=f"visual_repair:{document.document_id}:p{page.page_number}",
            phase="image",
        )
    except Exception as exc:  # noqa: BLE001 - one page's planning failure must not abort the pass
        log.warning("Visual repair planning failed for page %s: %s", page.page_number, exc)
        return page, None, {"page": page.page_number, "reason": f"planning failed: {exc}", "outcome": "failed"}

    if not plan.needs_visual or not (plan.prompt.strip() or plan.purpose.strip()):
        return page, None, {
            "page": page.page_number,
            "reason": plan.reason_if_not or "no relevant visual for this page's content",
            "outcome": "skipped",
        }

    reference = page.blocks[-1]
    new_block = _build_repair_block(plan, template, reference)
    ok = await images.generate_for_block(
        course_id=document.course_id,
        block=new_block,
        template=template,
        course_title=document.course_title,
        chapter_title=chapter_title,
        section_title=section_title,
        key_concept=key_concept,
        # The same heading-scoped text already fetched above for the
        # planner itself - more directly relevant for a repair-inserted
        # visual than `chapter_section_context`'s section-wide lookup
        # (that reference block may be mid-section; this heading's own
        # text is exactly what the new visual is meant to illustrate).
        # Same source-grounding verification path every other visual goes
        # through (see ImageService.generate_for_block's own
        # `source_excerpt` param).
        source_excerpt=scoped_text,
    )
    if not ok:
        return page, None, {
            "page": page.page_number,
            "reason": new_block.content.get("error") or "visual generation failed",
            "outcome": "failed",
        }
    if job_id:
        # Marks this freshly-generated-and-validated-at-generation-time
        # visual so VisualReviewService.review_document (run right after
        # this, in the SAME job) can skip re-spending a vision call on it -
        # the exact same contract ImageService.generate_missing's own
        # `worker()` already keeps for the main image batch. A real,
        # confirmed gap this closes: a repair-inserted visual calls
        # `images.generate_for_block` directly (bypassing
        # `generate_missing`'s wrapper, the only place this marker used to
        # be set), so every repair-inserted visual always got a redundant
        # full re-check regardless of how fresh it genuinely was.
        new_block.content["_qa_job_id"] = job_id
    return page, new_block, None


async def audit_and_repair_visuals(
    document: CourseDocument,
    template: CourseTemplate,
    *,
    images: ImageService,
    ai: AIClient,
    max_passes: int = MAX_REPAIR_PASSES,
    job_id: str = "",
    on_progress: Callable[[int, int], Awaitable[None]] | None = None,
) -> RepairReport:
    """Audits every content page, plans and generates a relevant visual for
    each deficient one, inserts it, and re-paginates - bounded to
    `max_passes` full passes (inserting a visual can shift page boundaries,
    which can occasionally leave a *different* page thin, so more than one
    pass is worth attempting, but never unboundedly - see the module
    docstring). Mutates `document` in place; does not save it.

    The planning+generation work for every deficient page in ONE pass runs
    CONCURRENTLY, bounded by `get_limiter("visual_repair", ...)` - the same
    pattern `ImageService.generate_missing` and `VisualReviewService.
    review_document` already use. A real, confirmed cost this fixes: this
    loop used to plan and generate one deficient page at a time, each a
    full AI-planning-call-plus-image-generation round trip, with no
    concurrency at all. Safe to parallelize WITHIN a pass because every
    page's own candidate visual is independent - no page reads another
    page's plan or generated block, and `context_map` (read-only during
    the pass) is computed once, before any page's work starts. Applying
    the RESULTS (inserting a block, appending to `report`) still happens
    sequentially afterward, in fixed page order, so the report's own
    ordering and the `attempted_anchor_ids` bookkeeping stay exactly as
    deterministic as a fully sequential pass would have produced.
    `reflow_document` - the one step that genuinely can't run per-page,
    since it repositions the WHOLE document - still runs once at the end
    of each pass, after every page's insertion for that pass has already
    been applied, unchanged from before.

    A subtlety worth being explicit about: a page whose existing text
    already nearly fills it can't gain a substantial visual and KEEP it on
    that same page - pagination will push the new (tall) visual, and
    whatever text immediately precedes it, onto a fresh page instead (the
    same keep-together rule that already stops a visual from being
    stranded without its lead-in - see flow_blocks). That's the correct,
    intended pagination outcome, not a bug to route around by cramming an
    oversized visual into too little room - but it does mean the ORIGINAL
    page can still measure as deficient after the repair, even though a
    real, relevant visual was generated for it. `_anchor_ids` tracks which
    page (by its own last block's id, before reflow moves anything) has
    already had a repair attempt, so a page in that situation is reported
    once as `still_deficient` with the real reason, never retried into a
    second, redundant visual stacking up wherever the first one landed.

    `on_progress`, when given, fires once per deficient page attempted,
    `(done, total)` scoped to the CURRENT pass (a second pass, when one
    runs, starts its own fresh `1/N` - multi-pass repairs are rare and
    bounded, and resetting per pass is simpler and no less honest than a
    running total that would otherwise jump when a later pass discovers
    more deficient pages)."""
    report = RepairReport()
    attempted_anchor_ids: set[str] = set()

    with metrics_phase("visual_repair"):
        limiter = get_limiter("visual_repair", images.settings.concurrency_for("visual_repair"))

        for pass_number in range(1, max_passes + 1):
            report.passes_run = pass_number
            content_pages = [p for p in document.pages if p.kind == "content" and p.blocks]
            deficient = [
                p for p in content_pages
                if page_needs_visual(p.blocks) and p.blocks[-1].id not in attempted_anchor_ids
            ]
            if not deficient:
                break

            # Computed once per pass (not once per page) over the document's
            # CURRENT structure - reflow_document at the end of the previous
            # pass can move blocks between pages/chapters, so this must be
            # recomputed every pass, never cached across the whole repair run.
            # Reuses the exact same production mechanism generate_missing()
            # already uses (see image_service.py) - never a second,
            # independent context-resolution implementation. Read-only for
            # the rest of this pass, so concurrent pages sharing it is safe.
            context_map = chapter_section_context(document)
            fractions_before = {page.page_number: page_visual_fraction(page.blocks) for page in deficient}
            for page in deficient:
                attempted_anchor_ids.add(page.blocks[-1].id)
            pass_total = len(deficient)
            done_in_pass = 0

            async def _run_one(page: Page) -> tuple[Page, Block | None, dict | None]:
                nonlocal done_in_pass
                reference = page.blocks[-1]
                chapter_title, section_title, key_concept, _ = context_map.get(
                    reference.id, ("", "", "", "")
                )
                async with limiter.slot():
                    result = await _plan_and_generate_one_page(
                        page=page, document=document, template=template, images=images, ai=ai,
                        chapter_title=chapter_title, section_title=section_title, key_concept=key_concept,
                        job_id=job_id,
                    )
                done_in_pass += 1
                if on_progress is not None:
                    await on_progress(done_in_pass, pass_total)
                return result

            results = await asyncio.gather(*(_run_one(page) for page in deficient))

            any_inserted = False
            for page, new_block, outcome in results:
                if new_block is not None:
                    page.blocks.insert(_insertion_index(page.blocks), new_block)
                    any_inserted = True
                    report.repaired.append({
                        "page": page.page_number,
                        "block_id": new_block.id,
                        "kind": new_block.content.get("kind"),
                        "fraction_before": round(fractions_before[page.page_number], 2),
                    })
                elif outcome is not None:
                    bucket = report.skipped if outcome["outcome"] == "skipped" else report.failed
                    bucket.append({"page": outcome["page"], "reason": outcome["reason"]})

            if not any_inserted:
                break
            reflow_document(document, template)

    # Final accounting: anything still deficient after the bounded passes is
    # reported explicitly, never silently accepted as done (the brief's own
    # requirement - a page repair either worked or is named as not having).
    for page in document.pages:
        if page.kind == "content" and page.blocks and page_needs_visual(page.blocks):
            report.still_deficient.append({
                "page": page.page_number,
                "fraction": round(page_visual_fraction(page.blocks), 2),
            })

    # Never call a page "repaired" on faith - validate what will actually be
    # rendered. A page inserted into `report.repaired` earlier can still end
    # up here if reflow pushed its content somewhere that overflows or
    # overlaps; this is the honest, final word on that.
    report.validation_findings = validate_document(document)
    if report.validation_findings:
        log.warning(
            "Visual repair for %s left %s page(s) failing layout validation: %s",
            document.document_id,
            len(report.validation_findings),
            report.validation_findings,
        )

    return report


class RetryReport(BaseModel):
    retried: list[dict] = Field(default_factory=list)
    still_failed: list[dict] = Field(default_factory=list)


# Real, confirmed production case: a client-reviewed course shipped the
# compact "Visual unavailable" strip (see `image_generation_failed`'s own
# docstring on `layout.py`) on a learner-facing page. Reading the actual
# generation logs for that failure traced it to a transient Azure OpenAI
# rate-limit (429) - the exact same recurring rate-limit condition this
# session diagnosed earlier for slow course generation, here hitting an
# image request specifically, which `ImageService._draw`'s own bounded,
# built-in retry (see that method) already absorbs for MOST calls but can
# still exhaust on an unlucky one. Nothing in the pipeline ever got a
# SECOND chance at a block that failed this way; once `error` was set, it
# shipped to the final document exactly as it stood after the first
# attempt. This is that second chance: one bounded retry, run once per
# generation job, right where `audit_and_repair_visuals` already runs
# (after every originally-planned visual has had its first attempt, so a
# transient failure has had time to clear) - never a new, parallel retry
# mechanism, the identical `images.generate_for_block` call every other
# visual in this pipeline goes through, which naturally succeeds this time
# for a genuinely transient failure and leaves a genuinely permanent one
# (a hard content-safety rejection even the safety-fallback prompt
# couldn't clear) exactly as it was - still reported, never hidden.
MAX_RETRY_FAILED_VISUAL_PASSES = 1


async def retry_failed_visuals(
    document: CourseDocument,
    template: CourseTemplate,
    *,
    images: ImageService,
    job_id: str = "",
) -> RetryReport:
    """One bounded extra attempt at every block that `image_generation_
    failed` - see this function's own module-level comment just above for
    why. Mutates `document` in place (re-paginating if anything changed);
    does not save it - same contract as `audit_and_repair_visuals`."""
    report = RetryReport()
    failed_blocks = [
        block for _page, block in document.iter_blocks() if image_generation_failed(block)
    ]
    if not failed_blocks:
        return report

    context_map = chapter_section_context(document)
    limiter = get_limiter("visual_retry", images.settings.concurrency_for("visual_repair"))

    async def _retry_one(block: Block) -> tuple[Block, bool]:
        chapter_title, section_title, key_concept, source_excerpt = context_map.get(
            block.id, ("", "", "", "")
        )
        async with limiter.slot():
            ok = await images.generate_for_block(
                course_id=document.course_id,
                block=block,
                template=template,
                course_title=document.course_title,
                chapter_title=chapter_title,
                section_title=section_title,
                key_concept=key_concept,
                source_excerpt=source_excerpt,
            )
        if job_id:
            # Same freshly-generated-and-validated marker `_plan_and_
            # generate_one_page` sets above, for the identical reason:
            # VisualReviewService.review_document runs right after this, in
            # the same job, and must not spend a redundant vision call on a
            # visual this pass only just produced.
            block.content["_qa_job_id"] = job_id
        return block, ok

    results = await asyncio.gather(*(_retry_one(block) for block in failed_blocks))

    any_recovered = False
    for block, ok in results:
        if ok:
            any_recovered = True
            report.retried.append({"block_id": block.id, "kind": block.content.get("kind")})
        else:
            report.still_failed.append({
                "block_id": block.id,
                "reason": block.content.get("error") or "visual generation failed",
            })

    if any_recovered:
        # A recovered block's real height is almost always far larger than
        # the 36pt `MISSING_IMAGE_BOX_HEIGHT` strip it previously occupied -
        # re-paginating is required, not optional, the same reason `audit_
        # and_repair_visuals`'s own caller re-checks `image_generation_
        # failed` before reflowing (see course_service.py's own comment
        # there).
        reflow_document(document, template)

    return report
