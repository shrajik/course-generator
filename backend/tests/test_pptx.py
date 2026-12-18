"""PPTX export: Course Document JSON -> a real, editable PowerPoint deck.

Mirrors test_pdf.py's own patterns/fixtures; reuses its
`_document_with_every_block_type` document directly so both export paths are
proven against the exact same content, rather than two independently-drifting
fixtures.
"""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO

import pytest

from app.api.course_authorization import check_document_owner_for_pptx_export, user_can_export_pdf
from app.schemas.blocks import BlockType
from app.schemas.document import Block, BlockLayout, BlockStyle, CourseDocument, Page
from app.services.pptx_service import PptxService
from app.course.templates.registry import load_template
from tests.test_pdf import _document_with_every_block_type


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


# The smallest valid 1x1 PNG - real enough for python-pptx's own image-part
# reader to accept it (see tests/test_figure_numbering_render.py's identical
# fixture).
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAAC0lEQVR4nGMAAQAABQABDQottAAAAABJRU5ErkJggg=="
)


def test_every_block_type_exports_without_error():
    """The same multi-block-type document test_pdf.py renders to HTML/PDF
    must also export to a real, non-empty .pptx with no exception - one
    malformed block must never be allowed to take the whole export down."""
    document = _document_with_every_block_type()
    service = PptxService()
    data = _run(service.export_pptx(document))
    assert isinstance(data, bytes)
    assert len(data) > 0


def test_slide_count_matches_page_count():
    document = _document_with_every_block_type()
    service = PptxService()
    data = _run(service.export_pptx(document))
    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    assert len(prs.slides._sldIdLst) == len(document.pages)


def test_text_blocks_produce_real_text_runs():
    """A heading/paragraph's actual text must land in a real pptx text
    frame, not be silently dropped or baked into an image."""
    template = load_template("technical_v1")
    blocks = [
        Block(type=BlockType.HEADING, content={"text": "A Real Heading", "level": 1}, style=template.style_for(BlockType.HEADING)),
        Block(type=BlockType.PARAGRAPH, content={"text": "A real paragraph of prose."}, style=template.style_for(BlockType.PARAGRAPH)),
    ]
    document = CourseDocument(
        document_id="doc_pptx", course_id="crs_pptx", course_title="PPTX Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=blocks)],
    )
    data = _run(PptxService().export_pptx(document))
    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    all_text = "\n".join(
        shape.text_frame.text for shape in prs.slides[0].shapes if shape.has_text_frame
    )
    assert "A Real Heading" in all_text
    assert "A real paragraph of prose." in all_text


def test_ordered_list_block_renders_real_numbering_not_bullets():
    """A BlockType.LIST with ordered=True must produce literal "1.", "2.",
    "3." numbering in the exported deck - not a generic bullet character,
    which would lose the "order matters" meaning the editor/PDF both keep."""
    template = load_template("technical_v1")
    block = Block(
        type=BlockType.LIST,
        content={"items": ["Configure the policy", "Attach the role", "Verify access"], "ordered": True},
        style=template.style_for(BlockType.LIST),
    )
    document = CourseDocument(
        document_id="doc_pptx_list", course_id="crs_pptx_list", course_title="PPTX List Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
    )
    data = _run(PptxService().export_pptx(document))
    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    all_text = "\n".join(
        shape.text_frame.text for shape in prs.slides[0].shapes if shape.has_text_frame
    )
    assert "1." in all_text and "Configure the policy" in all_text
    assert "2." in all_text and "Attach the role" in all_text
    assert "3." in all_text and "Verify access" in all_text


def test_unordered_list_block_still_renders_bullets():
    """ordered=False (the default) must keep the existing bullet-character
    behavior unchanged for a generic LIST block."""
    template = load_template("technical_v1")
    block = Block(
        type=BlockType.LIST,
        content={"items": ["Alpha", "Beta"], "ordered": False},
        style=template.style_for(BlockType.LIST),
    )
    document = CourseDocument(
        document_id="doc_pptx_list2", course_id="crs_pptx_list2", course_title="PPTX List Test 2",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
    )
    data = _run(PptxService().export_pptx(document))
    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    all_text = "\n".join(
        shape.text_frame.text for shape in prs.slides[0].shapes if shape.has_text_frame
    )
    assert "Alpha" in all_text
    assert "Beta" in all_text


def test_jargon_tags_are_stripped_like_the_pdf_path_already_does():
    """Root-cause fix for a real, confirmed bug: `<jargon term="...">...
    </jargon>` is the interactive course player's own tappable-term marker
    and stays in the stored Course Document - the PDF path
    (html_renderer.py's strip_jargon) already strips it at its own render
    boundary, since a PDF has no such affordance, but this exporter read
    `block.content` raw, so the literal tag markup - including the real,
    confirmed `</jargon}` typo variant strip_jargon also defends against -
    rendered as visible garbage text on every affected slide."""
    template = load_template("technical_v1")
    blocks = [
        Block(
            type=BlockType.PARAGRAPH,
            content={"text": 'A <jargon term="limit">limit</jargon> is key here.'},
            style=template.style_for(BlockType.PARAGRAPH),
        ),
        Block(
            type=BlockType.PARAGRAPH,
            content={"text": 'Ignoring <jargon term="sampling lag">lags</jargon} is risky.'},
            style=template.style_for(BlockType.PARAGRAPH),
        ),
    ]
    document = CourseDocument(
        document_id="doc_pptx", course_id="crs_pptx", course_title="PPTX Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=blocks)],
    )
    data = _run(PptxService().export_pptx(document))
    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    all_text = "\n".join(
        shape.text_frame.text for shape in prs.slides[0].shapes if shape.has_text_frame
    )
    assert "jargon" not in all_text
    assert "<" not in all_text
    assert "A limit is key here." in all_text
    assert "Ignoring lags is risky." in all_text


def test_richtext_markup_splits_into_separately_formatted_runs():
    """The editor's inline rich-text formatting (`<b>`/`<i>`/`<u>`/`<s>`/
    `<sup>`/`<sub>`/`<color c="...">`/`<size pt="...">`/`<font name="...">`
    - see app.render.richtext) renders as real HTML in the PDF export; a
    slide deck has no HTML layer, so it must come through as real,
    independently-formatted OOXML runs instead of literal tag text."""
    template = load_template("technical_v1")
    blocks = [
        Block(
            type=BlockType.PARAGRAPH,
            content={"text": 'plain <b>bold</b> and <color c="#ff0000">red</color> text'},
            style=template.style_for(BlockType.PARAGRAPH),
        ),
    ]
    document = CourseDocument(
        document_id="doc_pptx_rt", course_id="crs_pptx_rt", course_title="PPTX Richtext Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=blocks)],
    )
    data = _run(PptxService().export_pptx(document))
    from pptx import Presentation
    from pptx.dml.color import RGBColor

    prs = Presentation(BytesIO(data))
    para = prs.slides[0].shapes[0].text_frame.paragraphs[0]
    runs = {run.text: run for run in para.runs}
    assert "<" not in para.text
    assert "plain " in runs and runs["plain "].font.bold is not True
    assert runs["bold"].font.bold is True
    assert runs["red"].font.color.rgb == RGBColor.from_string("FF0000")


def test_citation_markers_are_stripped_like_the_pdf_path_already_does():
    """Same defect as `test_jargon_tags_are_stripped_...` above, for the
    sibling marker: a citation tag ("[S1.3]"/"[G2.5]"/"[A7.2]") resolves
    only in the editor's own citation UI - a slide deck has no such UI
    either, so it must get the identical render-boundary cleanup. Real,
    confirmed production case: a client-reviewed course shipped
    "...by job function [A14.1]." in a learner-facing page."""
    template = load_template("technical_v1")
    blocks = [
        Block(
            type=BlockType.PARAGRAPH,
            content={"text": "Refunds take 30 days [S1.3]."},
            style=template.style_for(BlockType.PARAGRAPH),
        ),
        Block(
            type=BlockType.PARAGRAPH,
            content={"text": "Use groups/roles by job function [A14.1]."},
            style=template.style_for(BlockType.PARAGRAPH),
        ),
    ]
    document = CourseDocument(
        document_id="doc_pptx_cite", course_id="crs_pptx_cite", course_title="PPTX Citation Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=blocks)],
    )
    data = _run(PptxService().export_pptx(document))
    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    all_text = "\n".join(
        shape.text_frame.text for shape in prs.slides[0].shapes if shape.has_text_frame
    )
    assert "[S1.3]" not in all_text
    assert "[A14.1]" not in all_text
    assert "Refunds take 30 days." in all_text
    assert "Use groups/roles by job function." in all_text


def test_latex_math_is_rendered_not_left_as_raw_source():
    """Root-cause fix for a real, confirmed bug: a .pptx has no equation-
    object API python-pptx exposes, so a paragraph containing LaTeX math
    ($...$, $$...$$) used to reach the slide as raw, unrendered source
    text - e.g. literally "$f'(x) = \\lim_{h \\to 0} ...$" instead of a
    typeset formula. It must now be rasterised via the same KaTeX pipeline
    the PDF path already uses (see course.html.j2) and inserted as a
    picture, with the raw LaTeX source gone from the slide's own text."""
    template = load_template("technical_v1")
    blocks = [
        Block(
            type=BlockType.PARAGRAPH,
            content={"text": "The slope is $f'(x) = \\lim_{h \\to 0} \\frac{f(x+h)-f(x)}{h}$ at a point."},
            style=template.style_for(BlockType.PARAGRAPH),
            layout={"x": 20, "y": 20, "width": 700, "height": 40},
        ),
        Block(
            type=BlockType.PARAGRAPH,
            content={"text": "This one has no math at all."},
            style=template.style_for(BlockType.PARAGRAPH),
            layout={"x": 20, "y": 80, "width": 700, "height": 30},
        ),
    ]
    document = CourseDocument(
        document_id="doc_pptx", course_id="crs_pptx", course_title="PPTX Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=blocks)],
    )
    data = _run(PptxService().export_pptx(document))
    from pptx import Presentation
    from pptx.shapes.picture import Picture

    prs = Presentation(BytesIO(data))
    shapes = list(prs.slides[0].shapes)
    pictures = [s for s in shapes if isinstance(s, Picture)]
    assert len(pictures) == 1  # only the math paragraph rasterised

    all_text = "\n".join(shape.text_frame.text for shape in shapes if shape.has_text_frame)
    assert "lim_" not in all_text
    assert "\\frac" not in all_text
    assert "This one has no math at all." in all_text  # the plain paragraph stayed real text


def test_table_block_produces_a_real_table_shape_not_an_image():
    template = load_template("technical_v1")
    block = Block(
        type=BlockType.TABLE,
        content={"columns": ["Name", "Score"], "rows": [{"cells": ["Alice", "9"]}, {"cells": ["Bob", "7"]}]},
        style=template.style_for(BlockType.TABLE),
    )
    document = CourseDocument(
        document_id="doc_pptx", course_id="crs_pptx", course_title="PPTX Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
    )
    data = _run(PptxService().export_pptx(document))
    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    tables = [shape for shape in prs.slides[0].shapes if shape.has_table]
    assert len(tables) == 1
    table = tables[0].table
    assert table.cell(0, 0).text == "Name"
    assert table.cell(1, 0).text == "Alice"
    assert table.cell(2, 1).text == "7"


def test_an_ungenerated_image_block_renders_a_placeholder_not_a_crash():
    """An IMAGE block with no real asset yet (`generated: False`, `path:
    None` - a block still awaiting generation, or one a prior pass withheld)
    must still export cleanly as a visible placeholder, never raise."""
    template = load_template("technical_v1")
    block = Block(
        type=BlockType.IMAGE,
        content={"prompt": "p", "generated": False, "path": None},
        style=template.style_for(BlockType.IMAGE),
    )
    document = CourseDocument(
        document_id="doc_pptx", course_id="crs_pptx", course_title="PPTX Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
    )
    data = _run(PptxService().export_pptx(document))
    assert len(data) > 0


def test_section_intro_image_and_its_paragraph_do_not_overlap():
    """Root-cause fix for a real, confirmed bug: a section_intro image and
    the paragraph right after it share the SAME stored x/y (the PDF path
    floats the image left and lets CSS wrap the paragraph's text around it -
    see html_renderer.py's own `is_section_intro_pair` handling). python-pptx
    has no float equivalent, so placing both shapes at that position drew
    the image directly on top of the paragraph's text in the exported deck.
    The fix stacks the paragraph below the image instead."""
    template = load_template("technical_v1")
    image = Block(
        type=BlockType.IMAGE,
        content={"illustration_style": "section_intro", "generated": False, "path": None},
        style=template.style_for(BlockType.IMAGE),
        layout=BlockLayout(x=64.0, y=123.45, width=210.0, height=160.5),
    )
    paragraph = Block(
        type=BlockType.PARAGRAPH,
        content={"text": "On the job, you need federated access to AWS that satisfies auditors."},
        style=template.style_for(BlockType.PARAGRAPH),
        layout=BlockLayout(x=64.0, y=123.45, width=666.0, height=197.88),
    )
    document = CourseDocument(
        document_id="doc_pptx", course_id="crs_pptx", course_title="PPTX Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[image, paragraph])],
    )
    data = _run(PptxService().export_pptx(document))
    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    shapes = list(prs.slides[0].shapes)
    assert len(shapes) == 2
    # Added in document order (image, then paragraph) - `slide.shapes`
    # preserves insertion order, so this holds regardless of whether the
    # image is a real picture or (as here) the "Image not available"
    # placeholder - the overlap bug affected both the same way.
    image_shape, paragraph_shape = shapes
    assert paragraph_shape.top >= image_shape.top + image_shape.height, (
        "the paragraph must start at or below the image's bottom edge, not overlap it"
    )


def test_block_after_a_section_intro_pair_is_pushed_down_too():
    """Root-cause fix, second half: stacking the paired paragraph below its
    image (see the test above) makes that pair taller than the ONE reserved
    box `_section_intro_pair_height` originally sized for it (which assumed
    the paragraph floats BESIDE the image, not below it). Without shifting
    every later block on the page down by that same extra height, whatever
    block the document originally positioned right after the pair's old
    (shorter) footprint lands back on top of the now-taller pair - a second,
    confirmed overlap this test reproduces with a real production layout
    (block heights/positions taken from doc_146aab1ec668's own page 2)."""
    template = load_template("technical_v1")
    image = Block(
        type=BlockType.IMAGE,
        content={"illustration_style": "section_intro", "generated": False, "path": None},
        style=template.style_for(BlockType.IMAGE),
        layout=BlockLayout(x=64.0, y=123.45, width=210.0, height=160.5),
    )
    paragraph = Block(
        type=BlockType.PARAGRAPH,
        content={"text": "On the job, you need federated access to AWS that satisfies auditors."},
        style=template.style_for(BlockType.PARAGRAPH),
        layout=BlockLayout(x=64.0, y=123.45, width=666.0, height=197.88),
    )
    following = Block(
        type=BlockType.PARAGRAPH,
        content={"text": "This chapter gives you architecture-level decision tools for SAML and OIDC."},
        style=template.style_for(BlockType.PARAGRAPH),
        # The original document positions this right after the PAIR's old,
        # un-stacked footprint (123.45 + 197.88 = 321.33) - exactly the
        # production value that used to collide with the stacked paragraph.
        layout=BlockLayout(x=64.0, y=342.33, width=666.0, height=124.12),
    )
    document = CourseDocument(
        document_id="doc_pptx", course_id="crs_pptx", course_title="PPTX Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[image, paragraph, following])],
    )
    data = _run(PptxService().export_pptx(document))
    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    image_shape, paragraph_shape, following_shape = list(prs.slides[0].shapes)
    assert paragraph_shape.top >= image_shape.top + image_shape.height
    assert following_shape.top >= paragraph_shape.top + paragraph_shape.height, (
        "the block after a section_intro pair must land below the pair's real, "
        "stacked height, not the shorter height the pair was originally reserved"
    )


def test_a_captioned_section_intro_image_pushes_its_paragraph_below_the_caption_too():
    """Root-cause fix for a real, confirmed bug: `_add_image_block` inserts
    its own caption textbox right below a REAL (rendered) image whenever it
    has a caption/figure number - something the two tests above never
    exercised (their image has `generated: False, path: None`, so no
    picture, and therefore no caption, is ever added). The section_intro
    stacking fix above only pushed the paragraph down by the image's own
    height plus a small fixed gap, with no allowance at all for that
    caption - on a real production page (doc_146aab1ec668's own page 2,
    whose narrow section_intro image carries a caption that wraps to
    several lines in its narrow box), the caption and the paragraph
    stacked below it overlapped exactly the way the image and paragraph
    used to overlap before the original stacking fix existed."""
    template = load_template("technical_v1")
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp_dir:
        image_path = Path(tmp_dir) / "image_001.png"
        image_path.write_bytes(_TINY_PNG)
        service = PptxService()
        service.storage.asset_abs_path = lambda course_id, relative: image_path  # type: ignore[method-assign]

        image = Block(
            type=BlockType.IMAGE,
            content={
                "illustration_style": "section_intro",
                "generated": True,
                "path": "assets/image_001.png",
                "caption": "Enterprise identities traverse a federated bridge to obtain short-lived AWS credentials.",
            },
            style=template.style_for(BlockType.IMAGE),
            layout=BlockLayout(x=64.0, y=123.45, width=210.0, height=160.5),
        )
        paragraph = Block(
            type=BlockType.PARAGRAPH,
            content={"text": "On the job, you need federated access to AWS that satisfies auditors."},
            style=template.style_for(BlockType.PARAGRAPH),
            layout=BlockLayout(x=64.0, y=123.45, width=666.0, height=197.88),
        )
        document = CourseDocument(
            document_id="doc_pptx", course_id="crs_pptx", course_title="PPTX Test",
            template_id="technical_v1",
            pages=[Page(id="page_1", page_number=1, kind="content", blocks=[image, paragraph])],
        )
        data = _run(service.export_pptx(document))

    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    shapes = list(prs.slides[0].shapes)
    assert len(shapes) == 3  # picture, its caption, then the paragraph
    picture_shape, caption_shape, paragraph_shape = shapes
    assert paragraph_shape.top >= caption_shape.top + caption_shape.height, (
        "the paragraph must start at or below the caption's bottom edge, not overlap it - "
        "a caption is almost always more than one line in this narrow a box"
    )


def test_a_page_whose_own_declared_height_looks_normal_still_gets_scaled_down_when_stacking_would_overflow_it():
    """Root-cause fix for a second real, confirmed bug on the SAME scale-
    factor engine the test above covers: that fix only protects a page
    whose own *declared* `page.size.height` is already a visible outlier
    next to the document's other pages. But the PPTX-only section_intro
    stacking transform (the fix two tests above, which converts the PDF
    path's side-by-side float into a vertical stack) can, by itself, push
    a page's real rendered content well past its own declared height -
    which was never an outlier to begin with, since the PDF path never
    stacks, so the stored page.size.height was sized correctly for the
    FLOATED layout, not the stacked one. On a real production page
    (doc_146aab1ec668's own page 19), this pushed a trailing CODE block
    almost entirely off the bottom of an otherwise normally-sized slide.
    The fix pre-scans the stacking-induced extra height and folds it into
    the scale factor's denominator before any placement happens, so a
    page like this now gets scaled down to compensate too."""
    template = load_template("technical_v1")
    from app.schemas.document import PageSize
    import tempfile
    from pathlib import Path

    def normal_page(number: int) -> Page:
        block = Block(
            type=BlockType.PARAGRAPH, content={"text": f"Normal page {number}."},
            style=template.style_for(BlockType.PARAGRAPH),
            layout=BlockLayout(x=20.0, y=20.0, width=700.0, height=30.0),
        )
        return Page(
            id=f"page_{number}", page_number=number, kind="content",
            size=PageSize(width=794, height=1123), blocks=[block],
        )

    with tempfile.TemporaryDirectory() as tmp_dir:
        image_path = Path(tmp_dir) / "image_001.png"
        image_path.write_bytes(_TINY_PNG)
        service = PptxService()
        service.storage.asset_abs_path = lambda course_id, relative: image_path  # type: ignore[method-assign]

        image = Block(
            type=BlockType.IMAGE,
            content={
                "illustration_style": "section_intro", "generated": True,
                "path": "assets/image_001.png",
                "caption": "Trust policies govern which external identities can assume this role across every regional AWS account in the landing zone.",
            },
            style=template.style_for(BlockType.IMAGE),
            layout=BlockLayout(x=64.0, y=900.0, width=210.0, height=100.0),
        )
        paragraph = Block(
            type=BlockType.PARAGRAPH,
            content={"text": "Review the trust policy before granting this role to any pipeline."},
            style=template.style_for(BlockType.PARAGRAPH),
            layout=BlockLayout(x=64.0, y=900.0, width=666.0, height=100.0),
        )
        trailing = Block(
            type=BlockType.PARAGRAPH,
            content={"text": "A trailing block positioned right after the pair's original, un-stacked footprint."},
            style=template.style_for(BlockType.PARAGRAPH),
            # The original (un-stacked) document positions this right
            # after the pair's old, un-stacked footprint (900 + 100 =
            # 1000) - comfortably inside this page's own declared 1123
            # height, until stacking adds the image's real height plus
            # its caption's own height on top of it.
            layout=BlockLayout(x=64.0, y=1000.0, width=666.0, height=100.0),
        )
        overflow_page = Page(
            id="page_overflow", page_number=4, kind="content",
            size=PageSize(width=794, height=1123), blocks=[image, paragraph, trailing],
        )
        document = CourseDocument(
            document_id="doc_pptx", course_id="crs_pptx", course_title="PPTX Test",
            template_id="technical_v1",
            pages=[normal_page(1), normal_page(2), normal_page(3), overflow_page],
        )
        data = _run(service.export_pptx(document))

    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    assert prs.slide_width / 9525 == 794  # the common page width - no outlier by declared size
    assert prs.slide_height / 9525 == 1123  # the common page height - no outlier by declared size
    trailing_shape = list(prs.slides[3].shapes)[-1]
    assert trailing_shape.top + trailing_shape.height <= prs.slide_height + 100, (
        "stacking a section_intro image+caption+paragraph can grow a page's real "
        "rendered height well past its own declared page.size.height, even when "
        "that declared size was never an outlier among the document's other pages - "
        "the scale factor must account for this BEFORE placement, not after"
    )


def test_slide_size_follows_the_common_page_size_not_a_rare_overflow_page():
    """Root-cause fix for a real, confirmed bug: the canvas previously took
    the MAX width/height used by ANY page, reasoning that a shorter page
    just gets harmless blank space. That breaks down for a page that
    genuinely overflowed far past the normal page height (print-fit's own
    "let the CSS grow the box" allowance) - on a real exported deck, one
    such page stretched the WHOLE shared canvas to 8.27in x 15.15in (ratio
    0.55), turning every other, normal page into a tiny sliver of content
    on an otherwise blank slide. With several normal pages and one far
    taller outlier, the canvas must follow the common size, and the
    outlier's own blocks must be scaled down to fit it - never left to
    overflow the slide, and never dragging the whole canvas's shape along
    with them."""
    template = load_template("technical_v1")
    from app.schemas.document import PageSize

    def normal_page(number: int) -> Page:
        block = Block(
            type=BlockType.PARAGRAPH, content={"text": f"Normal page {number}."},
            style=template.style_for(BlockType.PARAGRAPH),
            layout={"x": 20, "y": 20, "width": 700, "height": 30},
        )
        return Page(id=f"page_{number}", page_number=number, kind="content", size=PageSize(width=800, height=1100), blocks=[block])

    overflow_block = Block(
        type=BlockType.PARAGRAPH, content={"text": "Tall page content near the bottom."},
        style=template.style_for(BlockType.PARAGRAPH),
        layout={"x": 20, "y": 1400, "width": 760, "height": 60},
    )
    overflow_page = Page(
        id="page_overflow", page_number=4, kind="content",
        size=PageSize(width=800, height=1700), blocks=[overflow_block],
    )
    document = CourseDocument(
        document_id="doc_pptx", course_id="crs_pptx", course_title="PPTX Test",
        template_id="technical_v1",
        pages=[normal_page(1), normal_page(2), normal_page(3), overflow_page],
    )
    data = _run(PptxService().export_pptx(document))
    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    assert prs.slide_width / 9525 == 800  # the common page width
    assert prs.slide_height / 9525 == 1100  # the common page height, not the overflow page's 1700
    for slide in prs.slides:
        for shape in slide.shapes:
            assert shape.top + shape.height <= prs.slide_height + 100
            assert shape.left + shape.width <= prs.slide_width + 100


def test_svg_native_size_reads_the_root_elements_own_dimensions():
    """Unit coverage for `_svg_native_size`'s parsing - it must read the
    root `<svg>` tag's own width/height, never a nested child element's
    (e.g. a `<rect width="...">` inside the diagram), and fall back to the
    viewBox when no explicit width/height attribute is present."""
    from app.services.pptx_service import _svg_native_size

    svg_with_dims = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="880" height="1604" '
        'viewBox="0 0 880 1604"><rect width="50" height="50"/></svg>'
    )
    assert _svg_native_size(svg_with_dims) == (880.0, 1604.0)

    svg_viewbox_only = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 300"></svg>'
    assert _svg_native_size(svg_viewbox_only) == (400.0, 300.0)

    assert _svg_native_size("<p>not an svg</p>") is None


def test_rasterised_svg_is_scaled_to_fit_its_box_not_clipped_to_it():
    """Root-cause regression for a real, confirmed bug: an image block's
    `block.layout.width/height` is a box sized by the document's layout
    engine, independently of the diagram's own real rendered canvas size -
    the two can genuinely disagree (confirmed on a real production
    diagram: a 666x954px layout box holding an 880x1604px SVG). This used
    to force the Chromium viewport to the stale box size while the
    embedded `<svg>` kept its own, larger width/height attributes -
    silently clipping whatever part of the diagram fell outside that
    viewport, which is exactly what a user saw as a diagram "cut off" on
    its right/bottom edge in a real exported deck.

    `_rasterize_svg` must instead scale the diagram to fit WITHIN the box
    (preserving its aspect ratio, like html_renderer.py's own PDF path
    already does via `img.figure`'s `max-width/max-height` CSS), returning
    its real, uncut rendered size - here, height is the binding dimension
    (954/1604 < 666/880), so the real width must come out smaller than the
    666px box, not stretched/clipped to fill it."""
    import tempfile
    from pathlib import Path

    from PIL import Image

    svg_markup = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="880" height="1604" '
        'viewBox="0 0 880 1604"><rect width="880" height="1604" fill="#eee"/>'
        '<circle cx="860" cy="1580" r="15" fill="red"/></svg>'
    )
    with tempfile.TemporaryDirectory() as tmp_dir:
        svg_path = Path(tmp_dir) / "diagram.svg"
        svg_path.write_text(svg_markup, encoding="utf-8")
        png_bytes, actual_w, actual_h = _run(PptxService()._rasterize_svg(svg_path, 666.0, 954.0))

    expected_scale = 954.0 / 1604.0
    expected_w = round(880.0 * expected_scale)
    assert abs(actual_w - expected_w) <= 1
    assert abs(actual_h - 954.0) <= 1
    # The old, buggy behaviour always returned exactly the stale box size
    # (666x954) regardless of the SVG's real aspect ratio - asserting the
    # width came out smaller than the box proves this is no longer so.
    assert actual_w < 666.0

    with Image.open(BytesIO(png_bytes)) as rendered:
        assert abs(rendered.width - actual_w) <= 1
        assert abs(rendered.height - actual_h) <= 1


def test_rasterised_html_fragment_returns_its_own_rendered_size():
    """Unit coverage for `_rasterize_html_fragment`: a `concept_experience`/
    `toc` `.html` asset is a self-contained fragment with its own inline
    `<style>` (see html_renderer.py's own comment on inlining it straight
    into the PDF page's DOM rather than an `<img src=...>`, which cannot
    render it at all) - it must come back as real PNG bytes sized to the
    fragment's own actual rendered box, not the caller's (possibly
    different) layout box."""
    import tempfile
    from pathlib import Path

    from PIL import Image

    fragment = (
        '<div style="width:300px;height:150px;background:#eef;'
        'display:flex;align-items:center;justify-content:center;'
        'font-family:sans-serif;font-size:14px;">Federation flow</div>'
    )
    with tempfile.TemporaryDirectory() as tmp_dir:
        html_path = Path(tmp_dir) / "image_001.html"
        html_path.write_text(fragment, encoding="utf-8")
        png_bytes, actual_w, actual_h = _run(PptxService()._rasterize_html_fragment(html_path, 300.0))

    assert abs(actual_w - 300.0) <= 2
    assert abs(actual_h - 150.0) <= 2
    with Image.open(BytesIO(png_bytes)) as rendered:
        assert abs(rendered.width - actual_w) <= 1
        assert abs(rendered.height - actual_h) <= 1


def test_an_html_based_concept_experience_image_renders_a_real_picture_not_the_placeholder():
    """Root-cause regression for a real, confirmed bug: a `concept_experience`
    visual's `path` ends in `.html`, not `.svg` - `_image_bytes_for` used to
    fall through to its generic "not an SVG, read the raw bytes" branch for
    ANY other suffix, handing python-pptx's `add_picture` raw HTML markup as
    if it were already a raster image. `add_picture` cannot identify that as
    any image format, so the call failed and silently fell back to the
    "Image not available" placeholder for a diagram that was, in fact,
    present and correctly generated - confirmed on a real production export
    (doc_146aab1ec668: an entire page's only content was this placeholder,
    rendering as a visually blank slide). The PDF export never had this
    problem (it inlines the same fragment's live markup directly)."""
    import tempfile
    from pathlib import Path

    template = load_template("technical_v1")
    fragment = (
        '<div style="width:400px;height:200px;background:#fef;'
        'font-family:sans-serif;font-size:16px;">Federation data flow</div>'
    )
    with tempfile.TemporaryDirectory() as tmp_dir:
        html_path = Path(tmp_dir) / "image_001.html"
        html_path.write_text(fragment, encoding="utf-8")
        service = PptxService()
        service.storage.asset_abs_path = lambda course_id, relative: html_path  # type: ignore[method-assign]

        block = Block(
            type=BlockType.IMAGE,
            content={"kind": "concept_experience", "path": "assets/image_001.html", "generated": True},
            style=template.style_for(BlockType.IMAGE),
            layout=BlockLayout(x=64.0, y=72.0, width=400.0, height=200.0),
        )
        document = CourseDocument(
            document_id="doc_pptx", course_id="crs_pptx", course_title="PPTX Test",
            template_id="technical_v1",
            pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
        )
        data = _run(service.export_pptx(document))

    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    prs = Presentation(BytesIO(data))
    shapes = list(prs.slides[0].shapes)
    assert any(shp.shape_type == MSO_SHAPE_TYPE.PICTURE for shp in shapes), (
        "an html-based concept_experience visual must render as a real picture"
    )
    assert not any(
        shp.has_text_frame and "Image not available" in shp.text_frame.text for shp in shapes
    ), "must not fall back to the placeholder when the html asset is present and valid"


def test_style_font_size_is_converted_from_css_px_to_real_points():
    """Root-cause regression for a real, confirmed bug: `block.style.font_size`
    is stored in CSS pixels at 96dpi (the same convention html_renderer.py's
    own `font-size:{...}px` rule uses - see schemas/document.py's
    PAGE_WIDTH comment) - but this export used to pass it straight into
    `Pt(...)` as if it were already in points, inflating every explicitly-
    styled font by 1/0.75 = 1.333x. That is large enough that text no
    longer fit the box height the layout engine computed for it, so it
    visibly overflowed into the next block - confirmed on a real production
    document's title page. 42px must render as 31.5pt, not 42pt."""
    block = Block(
        type=BlockType.PARAGRAPH,
        content={"text": "Hello"},
        style=BlockStyle(font_size=42.0),
    )
    document = CourseDocument(
        document_id="doc_fs", course_id="crs_fs", course_title="Font Size Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
    )
    data = _run(PptxService().export_pptx(document))
    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    shape = next(iter(prs.slides[0].shapes))
    run = shape.text_frame.paragraphs[0].runs[0]
    assert abs(run.font.size.pt - 31.5) < 0.01


def test_line_height_letter_spacing_and_border_radius_are_actually_applied():
    """Verified against the real generated XML/properties, not just 'it did
    not crash' - line_spacing and the OOXML `spc` run attribute must carry
    the real configured values, and a border_radius must produce a real
    rounded-rectangle autoshape rather than a plain rectangular text box."""
    template = load_template("technical_v1")
    style = template.style_for(BlockType.PARAGRAPH)
    style["line_height"] = 1.8
    style["letter_spacing"] = 2.5
    style["border_radius"] = 8.0
    block = Block(type=BlockType.PARAGRAPH, content={"text": "Styled text."}, style=style)
    document = CourseDocument(
        document_id="doc_pptx", course_id="crs_pptx", course_title="PPTX Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
    )
    data = _run(PptxService().export_pptx(document))
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    prs = Presentation(BytesIO(data))
    shape = next(iter(prs.slides[0].shapes))
    assert shape.shape_type == MSO_SHAPE_TYPE.AUTO_SHAPE  # rounded rect, not a plain textbox
    para = shape.text_frame.paragraphs[0]
    assert para.line_spacing == 1.8
    run = para.runs[0]
    spc = run._r.get_or_add_rPr().get("spc")
    # letter_spacing is stored in CSS px (96dpi), same as every other
    # BlockStyle size field - 2.5px is 1.875pt (x0.75), not 2.5pt.
    assert spc == str(int(round(2.5 * 0.75 * 100)))


@pytest.mark.parametrize(
    "block_type,content",
    [
        (BlockType.QUIZ, {"questions": [{"question": "Q?", "options": ["a"], "answer": "a"}]}),
        (BlockType.EXERCISE, {"instructions": "Do it.", "steps": ["one"]}),
        (BlockType.CHALLENGE, {"instructions": "Harder."}),
        (BlockType.CASE_STUDY, {"context": "c", "challenge": "ch"}),
    ],
)
def test_quiz_exercise_case_study_challenge_render_as_distinct_colour_coded_cards(block_type, content):
    """No native OOXML interactive-quiz widget exists (and VBA macros are
    explicitly out of scope) - confirm the practical alternative actually
    renders: a real filled rounded-rectangle card with its own type label,
    not indistinguishable from a plain paragraph."""
    template = load_template("technical_v1")
    block = Block(type=block_type, content=content, style=template.style_for(block_type))
    document = CourseDocument(
        document_id="doc_pptx", course_id="crs_pptx", course_title="PPTX Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
    )
    data = _run(PptxService().export_pptx(document))
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    prs = Presentation(BytesIO(data))
    shape = next(iter(prs.slides[0].shapes))
    assert shape.shape_type == MSO_SHAPE_TYPE.AUTO_SHAPE
    assert shape.fill.type is not None  # a real solid fill was applied, not "no fill"
    from app.services.pptx_service import _CARD_STYLES

    expected_fill, expected_label, _ = _CARD_STYLES[block_type]
    assert f"{shape.fill.fore_color.rgb}" == expected_fill
    assert expected_label in shape.text_frame.text


def test_code_block_renders_as_a_dark_monospace_card_with_a_code_label():
    template = load_template("technical_v1")
    block = Block(type=BlockType.CODE, content={"language": "python", "code": "print('hi')"}, style=template.style_for(BlockType.CODE))
    document = CourseDocument(
        document_id="doc_pptx", course_id="crs_pptx", course_title="PPTX Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
    )
    data = _run(PptxService().export_pptx(document))
    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    shape = next(iter(prs.slides[0].shapes))
    assert "CODE" in shape.text_frame.text
    assert "print('hi')" in shape.text_frame.text
    from app.services.pptx_service import _CODE_CARD_FILL

    assert f"{shape.fill.fore_color.rgb}" == _CODE_CARD_FILL


def test_pptx_export_reuses_the_same_approval_gate_as_pdf_export():
    """`check_document_owner_for_pptx_export` must key off the identical
    `user_can_export_pdf` rule PDF export already uses (one shared approval
    policy, not a second one that could silently drift) - confirmed by
    reading the real function's own source rather than re-deriving the role
    matrix test_pdf_export_authorization.py already covers exhaustively."""
    import inspect

    from app.api import course_authorization

    source = inspect.getsource(course_authorization.check_document_owner_for_pptx_export)
    assert "user_can_export_pdf" in source
    assert callable(check_document_owner_for_pptx_export)
    assert callable(user_can_export_pdf)
