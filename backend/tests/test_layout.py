"""Layout engine: height estimation, pagination and block splitting."""

from __future__ import annotations

import pytest

from app.course.document.layout import (
    BLOCK_GAP,
    MAX_DIAGRAM_IMAGE_HEIGHT,
    MAX_IMAGE_HEIGHT,
    MISSING_IMAGE_BOX_HEIGHT,
    NEAR_FIT_TOLERANCE,
    estimate_height,
    flow_blocks,
    image_box_height,
    image_generation_failed,
    page_visual_fraction,
    split_block,
    text_height,
    wrapped_line_count,
)
from app.schemas.blocks import BlockType
from app.schemas.document import (
    CONTENT_HEIGHT,
    CONTENT_WIDTH,
    PAGE_MARGIN_TOP,
    PAGE_MARGIN_X,
    Block,
    BlockStyle,
)


def _paragraph(words: int) -> Block:
    text = " ".join(["placeholder"] * words) + "."
    return Block(type=BlockType.PARAGRAPH, content={"text": text}, style=BlockStyle(font_size=15))


def test_wrapped_line_count_breaks_on_words():
    assert wrapped_line_count("one two three", 20) == 1
    assert wrapped_line_count("one two three four five six", 12) == 3
    assert wrapped_line_count("a\n\nb", 40) == 3


def test_text_height_grows_with_length():
    short = text_height("hello", font_size=15, width=600)
    long = text_height("hello " * 200, font_size=15, width=600)
    assert 0 < short < long


def test_bold_text_is_estimated_wider():
    plain = text_height("Practical Negotiation for Managers", font_size=42, width=666)
    bold = text_height("Practical Negotiation for Managers", font_size=42, width=666, bold=True)
    assert bold >= plain


def test_every_block_type_estimates_a_positive_height():
    samples = {
        BlockType.HEADING: {"text": "Title"},
        BlockType.PARAGRAPH: {"text": "Body copy."},
        BlockType.IMAGE: {"prompt": "p", "caption": "c"},
        BlockType.QUOTE: {"text": "q", "attribution": "a"},
        BlockType.CALLOUT: {"title": "t", "text": "x"},
        BlockType.CODE: {"code": "print(1)\nprint(2)", "language": "python"},
        BlockType.TABLE: {"columns": ["a", "b"], "rows": [{"cells": ["1", "2"]}]},
        BlockType.QUIZ: {"questions": [{"question": "q?", "options": ["a", "b"], "answer": "a"}]},
        BlockType.EXERCISE: {"instructions": "do it", "steps": ["one"]},
        BlockType.CHALLENGE: {"instructions": "harder"},
        BlockType.CASE_STUDY: {"context": "c", "challenge": "ch", "lessons": ["l"]},
        BlockType.STORY: {"text": "once", "takeaway": "t"},
        BlockType.TIP: {"text": "tip"},
        BlockType.WARNING: {"text": "careful"},
        BlockType.SUMMARY: {"key_takeaways": ["a", "b"], "next_steps": ["c"]},
        BlockType.DIVIDER: {},
        BlockType.LEARNING_OBJECTIVES: {"items": ["a", "b"]},
        BlockType.REFLECTION: {"items": ["why?"]},
    }
    for block_type, content in samples.items():
        block = Block(type=block_type, content=content)
        assert estimate_height(block) > 0, block_type


def test_blocks_flow_onto_a_single_page_when_they_fit():
    pages = flow_blocks([_paragraph(20), _paragraph(20)])
    assert len(pages) == 1
    first, second = pages[0]
    assert first.layout.y >= PAGE_MARGIN_TOP
    assert second.layout.y > first.layout.y + first.layout.height - 1


def test_long_content_paginates():
    """The `+ 1` was the old exact-fit tolerance (float rounding only); a
    block may now legitimately land up to `NEAR_FIT_TOLERANCE` past the
    nominal content bottom - a deliberate, footer-verified-safe allowance
    (see NEAR_FIT_TOLERANCE's own docstring) that stops a near-miss
    estimate from forfeiting an entire page's worth of real estate."""
    pages = flow_blocks([_paragraph(60) for _ in range(20)])
    assert len(pages) > 1
    for page in pages:
        last = page[-1]
        assert last.layout.y + last.layout.height <= PAGE_MARGIN_TOP + CONTENT_HEIGHT + NEAR_FIT_TOLERANCE + 1


def test_no_blocks_overlap_within_a_page():
    pages = flow_blocks([_paragraph(40) for _ in range(12)])
    for page in pages:
        for previous, current in zip(page, page[1:]):
            assert current.layout.y >= previous.layout.y + previous.layout.height - 0.01


def test_oversized_paragraph_is_split_across_pages():
    huge = _paragraph(4000)
    pages = flow_blocks([huge])
    assert len(pages) > 1
    text = " ".join(
        block.content["text"] for page in pages for block in page
    )
    assert text.count("placeholder") == 4000


def test_split_block_returns_none_for_atomic_blocks():
    block = Block(type=BlockType.IMAGE, content={"prompt": "x"})
    assert split_block(block, 300) is None


def test_split_block_refuses_a_tiny_window():
    assert split_block(_paragraph(500), 10) is None


def test_code_blocks_split_on_line_boundaries():
    code = "\n".join(f"line_{i} = {i}" for i in range(400))
    block = Block(type=BlockType.CODE, content={"code": code}, style=BlockStyle(font_size=12.5))
    result = split_block(block, 400)
    assert result is not None
    head, tail = result
    head_lines = head.content["code"].split("\n")
    tail_lines = tail.content["code"].split("\n")
    assert len(head_lines) + len(tail_lines) == 400
    assert head_lines[0] == "line_0 = 0"
    assert tail_lines[-1] == "line_399 = 399"
    assert estimate_height(head) <= 400


def test_summary_lists_split_and_keep_every_item():
    block = Block(
        type=BlockType.SUMMARY,
        content={"key_takeaways": [f"takeaway number {i}" for i in range(60)]},
        style=BlockStyle(font_size=15, padding=18),
    )
    result = split_block(block, 300)
    assert result is not None
    head, tail = result
    assert len(head.content["key_takeaways"]) + len(tail.content["key_takeaways"]) == 60


def _quiz_question(i: int) -> dict:
    return {
        "question": f"Question number {i}?",
        "options": ["Option A", "Option B", "Option C", "Option D"],
        "answer": "Option A",
        "explanation": f"Explanation for question {i} - some real detail worth reading.",
    }


def test_quiz_blocks_split_and_keep_every_question():
    """Root-cause fix for a real, confirmed bug: a QUIZ block long enough
    to exceed a full page used to be unsplittable at all (missing from
    _SPLITTABLE_LIST_KEYS), so the layout engine's own "fresh page,
    unsplittable and taller than a page" fallback let the PAGE grow past
    the sheet height instead - which produced a near/fully-blank spilled
    PDF page at print time that the spacing QA gate never saw (it only
    checks the pre-print page list, not what print-repagination
    produces)."""
    block = Block(
        type=BlockType.QUIZ,
        content={"title": "Knowledge Check", "questions": [_quiz_question(i) for i in range(30)]},
        style=BlockStyle(font_size=15, padding=18),
    )
    result = split_block(block, 400)
    assert result is not None
    head, tail = result
    assert len(head.content["questions"]) + len(tail.content["questions"]) == 30
    assert head.content["questions"][0]["question"] == "Question number 0?"
    assert tail.content["questions"][-1]["question"] == "Question number 29?"
    # The continuation fragment never repeats the quiz's own title - same
    # contract every other entry in _SPLITTABLE_LIST_KEYS already gets.
    assert tail.content["title"] == ""
    # The continuation's own questions keep counting up from where the
    # first fragment left off (course.html.j2 adds this to loop.index),
    # never silently restarting the visible numbering at "1." - same
    # "carry an offset across the split" contract split_code_cell already
    # keeps for a code cell's own line numbers.
    assert tail.content["question_offset"] == len(head.content["questions"])
    assert estimate_height(head) <= 400


def test_an_oversized_quiz_no_longer_grows_a_page_past_sheet_height():
    """End-to-end regression guard: a quiz this long used to leave ONE
    page taller than CONTENT_HEIGHT (flow_blocks's own "let the CSS grow
    the box" fallback, see split_block's new QUIZ branch) - now it must
    split across two ordinary, correctly-sized pages instead."""
    block = Block(
        type=BlockType.QUIZ,
        content={"title": "Knowledge Check", "questions": [_quiz_question(i) for i in range(30)]},
        style=BlockStyle(font_size=15, padding=18),
    )
    pages = flow_blocks([block])
    assert len(pages) > 1
    for page in pages:
        last = page[-1]
        assert last.layout.y + last.layout.height <= PAGE_MARGIN_TOP + CONTENT_HEIGHT + NEAR_FIT_TOLERANCE + 1
    total_questions = sum(
        len(b.content.get("questions") or []) for page in pages for b in page if b.type is BlockType.QUIZ
    )
    assert total_questions == 30


def test_callout_blocks_split_and_keep_the_title_only_on_the_first_fragment():
    """Root-cause fix for a real, confirmed bug (reported as "page 2 of the
    exported PDF is completely blank"): CALLOUT/TIP/WARNING/STORY/QUOTE's
    whole content is a single `text` string (see their own `estimate_height`
    branches), not a list, so `_SPLITTABLE_LIST_KEYS` could never cover them
    - they were simply unsplittable, hitting `flow_blocks`'s own "Fresh
    page, unsplittable and taller than a page" fallback exactly like QUIZ
    used to before its own fix above."""
    text = "This is a placeholder sentence inside a long callout block. " * 60
    block = Block(
        type=BlockType.CALLOUT,
        content={"title": "On the job", "text": text},
        style=BlockStyle(font_size=15, padding=18),
    )
    result = split_block(block, 400)
    assert result is not None
    head, tail = result
    assert head.content["title"] == "On the job"
    # The continuation fragment never repeats the callout's own title -
    # same contract every other splittable kind already gets.
    assert tail.content["title"] == ""
    assert len((head.content["text"] + " " + tail.content["text"]).split()) == len(text.split())
    assert estimate_height(head) <= 400


def test_an_oversized_callout_no_longer_grows_a_page_past_sheet_height():
    """End-to-end regression guard mirroring the quiz one above: a callout
    this long used to leave ONE page taller than CONTENT_HEIGHT; it must
    now split across ordinary, correctly-sized pages instead."""
    text = "This is a placeholder sentence inside a long callout block. " * 150
    block = Block(
        type=BlockType.CALLOUT,
        content={"title": "On the job", "text": text},
        style=BlockStyle(font_size=15, padding=18),
    )
    pages = flow_blocks([block])
    assert len(pages) > 1
    for page in pages:
        last = page[-1]
        assert last.layout.y + last.layout.height <= PAGE_MARGIN_TOP + CONTENT_HEIGHT + NEAR_FIT_TOLERANCE + 1


def test_quote_blocks_hold_the_attribution_off_the_head_fragment():
    """QUOTE's `attribution` comes logically AFTER the quoted text - it must
    never show up on the head fragment (which hasn't "reached" it yet),
    only once, on the tail."""
    text = "A short memorable line worth repeating in full. " * 60
    block = Block(
        type=BlockType.QUOTE,
        content={"text": text, "attribution": "— Someone Notable"},
        style=BlockStyle(font_size=15, padding=18),
    )
    result = split_block(block, 400)
    assert result is not None
    head, tail = result
    assert head.content["attribution"] == ""
    assert tail.content["attribution"] == "— Someone Notable"


def _exercise_steps(n: int) -> list[str]:
    return [f"Step {i}: do a reasonably long and specific thing here." for i in range(n)]


def test_exercise_blocks_split_on_steps_and_move_hints_to_the_last_fragment():
    """Root-cause fix for the same blank-page bug: an EXERCISE/CHALLENGE's
    `steps` list is by far its most variable field, but `instructions` sets
    the exercise up BEFORE step 1 (shown once, on the first fragment only)
    and `hints`/`expected_outcome` only make sense AFTER every step is read
    (held off the head, shown once, on the final fragment) - the exact
    mirror of `instructions`, same "don't show it before its place" rule
    QUOTE's `attribution` gets above."""
    block = Block(
        type=BlockType.EXERCISE,
        content={
            "title": "Try it yourself",
            "instructions": "Read this carefully before starting. " * 20,
            "steps": _exercise_steps(40),
            "hints": ["Remember this important hint."],
            "expected_outcome": "A working result that passes validation.",
        },
        style=BlockStyle(font_size=15, padding=18),
    )
    result = split_block(block, 600)
    assert result is not None
    head, tail = result
    assert len(head.content["steps"]) + len(tail.content["steps"]) == 40
    assert head.content["steps"][0] == _exercise_steps(40)[0]
    assert tail.content["steps"][-1] == _exercise_steps(40)[-1]
    assert tail.content["instructions"] == ""
    assert head.content["hints"] == []
    assert head.content["expected_outcome"] == ""
    assert tail.content["hints"] == ["Remember this important hint."]
    assert tail.content["expected_outcome"] == "A working result that passes validation."
    assert estimate_height(head) <= 600


def test_an_oversized_exercise_no_longer_grows_a_page_past_sheet_height():
    """End-to-end regression guard: the real, confirmed case this session's
    bug report traced back to - a long EXERCISE block, not a quiz."""
    block = Block(
        type=BlockType.EXERCISE,
        content={
            "title": "Try it yourself",
            "instructions": "Read this carefully before starting. " * 20,
            "steps": _exercise_steps(60),
            "hints": ["Remember this important hint.", "And this one too."],
            "expected_outcome": "A working result that passes validation.",
        },
        style=BlockStyle(font_size=15, padding=18),
    )
    pages = flow_blocks([block])
    assert len(pages) > 1
    for page in pages:
        last = page[-1]
        assert last.layout.y + last.layout.height <= PAGE_MARGIN_TOP + CONTENT_HEIGHT + NEAR_FIT_TOLERANCE + 1
    total_steps = sum(
        len(b.content.get("steps") or []) for page in pages for b in page if b.type is BlockType.EXERCISE
    )
    assert total_steps == 60


def test_table_blocks_split_on_rows_and_the_caption_stays_on_the_first_fragment():
    """TABLE's `rows` splits like any other list; the header (`columns`) is
    untouched content so it naturally repeats on the continuation fragment
    (a reader expects a table's header to carry over a page break) - the
    `caption`, by contrast, describes the whole table once and must not
    repeat, same contract as every other kind's own `title`."""
    block = Block(
        type=BlockType.TABLE,
        content={
            "caption": "Table 1: a long reference table",
            "columns": ["Term", "Definition"],
            "rows": [{"cells": [f"term_{i}", f"a reasonably long definition for term {i}"]} for i in range(40)],
        },
        style=BlockStyle(font_size=15, padding=18),
    )
    result = split_block(block, 400)
    assert result is not None
    head, tail = result
    assert len(head.content["rows"]) + len(tail.content["rows"]) == 40
    assert head.content["caption"] == "Table 1: a long reference table"
    assert tail.content["caption"] == ""
    assert head.content["columns"] == ["Term", "Definition"]
    assert tail.content["columns"] == ["Term", "Definition"]
    assert estimate_height(head) <= 400


def test_headings_are_not_orphaned_at_the_page_bottom():
    blocks = [_paragraph(45) for _ in range(9)]
    blocks.append(Block(type=BlockType.HEADING, content={"text": "New Section"}))
    blocks.append(_paragraph(60))
    pages = flow_blocks(blocks)
    for page in pages:
        if page[-1].type is BlockType.HEADING:
            raise AssertionError("a heading was left alone at the bottom of a page")


def test_layout_width_is_normalised_to_the_content_width():
    block = _paragraph(10)
    block.layout.width = 12345
    flow_blocks([block])
    assert block.layout.width == CONTENT_WIDTH


def _image_block(kind: str, *, width: int | None = None, height: int | None = None) -> Block:
    content: dict = {"kind": kind, "path": "assets/x"}
    if width is not None:
        content["width"] = width
    if height is not None:
        content["height"] = height
    return Block(type=BlockType.IMAGE, content=content)


def test_illustration_image_height_stays_capped():
    """A decorative raster illustration never needs a box taller than
    MAX_IMAGE_HEIGHT - its content is a fixed aspect ratio, not structured
    content whose real height matters."""
    block = _image_block("illustration", width=800, height=4000)
    assert image_box_height(block) == MAX_IMAGE_HEIGHT


def test_diagram_image_height_gets_a_taller_cap_than_a_decorative_picture():
    """A real, previously-confirmed bug: a tall, many-node flow_chart SVG
    (e.g. 880x1904 for a 14-step pipeline) was capped at the same
    MAX_IMAGE_HEIGHT a small decorative photo uses. Since the box's width
    stays fixed at the content width, that flat height cap forced the
    rendered image down to a fraction of its real size (confirmed: ~199px
    wide out of 666px available) - unreadably small, exactly the "flowcharts
    are too small" complaint. A diagram is structured content, not a
    decorative aspect ratio, so it earns the taller, concept_experience-like
    ceiling instead (MAX_DIAGRAM_IMAGE_HEIGHT)."""
    block = _image_block("diagram", width=800, height=4000)
    assert image_box_height(block) == MAX_DIAGRAM_IMAGE_HEIGHT
    assert MAX_DIAGRAM_IMAGE_HEIGHT > MAX_IMAGE_HEIGHT


def test_concept_experience_image_height_is_not_capped():
    """A user-reported real bug: a concept_experience block's actual
    rendered height was capped the same way a picture's is, so the
    following block on the page was positioned too high and visually
    overlapped this one. Its intrinsic height (from
    concept_experience_renderer.estimate_pixel_size) must be respected in
    full, however tall the real content is."""
    block = _image_block("concept_experience", width=666, height=4000)
    assert image_box_height(block) > MAX_IMAGE_HEIGHT
    assert image_box_height(block) == pytest.approx(4000.0)


def test_concept_experience_without_intrinsic_size_falls_back_uncapped():
    """A block generated before this fix (no width/height yet) still uses
    the generic aspect ratio - but even that fallback must not be capped
    for this kind, since a future re-render could still exceed 430px."""
    block = _image_block("concept_experience")
    assert image_box_height(block) > 0


# ---------------------------------------------------------------------------
# keeping a visual with the text that leads into it (60/40 page balance)
# ---------------------------------------------------------------------------


def test_a_visual_is_never_stranded_alone_on_a_page_with_no_lead_in_text():
    """The reported gap: plain sequential packing only asks "does *this*
    block fit", so a paragraph can fill a page right up to the edge and
    leave the image it was building up to stranded alone at the top of the
    next page - a genuinely text-only page followed by an image with no
    lead-in. Calibrated so page 0 fills past the early-break floor
    (_MIN_FILL_BEFORE_EARLY_BREAK) before the last paragraph, and that last
    paragraph would fit on page 0 by itself but would leave less room than
    the image needs (confirmed against the un-patched behaviour while
    writing this test: without the fix, this exact scenario put the image
    alone on page 1 with the paragraph left behind on page 0)."""
    lead_in = _paragraph(100)  # the paragraph immediately explaining the image
    blocks = [_paragraph(110), lead_in, _image_block("illustration", width=800, height=300)]
    pages = flow_blocks(blocks)

    image_page = next(page for page in pages if page[-1].type is BlockType.IMAGE)
    assert lead_in in image_page, "the image's lead-in paragraph was left behind on the previous page"


def test_keep_together_rule_does_not_fire_on_a_nearly_empty_page():
    """Regression guard: the early-break rule must not trigger before the
    page holds a reasonable amount of content, or it would produce a string
    of near-empty pages instead of a rare, deliberate early break."""
    tiny_lead_in = _paragraph(15)
    blocks = [tiny_lead_in, _image_block("illustration", width=800, height=300)]
    pages = flow_blocks(blocks)
    assert len(pages) == 1
    assert pages[0][0] is tiny_lead_in
    assert pages[0][1].type is BlockType.IMAGE


def test_keep_together_rule_never_fires_when_the_visual_already_fits():
    """Regression guard: plenty of room on the page - no early break needed,
    natural packing already keeps them together."""
    blocks = [_paragraph(20), _image_block("illustration", width=800, height=300)]
    pages = flow_blocks(blocks)
    assert len(pages) == 1


def _heading(text: str, *, level: int = 2) -> Block:
    return Block(type=BlockType.HEADING, content={"text": text, "level": level})


def test_two_visuals_placed_back_to_back_move_together_not_split_across_pages():
    """Reproduces the reported bug exactly: a diagram-only template slot
    (technical_v1.json's visual_explanation section) pairs a small
    section_intro icon with the section's real diagram image, back-to-back,
    with no paragraph between them. Images aren't splittable, so if the
    second one alone didn't fit the remaining page space, it used to get
    bumped to a fresh page by itself, stranding the first - often just a
    heading + a tiny icon - behind on an otherwise near-empty page. The two
    images must always land on the same page as each other - whether that
    takes moving them to a fresh page together (the original fix) or a
    gentle, still-legible narrowing of the diagram that lets both fit right
    where they already are (try_shrink_trailing_visual, a later addition) -
    either is a valid way to honour the same guarantee, so this only asserts
    the guarantee itself, not which mechanism delivered it.

    Sized (confirmed empirically) so heading+icon+diagram genuinely don't
    fit one page at full size - without the fix, this exact scenario put
    the heading and icon on page 1 and the diagram alone on page 2."""
    heading = _heading("Visual Explanation")
    small_icon = _section_intro_image()
    large_diagram = _image_block("diagram", width=666, height=750)

    pages = flow_blocks([heading, small_icon, large_diagram])
    assert len(pages) > 1 or large_diagram.layout.width < 666, (
        "scenario didn't actually force anything (no split, no shrink) - test isn't exercising anything"
    )

    icon_page = next(page for page in pages if small_icon in page)
    diagram_page = next(page for page in pages if large_diagram in page)
    assert icon_page is diagram_page, "the two back-to-back images were split across pages"


def test_a_near_miss_diagram_is_never_narrowed_even_to_save_a_page():
    """A real, client-reported bug: shrink_image_width_to_fit's own uniform
    display-width zoom shrinks a diagram's baked-in node/edge text right
    along with its width - a client explicitly asked that a diagram's text
    never shrink to save page space (a box should grow to fit its own text,
    never the other way round - already true everywhere in diagram_
    renderer.py's own layout functions). A diagram only a little too tall
    for what's left on the page must now move whole to a fresh page rather
    than being narrowed at all, even though the page it leaves behind is
    not fully used."""
    heading = _heading("Visual Explanation")
    small_icon = _section_intro_image()
    near_miss_diagram = _image_block("diagram", width=666, height=750)

    pages = flow_blocks([heading, small_icon, near_miss_diagram])

    assert len(pages) == 2
    assert near_miss_diagram.layout.width == 666
    assert near_miss_diagram in pages[1]


def test_a_near_miss_diagram_bridged_by_pending_visual_run_is_never_narrowed():
    """Same bug, the OTHER code path that can apply a preset shrink width
    (_pending_visual_run, via a text lead-in rather than a back-to-back
    visual pair - see try_shrink_trailing_visual's own two call sites):
    a diagram must never be narrowed by this path either."""
    lead_in = _paragraph(200)
    near_miss_diagram = _image_block("diagram", width=666, height=800)

    flow_blocks([_paragraph(110), lead_in, near_miss_diagram])

    assert near_miss_diagram.layout.width == 666  # never narrowed
    expected_x = CONTENT_WIDTH / 2 + PAGE_MARGIN_X - near_miss_diagram.layout.width / 2
    assert near_miss_diagram.layout.x == pytest.approx(expected_x)


def test_page_visual_fraction_of_an_all_text_page_is_zero():
    pages = flow_blocks([_paragraph(30), _paragraph(30)])
    assert page_visual_fraction(pages[0]) == 0.0


def test_page_visual_fraction_reflects_real_rendered_heights():
    pages = flow_blocks([_paragraph(20), _image_block("illustration", width=800, height=300)])
    page = pages[0]
    text_block, image_block_ = page
    fraction = page_visual_fraction(page)
    expected = image_block_.layout.height / (
        text_block.layout.height + image_block_.layout.height + 18.0
    )
    assert fraction == pytest.approx(expected)
    assert 0.0 < fraction < 1.0


def test_page_visual_fraction_of_an_empty_page_is_zero():
    assert page_visual_fraction([]) == 0.0


# ---------------------------------------------------------------------------
# section_intro float pairing (small illustration + its paragraph)
# ---------------------------------------------------------------------------


def _section_intro_image(*, width: int = 400, height: int = 300) -> Block:
    return Block(
        type=BlockType.IMAGE,
        content={"kind": "illustration", "illustration_style": "section_intro", "path": "assets/x", "width": width, "height": height},
    )


def test_a_section_intro_image_and_its_paragraph_share_one_combined_box():
    from app.course.document.layout import SECTION_INTRO_IMAGE_WIDTH

    image, paragraph = _section_intro_image(), _paragraph(40)
    pages = flow_blocks([image, paragraph])
    assert len(pages) == 1
    assert pages[0] == [image, paragraph]
    # Narrow, not the full content width - it floats beside the text, never
    # spans the page the way an ordinary illustration would.
    assert image.layout.width == SECTION_INTRO_IMAGE_WIDTH
    assert image.layout.width < CONTENT_WIDTH
    # Same starting y - the PDF export puts both in one flowed container at
    # this shared position (see html_renderer.py's "section_intro_pair").
    assert image.layout.y == paragraph.layout.y
    # The image keeps its OWN small height (so the non-floating editor
    # canvas still shows a sane box) while the FULL combined reserved
    # height sits on the paragraph.
    assert image.layout.height < paragraph.layout.height
    assert image.layout.z_index == 1  # paints over the paragraph in the editor


def test_a_section_intro_pair_height_is_at_least_the_images_own_height():
    image, paragraph = _section_intro_image(), _paragraph(3)  # a very short paragraph
    flow_blocks([image, paragraph])
    assert paragraph.layout.height >= image.layout.height


def test_a_section_intro_pair_grows_taller_for_a_longer_paragraph():
    """Short enough that the paragraph fits entirely within the image's own
    height (no page split); long enough to overflow past it into the
    "wraps at full width below the image" branch of
    _section_intro_pair_height."""
    short_image, short_para = _section_intro_image(), _paragraph(10)
    long_image, long_para = _section_intro_image(), _paragraph(60)
    flow_blocks([short_image, short_para])
    flow_blocks([long_image, long_para])
    assert long_para.layout.height > short_para.layout.height


def test_a_section_intro_pair_moves_together_to_a_fresh_page_when_it_doesnt_fit():
    """Never split across the page boundary - the whole pair retries
    together at the top of a fresh page."""
    filler = _paragraph(200)  # fills most of a page by itself
    image, paragraph = _section_intro_image(), _paragraph(60)
    pages = flow_blocks([filler, image, paragraph])
    assert len(pages) == 2
    assert pages[0] == [filler]
    assert pages[1] == [image, paragraph]
    assert image.layout.y == PAGE_MARGIN_TOP
    assert image.layout.y == paragraph.layout.y


def test_visual_run_height_accounts_for_a_pending_section_intro_pairs_real_height():
    """A real, confirmed bug: `_pending_visual_run`/`_is_visual_pair`'s own
    run-height computation used to be plain `estimate_height`, which for a
    section_intro image measures only its own small standalone box
    (SECTION_INTRO_IMAGE_WIDTH, no caption) - no visibility into the
    paragraph it's about to be paired with, whose wrapped text usually
    dominates the pair's REAL combined height (see
    `_section_intro_pair_height`). This under-count let the lookahead
    conclude a heading+pair group "fits" by a comfortable margin when the
    TRUE pair height did not, so the heading placed normally and the pair -
    now needing its own, separately and correctly computed height - missed
    the page by a narrow margin moments later and landed alone with most
    of a page wasted. `_visual_run_height` is the fix: it must return
    something noticeably larger than the naive sum whenever the run's
    terminal visual is a section_intro image immediately followed by a
    paragraph."""
    from app.course.document.layout import (
        SECTION_INTRO_IMAGE_WIDTH,
        _padding,
        _section_intro_pair_height,
        _visual_run_height,
        image_box_height,
    )

    heading = _heading_block("Technical Example")
    image = _section_intro_image()
    long_paragraph = _paragraph(80)
    run = [heading, image]
    naive = sum(estimate_height(b) for b in run) + 18.0  # the OLD, buggy computation
    corrected = _visual_run_height(run, [image, long_paragraph])
    assert corrected > naive
    # Specifically close to heading + the REAL pair height, not heading +
    # the image's own tiny standalone box - not just "a bit more."
    assert corrected == pytest.approx(
        estimate_height(heading) + _section_intro_pair_height(
            image, long_paragraph, image_box_height(image, width_hint=SECTION_INTRO_IMAGE_WIDTH) + 2 * _padding(image)
        ) + 18.0
    )


def test_visual_run_height_matches_the_naive_sum_when_theres_no_pairing():
    """No special-casing when the terminal visual isn't a section_intro
    image about to be paired - same number the old plain sum produced,
    confirming the fix is scoped to exactly the one case it exists for."""
    from app.course.document.layout import _visual_run_height

    paragraph = _paragraph(20)
    diagram = _image_block("diagram", width=666, height=400)
    run = [paragraph, diagram]
    naive = sum(estimate_height(b) for b in run) + 18.0
    assert _visual_run_height(run, []) == pytest.approx(naive)
    # Also unaffected when a section_intro image IS the terminal visual but
    # nothing follows it (no pairing to account for).
    lone_image = _section_intro_image()
    run2 = [paragraph, lone_image]
    naive2 = sum(estimate_height(b) for b in run2) + 18.0
    assert _visual_run_height(run2, []) == pytest.approx(naive2)


def test_visual_run_height_accounts_for_a_non_paired_visuals_own_follow_up_block():
    """Root-cause fix for a real, confirmed bug (the same shape as the
    section_intro-pair one above, just un-gated from it): a plain decorative
    icon (no `illustration_style`, never floated beside anything) with a
    callout immediately following it still only measured the icon's own
    tiny standalone box - no visibility into the callout about to come right
    after. That under-count let the lookahead decide a heading+icon group
    "fit" by a wide margin, place it normally, and then the callout - which
    actually needed to be bridged along with it - missed the now-smaller
    remaining space and bumped alone to a fresh page, stranding the
    heading+icon with hundreds of pixels of blank space never reclaimed."""
    from app.course.document.layout import _visual_run_height

    heading = _heading_block("Pro tips you can apply today")
    icon = _image_block("illustration", width=144, height=144)
    callout = Block(type=BlockType.CALLOUT, content={"title": "Practitioner moves", "text": "x " * 60})
    run = [heading, icon]
    naive = sum(estimate_height(b) for b in run) + BLOCK_GAP
    corrected = _visual_run_height(run, [icon, callout])
    assert corrected > naive
    assert corrected == pytest.approx(naive + estimate_height(callout) + BLOCK_GAP)


def test_visual_run_height_follow_up_correction_skips_a_heading_or_another_visual():
    """The correction above must never fire when the next block starts a
    new section (a HEADING - nothing to bridge to) or is itself a visual
    (already protected separately by `_is_visual_pair`, so adding it here
    too would double-count)."""
    from app.course.document.layout import _visual_run_height

    heading = _heading_block("A section")
    icon = _image_block("illustration", width=144, height=144)
    run = [heading, icon]
    naive = sum(estimate_height(b) for b in run) + BLOCK_GAP

    next_heading = _heading_block("Next section")
    assert _visual_run_height(run, [icon, next_heading]) == pytest.approx(naive)

    next_image = _image_block("illustration", width=144, height=144)
    assert _visual_run_height(run, [icon, next_image]) == pytest.approx(naive)


def test_near_fit_tolerance_lets_a_small_miss_place_on_the_current_page(monkeypatch):
    """Direct test of the tolerance mechanism itself (see
    NEAR_FIT_TOLERANCE's own docstring), via a patched `estimate_height`
    so the second block's "needed" height is a precise, controlled few
    pixels over what's left - real paragraph text wraps in whole-line
    jumps far coarser than the tolerance window, so this is the reliable
    way to hit an exact few-pixel miss rather than hunting for a word count
    that happens to land there. A miss within the tolerance must still
    place on the CURRENT page, not forfeit the rest of it to a fresh one."""
    import app.course.document.layout as layout_module

    filler, second = _paragraph(1), _paragraph(1)
    remaining_after_filler = 10.0  # arbitrary, well inside (0, NEAR_FIT_TOLERANCE)
    filler_height = CONTENT_HEIGHT - BLOCK_GAP - remaining_after_filler
    second_height = remaining_after_filler + (layout_module.NEAR_FIT_TOLERANCE - 5.0)  # misses, but within tolerance
    real_estimate = layout_module.estimate_height

    def fake(block: Block) -> float:
        if block is filler:
            return filler_height
        if block is second:
            return second_height
        return real_estimate(block)

    monkeypatch.setattr(layout_module, "estimate_height", fake)
    pages = flow_blocks([filler, second])
    assert pages == [[filler, second]]


def test_near_fit_tolerance_still_breaks_for_a_miss_beyond_it(monkeypatch):
    """The other half of the same contract: the tolerance is bounded, not
    unlimited (see NEAR_FIT_TOLERANCE's own footer-gap derivation) - a
    miss larger than it must still move the block to a fresh page, exactly
    as before this fix."""
    import app.course.document.layout as layout_module

    filler, second = _paragraph(1), _paragraph(1)
    remaining_after_filler = 10.0
    filler_height = CONTENT_HEIGHT - BLOCK_GAP - remaining_after_filler
    second_height = remaining_after_filler + (layout_module.NEAR_FIT_TOLERANCE + 5.0)  # misses BEYOND tolerance
    real_estimate = layout_module.estimate_height

    def fake(block: Block) -> float:
        if block is filler:
            return filler_height
        if block is second:
            return second_height
        return real_estimate(block)

    monkeypatch.setattr(layout_module, "estimate_height", fake)
    pages = flow_blocks([filler, second])
    assert pages == [[filler], [second]]


def test_a_heading_bridges_early_with_its_pending_pair_not_just_the_image():
    """Integration-level regression for the same bug, end to end through
    flow_blocks: a heading whose OWN upcoming section_intro pair would
    "fit" by the old, under-counted image-only estimate but genuinely does
    NOT fit at its real combined height must bridge early with the whole
    pair - never land alone on a page the pair then has to abandon moments
    later. Filler/paragraph sizes are chosen (see this test's own
    derivation) so the naive old estimate (~229px) says "fits" against the
    ~301px left after the filler, while the real pair height (~356px, plus
    the heading itself) does not - exactly the gap this bug lived in."""
    filler = _paragraph(170)  # leaves ~301px after the heading's own gap
    heading = _heading_block("Technical Example")
    image = _section_intro_image()
    long_paragraph = _paragraph(80)
    pages = flow_blocks([filler, heading, image, long_paragraph])
    heading_page = next(p for p in pages if heading in p)
    assert image in heading_page
    assert long_paragraph in heading_page


def test_a_heading_bridges_early_with_a_plain_icon_and_its_own_callout():
    """Integration-level regression for the real, confirmed PDF-spacing bug
    (a generated course's "Pro tips"/"Common mistakes"/"Quiz" sub-sections):
    a plain decorative icon (not a section_intro float) with a callout
    immediately after it must bridge its WHOLE group early when the group
    doesn't fit - never land the heading+icon alone on one page with the
    callout stranded, alone, on the next. This is the end-to-end case
    `test_visual_run_height_accounts_for_a_non_paired_visuals_own_follow_up_block`
    verifies piece by piece - it also exercises `flow_blocks`' own
    `try_shrink_trailing_visual` closure (not separately unit-testable,
    it's nested), which needed its own matching fix: it used to compute
    the image's shrink budget from `space_here` alone, ignoring this same
    follow-up correction, so it could report "shrinking succeeded"
    (trivially - no shrink was even needed) and tell the caller to skip the
    early break even though the real problem, the callout, was never
    addressed."""
    found_strand = False
    heading = _heading_block("Pro tips you can apply today")
    callout_text = "x " * 80
    for n in range(1, 400):
        filler = _paragraph(n)
        icon = _image_block("illustration", width=144, height=144)
        callout = Block(type=BlockType.CALLOUT, content={"title": "Practitioner moves", "text": callout_text})
        pages = flow_blocks([filler, heading, icon, callout])
        heading_page = next(p for p in pages if heading in p)
        if icon in heading_page and callout not in heading_page:
            found_strand = True
            break
        if icon in heading_page:
            assert callout in heading_page  # bridged together, or pushed together - never split
    assert not found_strand


def test_an_ordinary_illustration_followed_by_a_paragraph_is_not_paired():
    """Only illustration_style == "section_intro" triggers pairing - the
    existing plain/decorative and textbook illustration behaviour (its own
    full-width block, stacked above the text) is completely unaffected."""
    image = _image_block("illustration", width=800, height=300)
    paragraph = _paragraph(20)
    pages = flow_blocks([image, paragraph])
    assert image.layout.width == CONTENT_WIDTH
    assert paragraph.layout.y > image.layout.y  # stacked, not sharing a y
    assert pages == [[image, paragraph]]


def test_a_section_intro_image_with_no_following_paragraph_stays_small():
    """No paragraph immediately after it (it is followed by a heading, a list,
    a callout...) - it is still laid out as the small thumbnail it was
    generated as, never silently dropped, and never blown up to full width."""
    from app.course.document.layout import SECTION_INTRO_IMAGE_WIDTH

    image = _section_intro_image()
    heading = _heading_block("Next section")
    flow_blocks([image, heading])
    assert image.layout.width == SECTION_INTRO_IMAGE_WIDTH
    assert heading.layout.width == CONTENT_WIDTH


def _heading_block(text: str) -> Block:
    return Block(type=BlockType.HEADING, content={"text": text, "level": 2})


def test_estimate_height_of_an_unplaced_section_intro_image_uses_its_narrow_width():
    """A real, confirmed bug: `estimate_height` on a section_intro image
    whose `layout.width` hasn't been narrowed yet by `flow_blocks` (i.e. a
    lookahead peek at an upcoming block, before it's actually placed) used
    to fall back to the full CONTENT_WIDTH - nearly 3x wider than the
    SECTION_INTRO_IMAGE_WIDTH it actually renders at - wildly overestimating
    its height. `_pending_visual_run`/`_is_visual_pair` (flow_blocks) rely on
    exactly this lookahead to decide whether an upcoming heading+icon pair
    fits the current page; the inflated estimate made them wrongly conclude
    it wouldn't, forcing an unnecessary early page break that stranded the
    heading alone on an otherwise near-empty fresh page. A freshly
    constructed Block's `layout.width` already defaults to CONTENT_WIDTH
    (see BlockLayout), so this is the exact unplaced state a lookahead
    actually sees."""
    from app.course.document.layout import SECTION_INTRO_IMAGE_WIDTH

    intro = _section_intro_image()
    assert intro.layout.width == CONTENT_WIDTH  # still unplaced/default

    unplaced_estimate = estimate_height(intro)

    placed = _section_intro_image()
    placed.layout.width = SECTION_INTRO_IMAGE_WIDTH
    placed_estimate = estimate_height(placed)

    assert unplaced_estimate == pytest.approx(placed_estimate)


def test_a_heading_and_its_icon_stay_with_preceding_content_when_they_genuinely_fit():
    """Reproduces the real bug end-to-end, tuned (empirically, against this
    page geometry) so the preceding paragraph leaves just enough remaining
    room for the true, narrow-width heading+icon height but NOT enough for
    the old inflated full-width estimate - confirmed by running this exact
    scenario against the pre-fix code, which splits it across 2 pages
    (heading+icon stranded alone on the second, near-empty one); this is
    the same shape of bug a real generated course hit (a "Common mistakes"
    heading+icon landing alone on a 20%-full page, see
    page_content_density's own docstring). With the fix, all three
    genuinely fit together in the space available and must land on one
    page."""
    filler = _paragraph(180)
    heading = _heading_block("Common mistakes - and the early signs")
    icon = _section_intro_image()

    pages = flow_blocks([filler, heading, icon])

    assert len(pages) == 1, "the heading+icon pair was unnecessarily bumped to a fresh page"
    assert pages[0] == [filler, heading, icon]


# --- failed images and section_intro layout -----------------------------------


def _image(**content) -> Block:
    return Block(type=BlockType.IMAGE, content={"kind": "illustration", **content})


def test_a_failed_image_reserves_only_a_strip():
    failed = estimate_height(_image(error="Azure 429", generated=False))
    pending = estimate_height(_image())
    done = estimate_height(_image(path="a.png", width=1024, height=1024))
    assert failed < 80 < pending < done


def test_a_failed_image_does_not_leave_a_blank_box_between_blocks():
    pages = flow_blocks([_paragraph(10), _image(error="x"), _paragraph(10)])
    blocks = pages[0]
    assert blocks[2].layout.y - (blocks[1].layout.y + blocks[1].layout.height) < 30


def test_a_qa_omitted_image_reserves_only_a_strip():
    """Layout-defect follow-up: a CONFIRMED QA failure (text/relevance),
    omitted by ImageService rather than published, must get the same
    compact placeholder a technical failure gets - not the full image-sized
    box reserved for "simply not generated yet". Real, confirmed defect
    this guards against: before `omitted_after_qa_failure` existed, this
    case measured ~382pt (same as a normal image) instead of ~36-44pt."""
    omitted = estimate_height(_image(error=None, generated=False, omitted_after_qa_failure=True))
    pending = estimate_height(_image())
    done = estimate_height(_image(path="a.png", width=1024, height=1024))
    assert omitted < 80 < pending < done


def test_a_qa_omitted_image_does_not_leave_a_blank_box_between_blocks():
    pages = flow_blocks([_paragraph(10), _image(error=None, omitted_after_qa_failure=True), _paragraph(10)])
    blocks = pages[0]
    assert blocks[2].layout.y - (blocks[1].layout.y + blocks[1].layout.height) < 30


def test_image_generation_failed_is_true_for_a_qa_omission_not_just_a_technical_failure():
    technical_failure = _image(error="Azure 429", generated=False)
    qa_omission = _image(error=None, generated=False, omitted_after_qa_failure=True)
    pending = _image()  # neither error nor omitted_after_qa_failure set
    successful = _image(path="a.png", width=1024, height=1024)
    assert image_generation_failed(technical_failure) is True
    assert image_generation_failed(qa_omission) is True
    assert image_generation_failed(pending) is False
    assert image_generation_failed(successful) is False


def test_image_box_height_gives_the_qa_omitted_strip_not_a_full_box():
    qa_omission = _image(error=None, generated=False, omitted_after_qa_failure=True)
    assert image_box_height(qa_omission) == MISSING_IMAGE_BOX_HEIGHT


def test_a_section_intro_picture_with_no_paragraph_beside_it_stays_small():
    intro = _image(path="a.png", width=400, height=300, illustration_style="section_intro")
    callout = Block(type=BlockType.TIP, content={"text": "A tip."})
    placed = flow_blocks([intro, callout])[0]
    assert placed[0].layout.width == 210.0
    assert placed[0].layout.height < 200
    assert placed[1].layout.width == CONTENT_WIDTH


def test_a_section_intro_picture_beside_a_paragraph_is_still_paired():
    intro = _image(path="a.png", width=400, height=300, illustration_style="section_intro")
    placed = flow_blocks([intro, _paragraph(40)])[0]
    assert placed[0].layout.width == 210.0
    assert placed[0].layout.y == placed[1].layout.y
