"""Assigns "Figure N" / "Figure C.N" labels to real visual blocks (AI
illustrations, diagrams, flow charts, SmartArt, concept-experience visuals),
computed fresh on every `DocumentService.load()` call - never persisted as
the source of truth - so an edit or reorder can never leave a stale number
behind.

Scoped per chapter when the course has chapters (e.g. "Figure 2.3"), flat
otherwise ("Figure 3") - matching how a real textbook numbers its figures.
A TOC thumbnail, a purely decorative accent image, a small section_intro
illustration a paragraph floats beside (already captionless by design - see
`ImageContent.illustration_style`'s own docstring), and a block with no
actual asset yet (not generated, or omitted after a QA failure) never get a
number.
"""

from __future__ import annotations

from app.schemas.blocks import BlockType
from app.schemas.document import Block, CourseDocument

_NON_FIGURE_KINDS = {"toc"}


def _is_countable_figure(block: Block) -> bool:
    if block.type is not BlockType.IMAGE:
        return False
    content = block.content
    if content.get("decorative"):
        return False
    if (content.get("illustration_style") or "") == "section_intro":
        return False
    if (content.get("kind") or "illustration") in _NON_FIGURE_KINDS:
        return False
    # illustration / diagram / concept_experience: only once an asset
    # actually exists - a not-yet-generated or omitted-after-QA-failure
    # block renders no picture at all, so it earns no figure number either.
    return bool(content.get("path"))


def assign_figure_numbers(document: CourseDocument) -> None:
    """Walk the document in reading order, stamping every countable figure's
    `block.meta.figure_number` and resetting every other block's to `None`
    first, so a figure removed or edited since the last load never keeps a
    stale number. Cover/TOC pages hold no numbered figures."""
    counters: dict[int | None, int] = {}
    for page, block in document.iter_blocks():
        if page.kind != "content" or not _is_countable_figure(block):
            block.meta.figure_number = None
            continue
        chapter_number = block.meta.chapter_number
        counters[chapter_number] = counters.get(chapter_number, 0) + 1
        sequence = counters[chapter_number]
        block.meta.figure_number = (
            f"{chapter_number}.{sequence}" if chapter_number is not None else str(sequence)
        )
