"""Post-pagination visual audit and repair - see
app.course.document.visual_repair. Covers the pure decision logic directly
(page_needs_visual / insertion position) and the end-to-end repair flow
through DocumentService.repair_visual_coverage (mocked AI, real pagination).
"""

from __future__ import annotations

from app.course.document.visual_repair import (
    MIN_WORDS_TO_ILLUSTRATE,
    _insertion_index,
    _page_text,
    page_needs_visual,
)
from app.schemas.blocks import BlockType
from app.schemas.document import (
    Block,
    BlockMeta,
    CourseDocument,
    DocumentMeta,
    Page,
)


def _paragraph(words: int, *, text: str | None = None) -> Block:
    body = text or " ".join(["placeholder"] * words)
    return Block(type=BlockType.PARAGRAPH, content={"text": body})


def _heading(text: str) -> Block:
    return Block(type=BlockType.HEADING, content={"text": text, "level": 1})


def _image(*, kind: str = "illustration", width: int = 800, height: int = 300) -> Block:
    return Block(type=BlockType.IMAGE, content={"kind": kind, "path": "assets/x", "width": width, "height": height})


def _quiz() -> Block:
    return Block(type=BlockType.QUIZ, content={"questions": [{"question": "q?", "answer": "a"}]})


# ---------------------------------------------------------------------------
# page_needs_visual - the 8 cases the brief explicitly asks to cover
# ---------------------------------------------------------------------------


def test_a_text_only_page_needs_a_visual():
    page = [_heading("Topic"), _paragraph(120), _paragraph(80)]
    assert page_needs_visual(page)


def test_a_page_with_a_tiny_token_visual_still_needs_more():
    """A page whose only visual is small relative to its text still reads
    as visually thin - page_visual_fraction, not just "has an image"."""
    page = [_heading("Topic"), _paragraph(200), _paragraph(200), _image(height=40)]
    assert page_needs_visual(page)


def test_a_page_with_a_substantial_visual_does_not_need_one():
    page = [_heading("Topic"), _paragraph(80), _image(height=400)]
    assert not page_needs_visual(page)


def test_an_empty_page_does_not_need_a_visual():
    assert not page_needs_visual([])


def test_a_short_page_below_the_word_floor_does_not_need_a_visual():
    """Not enough real content to plan a genuinely relevant visual for -
    forcing one here would be exactly the "irrelevant filler image" the
    brief says never to insert."""
    words = MIN_WORDS_TO_ILLUSTRATE - 10
    page = [_heading("Topic"), _paragraph(words)]
    assert not page_needs_visual(page)


def test_a_pure_quiz_page_never_needs_a_visual_however_long():
    page = [_heading("Check your understanding"), _quiz(), _quiz(), _quiz()]
    assert not page_needs_visual(page)


def test_a_pure_summary_page_never_needs_a_visual():
    page = [
        Block(
            type=BlockType.SUMMARY,
            content={"key_takeaways": ["a" * 20] * 10, "next_steps": ["b" * 20] * 5},
        )
    ]
    assert not page_needs_visual(page)


def test_page_needs_visual_works_the_same_for_any_subject():
    """The decision is entirely about word count and visual fraction, never
    about topic/subject - the same function must fire identically for a
    technical page and a humanities page with the same shape."""
    technical = [_heading("Binary Search Trees"), _paragraph(150, text="binary tree node left right " * 30)]
    history = [_heading("The French Revolution"), _paragraph(150, text="revolution monarchy liberty " * 30)]
    assert page_needs_visual(technical)
    assert page_needs_visual(history)


# ---------------------------------------------------------------------------
# insertion position
# ---------------------------------------------------------------------------


def test_insertion_index_lands_right_after_the_last_textual_block():
    heading = _heading("Topic")
    p1 = _paragraph(50)
    p2 = _paragraph(50)
    quiz = _quiz()
    page = [heading, p1, p2, quiz]
    assert _insertion_index(page) == 3  # after p2, before the quiz


def test_insertion_index_falls_back_to_the_end_with_no_textual_block():
    page = [_heading("Topic"), _quiz()]
    assert _insertion_index(page) == 2


def test_page_text_only_includes_heading_and_textual_blocks():
    page = [_heading("My Heading"), _paragraph(5, text="body text here"), _quiz()]
    text = _page_text(page)
    assert "My Heading" in text
    assert "body text here" in text
    assert "questions" not in text.lower()


# ---------------------------------------------------------------------------
# _heading_scoped_text - real, confirmed bug: a page with more than one
# heading (routine with nested TOCs - Section/Subsection/Topic headings a
# few short paragraphs apart) used to hand the planner the WHOLE page's text,
# so its one caption/purpose described whichever heading read as the page's
# overall topic (almost always the first), never necessarily the heading the
# new visual actually lands next to.
# ---------------------------------------------------------------------------


def test_heading_scoped_text_uses_the_nearest_preceding_heading_not_the_page_first():
    from app.course.document.visual_repair import _heading_scoped_text

    page = [
        _heading("Section A"),
        _paragraph(20, text="section a body text"),
        _heading("Subsection A.1"),
        _paragraph(20, text="subsection a1 body text"),
    ]
    insertion_index = _insertion_index(page)  # right after the last paragraph

    scoped = _heading_scoped_text(page, insertion_index)

    assert "Subsection A.1" in scoped
    assert "subsection a1 body text" in scoped
    assert "Section A" not in scoped  # the earlier, unrelated heading must not leak in
    assert "section a body text" not in scoped


def test_heading_scoped_text_falls_back_to_the_whole_page_with_only_one_heading():
    """A page with exactly one heading - every page before nested TOCs
    existed - must be completely unaffected: the scoped text and the old
    whole-page text are the same text."""
    from app.course.document.visual_repair import _heading_scoped_text

    page = [_heading("Topic"), _paragraph(20, text="topic body text")]
    insertion_index = _insertion_index(page)

    scoped = _heading_scoped_text(page, insertion_index)

    assert scoped == _page_text(page)


def test_heading_scoped_text_falls_back_to_the_page_start_with_no_heading_at_all():
    from app.course.document.visual_repair import _heading_scoped_text

    page = [_paragraph(20, text="orphan body text with no heading")]
    insertion_index = _insertion_index(page)

    scoped = _heading_scoped_text(page, insertion_index)

    assert "orphan body text with no heading" in scoped


# ---------------------------------------------------------------------------
# end-to-end through DocumentService (mocked AI, real pagination/reflow)
# ---------------------------------------------------------------------------


async def _seeded_thin_document(service, documents, technical_input):
    """A page just over the word floor but with plenty of spare room -
    small enough that a generated visual fits alongside it on the SAME
    page, so a successful repair should leave nothing still deficient.
    (A page whose existing text already fills most of the page is a
    different scenario - it can't gain a full-size visual without
    overflowing to a new page, which is normal pagination, not a repair
    failure; that's not what this test is checking.)"""
    record = await service.create_course(technical_input, run_planner=False)
    blocks = [
        Block(id="heading", type=BlockType.HEADING, content={"text": "Iterators", "level": 1}),
        Block(
            id="para1", type=BlockType.PARAGRAPH,
            content={"text": " ".join(["iterator protocol next stopiteration"] * 16)},
            meta=BlockMeta(chapter_id="ch1", chapter_number=1),
        ),
    ]
    document = CourseDocument(
        document_id=record.document_id,
        course_id=record.course_id,
        course_title=technical_input.course_title,
        template_id="technical_v1",
        meta=DocumentMeta(),
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=blocks)],
    )
    saved = await documents.save(record.document_id, document)
    return record, saved


async def test_repair_visual_coverage_inserts_a_visual_into_a_thin_page(service, documents, technical_input):
    record, document = await _seeded_thin_document(service, documents, technical_input)
    assert len(document.pages[0].blocks) == 2  # heading + paragraph, no visual yet

    response = await documents.repair_visual_coverage(record.document_id)

    assert len(response.repaired) == 1
    assert response.repaired[0]["page"] == 1
    assert response.still_deficient == []

    updated = await documents.load(record.document_id)
    image_blocks = [b for p in updated.pages for b in p.blocks if b.type is BlockType.IMAGE]
    assert len(image_blocks) == 1
    assert image_blocks[0].content.get("path")  # actually generated, not just planned
    assert image_blocks[0].meta.origin == "inserted"
    assert image_blocks[0].meta.chapter_id == "ch1"  # inherited from the page's own blocks


async def _seeded_thin_document_with_two_headings(service, documents, technical_input):
    """One page carrying TWO headings (routine for a template's own
    adjacent sections, and now routine with nested TOCs too - Section/
    Subsection/Topic headings a few short paragraphs apart) - enough real
    text under each that the page as a whole is still deficient, and the
    insertion point (right after the last paragraph) sits right after the
    SECOND heading, not the first."""
    record = await service.create_course(technical_input, run_planner=False)
    blocks = [
        Block(id="heading_a", type=BlockType.HEADING, content={"text": "Section A", "level": 2}),
        Block(
            id="para_a", type=BlockType.PARAGRAPH,
            content={"text": " ".join(["alpha protocol overview text"] * 10)},
            meta=BlockMeta(chapter_id="ch1", chapter_number=1),
        ),
        Block(id="heading_b", type=BlockType.HEADING, content={"text": "Subsection A.1", "level": 3}),
        Block(
            id="para_b", type=BlockType.PARAGRAPH,
            content={"text": " ".join(["iterator protocol next stopiteration"] * 16)},
            meta=BlockMeta(chapter_id="ch1", chapter_number=1),
        ),
    ]
    document = CourseDocument(
        document_id=record.document_id,
        course_id=record.course_id,
        course_title=technical_input.course_title,
        template_id="technical_v1",
        meta=DocumentMeta(),
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=blocks)],
    )
    saved = await documents.save(record.document_id, document)
    return record, saved


async def test_repair_visual_coverage_captions_the_pages_last_heading_not_its_first(
    service, documents, technical_input
):
    """Real, confirmed bug: a page with more than one heading used to get
    its repaired visual's purpose/prompt/caption derived from the page's
    FIRST heading (`_page_text` concatenated every heading on the page
    together into one blob), even though the visual lands right after the
    page's LAST, most specific heading. Fixed by scoping the planner's
    text to the one heading-delimited section the visual actually lands
    in - see `_heading_scoped_text`."""
    record, document = await _seeded_thin_document_with_two_headings(service, documents, technical_input)

    response = await documents.repair_visual_coverage(record.document_id)

    assert len(response.repaired) == 1
    updated = await documents.load(record.document_id)
    image_blocks = [b for p in updated.pages for b in p.blocks if b.type is BlockType.IMAGE]
    assert len(image_blocks) == 1
    caption = str(image_blocks[0].content.get("caption", ""))
    assert "Subsection A.1" in caption
    assert "Section A" not in caption  # the earlier, unrelated heading must not leak in


async def test_repair_visual_coverage_is_a_no_op_on_an_already_balanced_document(
    service, documents, technical_input
):
    record = await service.create_course(technical_input, run_planner=False)
    blocks = [
        Block(id="heading", type=BlockType.HEADING, content={"text": "Iterators", "level": 1}),
        Block(id="para1", type=BlockType.PARAGRAPH, content={"text": "short intro"}),
        Block(
            id="image1", type=BlockType.IMAGE,
            content={"kind": "illustration", "path": "assets/existing.png", "width": 800, "height": 500},
        ),
    ]
    document = CourseDocument(
        document_id=record.document_id,
        course_id=record.course_id,
        course_title=technical_input.course_title,
        template_id="technical_v1",
        meta=DocumentMeta(),
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=blocks)],
    )
    await documents.save(record.document_id, document)

    response = await documents.repair_visual_coverage(record.document_id)

    assert response.repaired == []
    assert response.still_deficient == []
    updated = await documents.load(record.document_id)
    assert len(updated.pages[0].blocks) == 3  # untouched


async def test_repair_visual_coverage_reports_a_failed_generation_not_silently(
    service, documents, technical_input, monkeypatch
):
    record, document = await _seeded_thin_document(service, documents, technical_input)

    async def fake_generate_for_block(self, **kwargs):
        return False  # every generation attempt fails

    from app.services.image_service import ImageService

    monkeypatch.setattr(ImageService, "generate_for_block", fake_generate_for_block)

    response = await documents.repair_visual_coverage(record.document_id)

    assert response.repaired == []
    assert len(response.failed) >= 1
    assert response.failed[0]["page"] == 1
    assert len(response.still_deficient) == 1  # never silently marked as fixed


# ---------------------------------------------------------------------------
# Context propagation (chapter_title/section_title/key_concept) - a real,
# confirmed gap: this call site used to pass only course_title, so a repair-
# inserted visual got course-level context only, unlike every visual
# generated through the normal generate_missing() path. Fixed by reusing
# image_service.chapter_section_context - the same production mechanism,
# never a second implementation.
# ---------------------------------------------------------------------------


async def _seeded_thin_document_with_rich_context(service, documents, technical_input):
    """Same shape as `_seeded_thin_document`, plus a section-level heading
    and a `learning_objectives` block - enough structure for
    chapter_section_context to resolve all three fields to something
    non-empty, so a propagation test can actually prove something."""
    record = await service.create_course(technical_input, run_planner=False)
    blocks = [
        Block(id="heading", type=BlockType.HEADING, content={"text": "Newton's Laws of Motion", "level": 1}),
        Block(id="subheading", type=BlockType.HEADING, content={"text": "Newton's Second Law", "level": 2}),
        Block(
            id="objectives", type=BlockType.LEARNING_OBJECTIVES,
            content={"items": ["Explain how force relates to acceleration for a fixed mass"]},
        ),
        Block(
            id="para1", type=BlockType.PARAGRAPH,
            content={"text": " ".join(["force mass acceleration newton second law"] * 16)},
            meta=BlockMeta(chapter_id="ch1", chapter_number=1),
        ),
    ]
    document = CourseDocument(
        document_id=record.document_id,
        course_id=record.course_id,
        course_title=technical_input.course_title,
        template_id="technical_v1",
        meta=DocumentMeta(),
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=blocks)],
    )
    saved = await documents.save(record.document_id, document)
    return record, saved


async def test_repair_visual_coverage_forwards_chapter_section_and_key_concept(
    service, documents, technical_input, monkeypatch
):
    record, document = await _seeded_thin_document_with_rich_context(service, documents, technical_input)

    captured: dict = {}

    async def fake_generate_for_block(self, **kwargs):
        captured.update(kwargs)
        block = kwargs["block"]
        block.content = merge_content(
            block.type, block.content, {"path": "assets/fake.png", "width": 800, "height": 300}
        )
        return True

    from app.schemas.blocks import merge_content
    from app.services.image_service import ImageService

    monkeypatch.setattr(ImageService, "generate_for_block", fake_generate_for_block)

    response = await documents.repair_visual_coverage(record.document_id)

    assert len(response.repaired) == 1  # the fix doesn't break the existing repair flow
    assert captured["chapter_title"] == "Newton's Laws of Motion"
    assert captured["section_title"] == "Newton's Second Law"
    assert captured["key_concept"] == "Explain how force relates to acceleration for a fixed mass"


async def test_repair_visual_coverage_uses_safe_empty_context_when_unresolvable(
    service, documents, technical_input, monkeypatch
):
    """No heading at all anywhere in the document - chapter_section_context
    has nothing to resolve. Must degrade to empty strings (the existing,
    already-safe default on generate_for_block), never raise."""
    record = await service.create_course(technical_input, run_planner=False)
    blocks = [
        Block(
            id="para1", type=BlockType.PARAGRAPH,
            content={"text": " ".join(["orphan paragraph with no heading anywhere"] * 16)},
        ),
    ]
    document = CourseDocument(
        document_id=record.document_id,
        course_id=record.course_id,
        course_title=technical_input.course_title,
        template_id="technical_v1",
        meta=DocumentMeta(),
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=blocks)],
    )
    await documents.save(record.document_id, document)

    captured: dict = {}

    async def fake_generate_for_block(self, **kwargs):
        captured.update(kwargs)
        block = kwargs["block"]
        block.content = merge_content(
            block.type, block.content, {"path": "assets/fake.png", "width": 800, "height": 300}
        )
        return True

    from app.schemas.blocks import merge_content
    from app.services.image_service import ImageService

    monkeypatch.setattr(ImageService, "generate_for_block", fake_generate_for_block)

    response = await documents.repair_visual_coverage(record.document_id)

    assert len(response.repaired) == 1  # still succeeds - never crashes on unresolved context
    assert captured["chapter_title"] == ""
    assert captured["section_title"] == ""
    assert captured["key_concept"] == ""


# ---------------------------------------------------------------------------
# retry_failed_visuals - a second, bounded attempt at a block that genuinely
# FAILED to generate (shows the compact "Visual unavailable" strip - see
# layout.image_generation_failed). Real, confirmed production case: a
# client-reviewed course shipped that strip on a learner-facing page, traced
# to a transient provider rate-limit that never got a second chance.
# ---------------------------------------------------------------------------


def _failed_image(*, block_id: str = "img_failed", chapter_id: str | None = None) -> Block:
    return Block(
        id=block_id, type=BlockType.IMAGE,
        content={"kind": "illustration", "error": "rate limited", "generated": False},
        meta=BlockMeta(chapter_id=chapter_id) if chapter_id else BlockMeta(),
    )


async def test_retry_failed_visuals_recovers_a_transient_failure(service):
    from app.course.document.visual_repair import retry_failed_visuals
    from app.course.templates.registry import load_template
    from app.schemas.blocks import merge_content
    from app.services.image_service import ImageService

    async def fake_generate_for_block(self, **kwargs):
        block = kwargs["block"]
        block.content = merge_content(
            block.type, block.content,
            {"path": "assets/recovered.png", "width": 800, "height": 500, "error": None, "generated": True},
        )
        return True

    import pytest as _pytest

    monkeypatch = _pytest.MonkeyPatch()
    monkeypatch.setattr(ImageService, "generate_for_block", fake_generate_for_block)
    try:
        document = CourseDocument(
            document_id="doc_retry", course_id="crs_retry", course_title="Networking",
            template_id="technical_v1", meta=DocumentMeta(),
            pages=[Page(
                id="page_1", page_number=1, kind="content",
                blocks=[_heading("Routing"), _paragraph(40), _failed_image()],
            )],
        )
        template = load_template("technical_v1")

        report = await retry_failed_visuals(document, template, images=service.images)

        assert len(report.retried) == 1
        assert report.still_failed == []
        image_block = next(b for b in document.pages[0].blocks if b.type is BlockType.IMAGE)
        assert image_block.content.get("path") == "assets/recovered.png"
        assert not image_block.content.get("error")
    finally:
        monkeypatch.undo()


async def test_retry_failed_visuals_leaves_a_permanent_failure_reported_not_hidden(service):
    from app.course.document.visual_repair import retry_failed_visuals
    from app.course.templates.registry import load_template
    from app.services.image_service import ImageService

    async def fake_generate_for_block(self, **kwargs):
        return False  # every attempt fails again - a genuinely permanent rejection

    import pytest as _pytest

    monkeypatch = _pytest.MonkeyPatch()
    monkeypatch.setattr(ImageService, "generate_for_block", fake_generate_for_block)
    try:
        document = CourseDocument(
            document_id="doc_retry2", course_id="crs_retry2", course_title="Networking",
            template_id="technical_v1", meta=DocumentMeta(),
            pages=[Page(
                id="page_1", page_number=1, kind="content",
                blocks=[_heading("Routing"), _paragraph(40), _failed_image()],
            )],
        )
        template = load_template("technical_v1")

        report = await retry_failed_visuals(document, template, images=service.images)

        assert report.retried == []
        assert len(report.still_failed) == 1
        image_block = next(b for b in document.pages[0].blocks if b.type is BlockType.IMAGE)
        assert image_block.content.get("error")  # still flagged, never silently cleared
    finally:
        monkeypatch.undo()


async def test_retry_failed_visuals_is_a_no_op_with_nothing_to_retry(service):
    from app.course.document.visual_repair import retry_failed_visuals
    from app.course.templates.registry import load_template

    document = CourseDocument(
        document_id="doc_retry3", course_id="crs_retry3", course_title="Networking",
        template_id="technical_v1", meta=DocumentMeta(),
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[_heading("Routing"), _paragraph(40)])],
    )
    template = load_template("technical_v1")

    report = await retry_failed_visuals(document, template, images=service.images)

    assert report.retried == []
    assert report.still_failed == []
