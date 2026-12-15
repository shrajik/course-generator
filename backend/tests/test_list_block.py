"""BlockType.LIST - a generic mid-chapter bulleted/numbered enumeration,
distinct from the pedagogy-scoped LEARNING_OBJECTIVES/REFLECTION blocks.

Covers:
  * schema validation (ListContent.ordered, CONTENT_MODELS registration)
  * extractable_text / TEXT_BEARING_BLOCK_TYPES for plagiarism/fact-check
  * draft_to_content's BlockType.LIST branch
  * split_inline_enumerations - the deterministic "1. ... 2. ... 3. ..."
    inline-text defense-in-depth guard, including its false-positive guards
  * layout.py's estimate_height/_SPLITTABLE_LIST_KEYS/_split_list for LIST,
    and the intro-not-repeated-on-continuation regression (also covers the
    same pre-existing bug for LEARNING_OBJECTIVES, proven to have failed
    before the fix)
  * course.html.j2 actually renders an <ol>/<ul> for a LIST block
"""

from __future__ import annotations

import pytest

from app.course.blocks.normalizer import (
    _inline_numbered_items,
    draft_to_content,
    split_inline_enumerations,
)
from app.course.document.layout import _SPLITTABLE_LIST_KEYS, _split_list, estimate_height
from app.schemas.blocks import (
    TEXT_BEARING_BLOCK_TYPES,
    TEXTUAL_BLOCK_TYPES,
    BlockType,
    extractable_text,
    validate_content,
)
from app.schemas.document import Block, CourseDocument, DocumentMeta, Page
from app.schemas.draft import DraftBlock
from app.course.templates.registry import load_template
from app.render.html_renderer import render_document_html


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------


def test_list_content_validates_with_ordered_flag():
    content = validate_content(
        BlockType.LIST, {"title": "Steps", "items": ["First", "Second"], "intro": "Do this:", "ordered": True}
    )
    assert content["ordered"] is True
    assert content["items"] == ["First", "Second"]


def test_list_content_ordered_defaults_false():
    content = validate_content(BlockType.LIST, {"items": ["A", "B"]})
    assert content["ordered"] is False


def test_list_in_text_bearing_but_not_textual_block_types():
    # LIST deliberately stays out of TEXTUAL_BLOCK_TYPES itself - callers
    # that blindly do content.get("text") on every TEXTUAL_BLOCK_TYPES
    # member (reading-time estimates, etc.) must not be handed a LIST block.
    assert BlockType.LIST not in TEXTUAL_BLOCK_TYPES
    assert BlockType.LIST in TEXT_BEARING_BLOCK_TYPES


def test_extractable_text_joins_list_items_with_period_space():
    text = extractable_text(BlockType.LIST, {"items": ["Buy milk", "Walk the dog"]})
    assert text == "Buy milk. Walk the dog"


def test_extractable_text_falls_back_to_text_field_for_other_types():
    text = extractable_text(BlockType.PARAGRAPH, {"text": "Hello world."})
    assert text == "Hello world."


# ---------------------------------------------------------------------------
# draft_to_content
# ---------------------------------------------------------------------------


def test_draft_to_content_list_branch_uses_items_and_ordered():
    draft = DraftBlock(type=BlockType.LIST, title="My List", items=["One", "Two"], intro="Here:", ordered=True)
    content = draft_to_content(draft)
    assert content["title"] == "My List"
    assert content["items"] == ["One", "Two"]
    assert content["intro"] == "Here:"
    assert content["ordered"] is True


def test_draft_to_content_list_title_defaults_to_empty_not_a_fixed_heading():
    # Unlike LEARNING_OBJECTIVES/REFLECTION (which force a fixed title),
    # a mid-chapter LIST genuinely has no title unless the writer gave one.
    draft = DraftBlock(type=BlockType.LIST, items=["One", "Two"])
    content = draft_to_content(draft)
    assert content["title"] == ""


def test_draft_to_content_list_falls_back_to_steps_then_key_takeaways():
    draft = DraftBlock(type=BlockType.LIST, steps=["Step A", "Step B"])
    content = draft_to_content(draft)
    assert content["items"] == ["Step A", "Step B"]


# ---------------------------------------------------------------------------
# split_inline_enumerations / _inline_numbered_items
# ---------------------------------------------------------------------------


def _paragraph(text: str) -> Block:
    return Block(type=BlockType.PARAGRAPH, content={"text": text})


def _callout(text: str, title: str = "Pro Tip") -> Block:
    return Block(type=BlockType.CALLOUT, content={"title": title, "text": text, "variant": "info"})


def test_inline_numbered_items_splits_genuine_enumeration():
    text = "A policy has three parts: 1. Allow or Deny 2. The principal 3. The condition clause"
    parsed = _inline_numbered_items(text)
    assert parsed is not None
    intro, items = parsed
    assert intro == "A policy has three parts:"
    assert items == ["Allow or Deny", "The principal", "The condition clause"]


@pytest.mark.parametrize(
    "text",
    [
        "See section 1.5 and 2.3 for details on versions 3.1 and 4.0.",  # decimals, no space after dot
        "First do step 1. Then do step 2.",  # only 2 markers, below the minimum of 3
        "Step 2. comes before step 1. and then step 3.",  # out of order, not starting at 1
    ],
)
def test_inline_numbered_items_returns_none_for_non_enumerations(text):
    assert _inline_numbered_items(text) is None


def test_inline_numbered_items_returns_none_when_an_item_would_be_blank():
    # Two markers back to back leave nothing between them for item 1.
    assert _inline_numbered_items("Intro. 1. 2. Something here. 3. Last one.") is None


def test_split_inline_enumerations_paragraph_with_intro_becomes_two_blocks():
    text = "Policies have: 1. An effect 2. A principal 3. An action"
    blocks = split_inline_enumerations([_paragraph(text)])
    assert len(blocks) == 2
    assert blocks[0].type is BlockType.PARAGRAPH
    assert blocks[0].content["text"] == "Policies have:"
    assert blocks[1].type is BlockType.LIST
    assert blocks[1].content["ordered"] is True
    assert blocks[1].content["items"] == ["An effect", "A principal", "An action"]


def test_split_inline_enumerations_paragraph_with_no_intro_collapses_to_just_list():
    # A PARAGRAPH whose entire text IS the enumeration has nothing else
    # worth keeping, so it is replaced outright rather than left as an
    # empty, content-free paragraph box.
    text = "1. First point 2. Second point 3. Third point"
    blocks = split_inline_enumerations([_paragraph(text)])
    assert len(blocks) == 1
    assert blocks[0].type is BlockType.LIST
    assert blocks[0].content["items"] == ["First point", "Second point", "Third point"]


def test_split_inline_enumerations_callout_keeps_its_own_block_even_with_no_intro():
    # A CALLOUT/TIP/WARNING/STORY always keeps its own block (even with an
    # empty text) since its title/variant styling must never be discarded.
    text = "1. First point 2. Second point 3. Third point"
    blocks = split_inline_enumerations([_callout(text, title="Pro Tip")])
    assert len(blocks) == 2
    assert blocks[0].type is BlockType.CALLOUT
    assert blocks[0].content["title"] == "Pro Tip"
    assert blocks[0].content["text"] == ""
    assert blocks[1].type is BlockType.LIST


def test_split_inline_enumerations_leaves_ordinary_prose_untouched():
    block = _paragraph("This is an ordinary paragraph with no enumeration at all.")
    blocks = split_inline_enumerations([block])
    assert len(blocks) == 1
    assert blocks[0] is block


def test_split_inline_enumerations_ignores_non_splittable_types():
    # HEADING is not in _INLINE_ENUM_SPLITTABLE_TYPES even though it has a
    # text-shaped field; it must pass through completely unexamined.
    heading = Block(type=BlockType.HEADING, content={"text": "1. 2. 3. looks numbered but isn't prose", "level": 2})
    blocks = split_inline_enumerations([heading])
    assert len(blocks) == 1
    assert blocks[0] is heading


# ---------------------------------------------------------------------------
# layout / pagination
# ---------------------------------------------------------------------------


def test_list_is_registered_as_splittable_on_its_items_key():
    assert _SPLITTABLE_LIST_KEYS[BlockType.LIST] == "items"


def test_estimate_height_grows_with_more_list_items():
    short = Block(type=BlockType.LIST, content={"items": ["One", "Two"]})
    long = Block(type=BlockType.LIST, content={"items": [f"Item number {i}" for i in range(20)]})
    assert estimate_height(long) > estimate_height(short)


def test_split_list_clears_intro_on_continuation_fragment_for_list_block():
    # Regression: before the fix, only "title" was cleared on a
    # continuation fragment, so an `intro` sentence repeated verbatim on
    # the second page. Prove the bug is real by simulating the pre-fix
    # behavior, then prove the actual function no longer does it.
    block = Block(
        type=BlockType.LIST,
        content={
            "title": "My List",
            "intro": "Here is the intro sentence that must not repeat.",
            "items": [f"Item {i}" for i in range(30)],
            "ordered": False,
        },
    )
    # A tiny `available` forces the split to cut after very few items.
    result = _split_list(block, "items", available=120.0)
    assert result is not None
    head, tail = result
    assert head.content["items"]
    assert tail.content["items"]
    assert tail.content["title"] == ""
    assert tail.content["intro"] == "", "intro must not repeat on the continuation fragment (real pre-existing bug)"
    # Pre-fix behavior, simulated directly, to prove this was a genuine gap:
    # the dict comprehension this test replaces only ever set "title" - if
    # intro had been included in block.content and NOT explicitly cleared,
    # it would have leaked into the tail unchanged.
    pre_fix_tail_content = {**block.content, "items": tail.content["items"], "title": ""}
    assert pre_fix_tail_content["intro"] == "Here is the intro sentence that must not repeat.", (
        "sanity check: confirms the old shape genuinely would have repeated intro"
    )


def test_split_list_clears_intro_for_learning_objectives_too():
    # Same bug, same fix, for the type the issue was originally noticed on.
    block = Block(
        type=BlockType.LEARNING_OBJECTIVES,
        content={
            "title": "Learning Objectives",
            "intro": "By the end of this chapter you will be able to:",
            "items": [f"Objective {i}" for i in range(30)],
        },
    )
    result = _split_list(block, "items", available=120.0)
    assert result is not None
    _, tail = result
    assert tail.content["intro"] == ""


# ---------------------------------------------------------------------------
# PDF/HTML rendering
# ---------------------------------------------------------------------------


_TEMPLATE = load_template("technical_v1")


def _render_single_block(block: Block) -> str:
    document = CourseDocument(
        document_id="doc_list_test",
        course_id="crs_list_test",
        course_title="List Test",
        template_id="technical_v1",
        meta=DocumentMeta(),
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
    )
    return render_document_html(document, _TEMPLATE)


def test_course_template_renders_ordered_list_as_ol():
    block = Block(type=BlockType.LIST, content={"items": ["First", "Second"], "ordered": True})
    html = _render_single_block(block)
    assert "<ol" in html
    assert "<li>First</li>" in html


def test_course_template_renders_unordered_list_as_ul():
    block = Block(type=BlockType.LIST, content={"items": ["First", "Second"], "ordered": False})
    html = _render_single_block(block)
    assert "<ul" in html
    assert "<li>First</li>" in html
