"""Second-chance repair for a withheld diagram/flow-chart/SmartArt block.

Generation-time QA (`app.services.diagram_service._withhold_structured_
diagram`) already refuses to ship a diagram whose structure, content or
render quality failed a check - a deliberate "never ship something wrong"
policy, and correct: a wrong diagram actively misleads a learner, which is
worse than a gap. Until now that decision was also final - the block's own
one internal corrective retry (see `DiagramService.generate_for_block`'s
own combined-retry block) already ran and still failed, so the block was
left with `path=None`, visible to a human reviewer only as a blocker
finding. In production this meant a permanently blank gap in the finished
course wherever that happened, with nothing in the pipeline ever
attempting to actually fix it.

This module is that fix: a bounded, course-level SECOND pass, run once
normal generation has fully finished, over every block still withheld.
Each gets ONE more regeneration attempt through the exact same
`DiagramService.generate_for_block` pipeline every other diagram already
goes through - never a separate/parallel generation path - but this time
explicitly told WHY the earlier attempt was rejected (`repair_feedback`,
built from the block's own `visual_qa_findings`) and primed with whatever
partial spec already exists (`content["spec"]`, already fed back
automatically as correction context - see that method's own comments).
This is a genuine correction attempt, never a blind repeat of the same
mistake, and it goes through every QA layer (structural, content, render)
a fresh diagram would, so a repaired diagram is held to the exact same bar
as any other.

Bounded (`MAX_REPAIR_DIAGRAMS`) for the same reason every other course-
level pass in this codebase is (`diagram_diversity.balance_diagram_kinds`,
`visual_repair.MAX_REPAIR_PASSES`): an unbounded retry storm over a course
with many genuinely withheld blocks is its own cost/latency risk. A block
still withheld after this one extra attempt stays withheld and is reported
by name/reason in the returned warnings list, exactly like every other
`blocker`/`independently_verified` finding this codebase already surfaces
for human review - this module only gives the original withhold decision a
real second chance, never a license to force something wrong through just
to avoid a blank space."""

from __future__ import annotations

from app.core.logging import get_logger
from app.schemas.document import Block, CourseDocument
from app.schemas.template import CourseTemplate
from app.services.image_service import ImageService, chapter_section_context

log = get_logger(__name__)

# Same order-of-magnitude bound as diagram_diversity.balance_diagram_kinds's
# own _MAX_REASSIGNMENTS - a genuinely withheld diagram is already rare (it
# survived one internal corrective retry and still failed), so a course
# needing more than this many repairs in one run has a deeper problem this
# single extra pass isn't meant to paper over; the rest stay withheld and
# reported, same as before this module existed.
MAX_REPAIR_DIAGRAMS = 6


def _withheld_diagram_blocks(document: CourseDocument) -> list[Block]:
    """Every diagram/flow-chart/SmartArt block (`content["kind"] ==
    "diagram"` - smart_art, flow_chart, process and every other structured
    kind in app.schemas.diagram.DIAGRAM_KINDS all share this one content
    `kind`) currently withheld after a failed quality check - never a
    raster illustration or concept_experience block, which have their own
    separate withholding/repair concerns this module deliberately leaves
    alone."""
    return [
        block
        for _, block in document.iter_blocks()
        if block.content.get("kind") == "diagram"
        and not block.content.get("path")
        and block.content.get("omitted_after_qa_failure")
    ]


def _repair_feedback(block: Block) -> str:
    """Builds the exact reason text to hand back to the model, from this
    block's own `visual_qa_findings` (see `quality_framework.
    visual_qa_finding_entries` - each entry's `detail` is already the
    specific, human-readable reason a particular check failed, not a
    generic label). Deduplicated and joined, never silently dropped -
    whatever specific defect caused the withholding is exactly what the
    repair attempt needs to see to avoid repeating it."""
    details: list[str] = []
    for finding in block.content.get("visual_qa_findings") or []:
        detail = str(finding.get("detail") or "").strip()
        if detail and detail not in details:
            details.append(detail)
    reason = " ".join(details) or "The previous attempt did not meet this course's quality requirements."
    return (
        "A previous attempt at this exact diagram was rejected during quality review for this "
        f"specific reason: {reason} Produce a genuinely corrected diagram that fixes this problem - "
        "do not simply repeat the same approach that was just rejected."
    )


async def repair_withheld_diagrams(
    document: CourseDocument,
    template: CourseTemplate,
    *,
    images: ImageService,
    course_title: str,
    cited_source_titles_by_chapter: dict[str, list[str]] | None = None,
) -> list[str]:
    """Bounded second-chance regeneration for every diagram/flow-chart/
    SmartArt block still withheld after normal generation - see this
    module's own docstring. Mutates `document` in place; does not save or
    reflow it (same "caller owns persistence" contract `visual_repair.
    audit_and_repair_visuals` already keeps) - the caller should reflow
    afterwards if anything here could have changed a block's size.

    `images` is the course's own already-constructed `ImageService`
    (its `.diagrams` is the real `DiagramService`, already wired to this
    course's storage/settings - see `ImageService.__init__`), never a
    freshly-constructed one, so a repaired diagram's rendered asset is
    saved through the exact same storage this course's every other image
    already uses.

    Returns one human-readable warning per block STILL withheld after this
    pass (empty when nothing needed repairing, or everything was
    successfully fixed) - the same "report what couldn't be fixed, by
    name and reason" contract `visual_repair`'s own `RepairReport` keeps,
    just as a plain warnings list since `CourseService._finalise` already
    collects every other advisory pass's warnings that same way (see
    `balance_diagram_kinds`'s own call site)."""
    targets = _withheld_diagram_blocks(document)[:MAX_REPAIR_DIAGRAMS]
    if not targets:
        return []

    context_map = chapter_section_context(document)
    titles_by_chapter = cited_source_titles_by_chapter or {}
    warnings: list[str] = []
    for block in targets:
        _, _, _, source_excerpt = context_map.get(block.id, ("", "", "", ""))
        cited_source_titles = titles_by_chapter.get(block.meta.chapter_id or "", [])
        feedback = _repair_feedback(block)
        try:
            await images.diagrams.generate_for_block(
                course_id=document.course_id,
                block=block,
                template=template,
                course_title=course_title,
                source_excerpt=source_excerpt,
                cited_source_titles=cited_source_titles,
                repair_feedback=feedback,
            )
        except Exception as exc:  # noqa: BLE001 - one block's repair failing must never block the rest
            log.warning("Diagram repair attempt failed for %s: %s", block.id, exc)
            continue
        if block.content.get("omitted_after_qa_failure"):
            warnings.append(
                f"Diagram repair: block {block.id} is still withheld after a corrective "
                "regeneration attempt and needs manual review."
            )
        else:
            log.info("Diagram repair succeeded for %s", block.id)
    return warnings
