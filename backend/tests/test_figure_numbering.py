"""assign_figure_numbers: every real generated visual (illustration, diagram,
flow chart/SmartArt, concept_experience) gets a sequential "Figure N" /
"Figure C.N" label, recomputed fresh so edits/reorders never leave a stale
number - never a TOC thumbnail, a decorative accent, a section_intro
illustration, or a block with no asset yet."""

from __future__ import annotations

from app.course.document.figure_numbering import assign_figure_numbers
from app.schemas.document import Block, CourseDocument, Page


def _image_block(**content_overrides) -> Block:
    content = {"kind": "illustration", "path": "images/a.png", "generated": True}
    content.update(content_overrides)
    return Block(type="image", content=content)


def _paragraph_block() -> Block:
    return Block(type="paragraph", content={"text": "Hello"})


def _document(pages: list[Page]) -> CourseDocument:
    return CourseDocument(
        document_id="doc_1", course_id="course_1", course_title="T", template_id="tpl_1", pages=pages
    )


def test_a_single_chapter_numbers_its_figures_sequentially_from_one():
    page = Page(page_number=1, kind="content", blocks=[_image_block(), _paragraph_block(), _image_block()])
    for block in page.blocks:
        block.meta.chapter_number = 1
    document = _document([page])

    assign_figure_numbers(document)

    numbers = [b.meta.figure_number for b in page.blocks if b.type == "image"]
    assert numbers == ["1.1", "1.2"]
    assert page.blocks[1].meta.figure_number is None  # paragraph, never a figure


def test_numbering_is_flat_when_the_document_has_no_chapter_numbers():
    page = Page(page_number=1, kind="content", blocks=[_image_block(), _image_block()])
    document = _document([page])

    assign_figure_numbers(document)

    assert [b.meta.figure_number for b in page.blocks] == ["1", "2"]


def test_each_chapter_restarts_its_own_counter():
    page1 = Page(page_number=1, kind="content", blocks=[_image_block(), _image_block()])
    for b in page1.blocks:
        b.meta.chapter_number = 1
    page2 = Page(page_number=2, kind="content", blocks=[_image_block()])
    page2.blocks[0].meta.chapter_number = 2
    document = _document([page1, page2])

    assign_figure_numbers(document)

    assert [b.meta.figure_number for b in page1.blocks] == ["1.1", "1.2"]
    assert page2.blocks[0].meta.figure_number == "2.1"


def test_a_toc_block_a_decorative_accent_and_a_section_intro_image_are_never_numbered():
    toc_block = _image_block(kind="toc")
    decorative = _image_block(decorative=True)
    section_intro = _image_block(illustration_style="section_intro")
    real_figure = _image_block()
    page = Page(page_number=1, kind="content", blocks=[toc_block, decorative, section_intro, real_figure])
    document = _document([page])

    assign_figure_numbers(document)

    assert toc_block.meta.figure_number is None
    assert decorative.meta.figure_number is None
    assert section_intro.meta.figure_number is None
    assert real_figure.meta.figure_number == "1"


def test_a_block_with_no_generated_asset_yet_is_not_numbered():
    not_generated = Block(type="image", content={"kind": "illustration"})
    page = Page(page_number=1, kind="content", blocks=[not_generated, _image_block()])
    document = _document([page])

    assign_figure_numbers(document)

    assert not_generated.meta.figure_number is None


def test_a_diagram_and_a_concept_experience_block_are_both_numbered_like_an_illustration():
    diagram = _image_block(kind="diagram", path="diagrams/flow.svg")
    concept = _image_block(kind="concept_experience", path="concept/x.html")
    page = Page(page_number=1, kind="content", blocks=[diagram, concept])
    document = _document([page])

    assign_figure_numbers(document)

    assert diagram.meta.figure_number == "1"
    assert concept.meta.figure_number == "2"


def test_cover_and_toc_pages_hold_no_numbered_figures_even_if_marked_as_a_real_image():
    cover_page = Page(page_number=1, kind="cover", blocks=[_image_block()])
    toc_page = Page(page_number=2, kind="toc", blocks=[_image_block()])
    content_page = Page(page_number=3, kind="content", blocks=[_image_block()])
    document = _document([cover_page, toc_page, content_page])

    assign_figure_numbers(document)

    assert cover_page.blocks[0].meta.figure_number is None
    assert toc_page.blocks[0].meta.figure_number is None
    assert content_page.blocks[0].meta.figure_number == "1"


def test_recomputing_clears_a_stale_number_from_a_block_that_is_no_longer_countable():
    block = _image_block()
    page = Page(page_number=1, kind="content", blocks=[block])
    document = _document([page])
    assign_figure_numbers(document)
    assert block.meta.figure_number == "1"

    block.content["decorative"] = True  # edited since the last load
    assign_figure_numbers(document)

    assert block.meta.figure_number is None
