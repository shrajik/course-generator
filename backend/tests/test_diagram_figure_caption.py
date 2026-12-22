"""app.services.diagram_service._with_figure_caption - a deliberate no-op.

This used to prefix a ring/wheel diagram's own title with "Fig. {chapter
number}: ". A real, confirmed client complaint on a live-generated course:
three DIFFERENT ring/wheel diagrams in the same chapter all showed the
identical "Fig. 1: ..." banner, conflicting with the actual, correct,
auto-incrementing caption app.course.document.figure_numbering already
draws below each image ("Figure 1.3", "Figure 1.10", ...). The function is
kept (rather than deleted along with its call sites) purely so those call
sites need no change; it must never mutate or re-prefix the title again.
"""

from __future__ import annotations

from app.schemas.blocks import BlockType
from app.schemas.diagram import DiagramNode, DiagramSpec
from app.schemas.document import Block, BlockMeta
from app.services.diagram_service import _with_figure_caption


def _block(chapter_number: int) -> Block:
    return Block(type=BlockType.IMAGE, content={}, meta=BlockMeta(chapter_number=chapter_number))


def _spec(kind: str, title: str) -> DiagramSpec:
    return DiagramSpec(kind=kind, title=title, nodes=[DiagramNode(id="a", label="x")])


def test_never_prefixes_a_ring_kind_title_with_a_figure_number():
    out = _with_figure_caption(_spec("flow_chart", "A procedure"), _block(3))
    assert out.title == "A procedure"


def test_leaves_an_already_prefixed_title_untouched():
    """An old, already-generated course's stored spec may still carry the
    prefix this function used to add - must not be touched further."""
    out = _with_figure_caption(_spec("flow_chart", "Fig. 3: A procedure"), _block(3))
    assert out.title == "Fig. 3: A procedure"


def test_leaves_the_title_unchanged_when_chapter_number_is_unknown():
    out = _with_figure_caption(_spec("flow_chart", "No chapter"), _block(0))
    assert out.title == "No chapter"


def test_leaves_the_title_unchanged_for_a_kind_the_ring_wheel_rendering_does_not_cover():
    out = _with_figure_caption(_spec("hierarchy", "A tree"), _block(5))
    assert out.title == "A tree"


def test_a_blank_title_stays_blank():
    out = _with_figure_caption(_spec("concept_map", ""), _block(2))
    assert out.title == ""


def test_covers_every_ring_or_wheel_kind_without_prefixing_any_of_them():
    for kind in ("flow_chart", "process", "cycle", "concept_map", "conceptual"):
        out = _with_figure_caption(_spec(kind, "Title"), _block(1))
        assert out.title == "Title", kind


def test_two_diagrams_in_the_same_chapter_no_longer_collide_on_the_same_figure_label():
    """The actual, confirmed client complaint: 'Fig. 1' restarting on
    several different diagrams in the same chapter despite each one also
    carrying a different, correctly-incrementing "Figure N.M" caption
    drawn elsewhere (app.course.document.figure_numbering) - this function
    must never be the source of that collision again."""
    first = _with_figure_caption(_spec("flow_chart", "IAM decision flow"), _block(1))
    second = _with_figure_caption(_spec("cycle", "AWS identity lifecycle"), _block(1))
    assert first.title == "IAM decision flow"
    assert second.title == "AWS identity lifecycle"
    assert first.title != second.title
