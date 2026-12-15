"""A citation marker ("[S1.3]"/"[G2.5]"/"[A7.2]") must never reach a learner-
facing export (PDF/HTML or PPTX).

The marker is a *content* feature: it resolves into a clickable, labelled
badge only in the interactive editor's own citation UI (frontend/src/
components/blocks/CitationBadge.tsx, frontend/src/lib/editor/citations.ts).
A static export has no such UI and would otherwise show the raw bracket
text verbatim - the real, confirmed production case this fixes: a client-
reviewed course shipped "...by job function [A14.1]." in a "Pro tip"
callout, and the client asked "What is A14.1?".

The contract these tests pin down (mirrors test_jargon_stripping.py's own
shape for the sibling marker):
* the marker is stripped at the render boundary, together with the single
  leading space that normally precedes it;
* the stored Course Document keeps its markers, so the editor's own
  citation UI still works.
"""

from __future__ import annotations

import pytest

from app.course.templates.registry import load_template
from app.render.html_renderer import render_document_html, strip_citation_markers
from app.schemas.blocks import BlockType
from app.schemas.document import Block, BlockMeta, CourseDocument, DocumentMeta, Page, PageSize


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Refunds take 30 days [S1.3].", "Refunds take 30 days."),
        (
            "Use groups/roles to manage permissions by job function [A14.1].",
            "Use groups/roles to manage permissions by job function.",
        ),
        ("All claims need sign-off [G2.5].", "All claims need sign-off."),
        ("No marker here at all.", "No marker here at all."),
    ],
)
def test_strip_citation_markers_removes_the_marker_and_its_leading_space(raw: str, expected: str) -> None:
    assert strip_citation_markers(raw) == expected


def test_strip_citation_markers_walks_nested_content() -> None:
    content = {
        "text": "See the policy [S1.3].",
        "items": ["First claim [G2.5].", "Second claim, no marker."],
        "rows": [{"cells": ["Cell one [A7.2]", "Cell two"]}],
    }
    cleaned = strip_citation_markers(content)
    assert cleaned == {
        "text": "See the policy.",
        "items": ["First claim.", "Second claim, no marker."],
        "rows": [{"cells": ["Cell one", "Cell two"]}],
    }


def test_strip_citation_markers_does_not_mutate_its_input() -> None:
    content = {"text": "A claim [S1.3]."}
    strip_citation_markers(content)
    assert content["text"] == "A claim [S1.3]."


def _document(blocks: list[Block]) -> CourseDocument:
    return CourseDocument(
        document_id="doc_citation",
        course_id="crs_citation",
        course_title="IAM Fundamentals",
        template_id="non_technical_v1",
        meta=DocumentMeta(audience="Professionals"),
        pages=[Page(id="page_1", page_number=1, kind="content", size=PageSize(), blocks=blocks)],
    )


def test_rendered_html_carries_no_citation_markup() -> None:
    """Every block type that can carry text, in one render - mirrors
    test_jargon_stripping.py's own `test_rendered_html_carries_no_jargon_
    markup` for the sibling marker."""
    blocks = [
        Block(
            id="block_head01",
            type=BlockType.HEADING,
            content={"text": "Core definitions [S1.1]", "level": 2},
            meta=BlockMeta(),
        ),
        Block(
            id="block_para01",
            type=BlockType.PARAGRAPH,
            content={"text": "Use groups/roles to manage permissions by job function [A14.1]."},
            meta=BlockMeta(),
        ),
        Block(
            id="block_obj001",
            type=BlockType.LEARNING_OBJECTIVES,
            content={"items": ["Explain least privilege [G2.5]."]},
            meta=BlockMeta(),
        ),
        Block(
            id="block_tbl001",
            type=BlockType.TABLE,
            content={
                "columns": ["Step", "Proof"],
                "rows": [{"cells": ["Protect [S1.3]", "Calendar hold"]}],
                "caption": "Weekly review ritual [G2.1].",
            },
            meta=BlockMeta(),
        ),
        Block(
            id="block_img001",
            type=BlockType.IMAGE,
            content={
                "path": "assets/image_001.svg",
                "caption": "Access flow overview [A3.2].",
            },
            meta=BlockMeta(),
        ),
    ]
    html = render_document_html(_document(blocks), load_template("non_technical_v1"))

    for marker in ("[S1.1]", "[A14.1]", "[G2.5]", "[S1.3]", "[G2.1]", "[A3.2]"):
        assert marker not in html

    # The surrounding prose survives untouched.
    for text in ("Core definitions", "job function", "least privilege", "Protect", "Calendar hold"):
        assert text in html


def test_rendering_leaves_the_source_document_untouched() -> None:
    """Rendering is a projection: the editor's citation UI still needs
    these markers."""
    tagged = "Refunds take 30 days [S1.3]."
    block = Block(
        id="block_para02",
        type=BlockType.PARAGRAPH,
        content={"text": tagged},
        meta=BlockMeta(),
    )
    document = _document([block])
    render_document_html(document, load_template("non_technical_v1"))
    assert document.pages[0].blocks[0].content["text"] == tagged
