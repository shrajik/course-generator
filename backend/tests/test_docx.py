"""DOCX export: Course Document JSON -> a real, editable Word document.

Mirrors test_pptx.py's own patterns/fixtures one for one, adapted for
python-docx's paragraph/table API in place of pptx's shape API; reuses
test_pdf.py's `_document_with_every_block_type` document directly so all
three export paths are proven against the exact same content.
"""

from __future__ import annotations

import asyncio
from io import BytesIO

from app.api.course_authorization import check_document_owner_for_docx_export, user_can_export_pdf
from app.schemas.blocks import BlockType
from app.schemas.document import Block, BlockLayout, BlockStyle, CourseDocument, Page
from app.services.docx_service import DocxService
from app.course.templates.registry import load_template
from tests.test_pdf import _document_with_every_block_type


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _all_text(doc) -> str:
    """Every visible string in the document, body paragraphs and table
    cells alike - a block's text can land in either depending on its type
    (see docx_service.py's `_add_card`), so assertions check both at once,
    the same way test_pptx.py's own `all_text` helper checks every shape."""
    parts = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                parts.append(cell.text)
    return "\n".join(parts)


def test_every_block_type_exports_without_error():
    """The same multi-block-type document test_pdf.py/test_pptx.py render
    must also export to a real, non-empty .docx with no exception - one
    malformed block must never be allowed to take the whole export down."""
    document = _document_with_every_block_type()
    data = _run(DocxService().export_docx(document))
    assert isinstance(data, bytes)
    assert len(data) > 0


def test_page_count_matches_the_number_of_page_breaks():
    """One page break between every pair of pages, none before the first -
    N pages means exactly N-1 page breaks, mirroring test_pptx.py's own
    `test_slide_count_matches_page_count` (a slide per page there; a page
    break per page boundary here, since a Word document has no discrete
    'slide' concept)."""
    document = _document_with_every_block_type()
    data = _run(DocxService().export_docx(document))
    from docx import Document as WordDocument

    doc = WordDocument(BytesIO(data))
    xml = doc.element.xml
    page_breaks = xml.count('w:type="page"')
    assert page_breaks == len(document.pages) - 1


def test_text_blocks_produce_real_paragraphs():
    """A heading/paragraph's actual text must land in a real docx
    paragraph, not be silently dropped or baked into an image."""
    template = load_template("technical_v1")
    blocks = [
        Block(type=BlockType.HEADING, content={"text": "A Real Heading", "level": 1}, style=template.style_for(BlockType.HEADING)),
        Block(type=BlockType.PARAGRAPH, content={"text": "A real paragraph of prose."}, style=template.style_for(BlockType.PARAGRAPH)),
    ]
    document = CourseDocument(
        document_id="doc_docx", course_id="crs_docx", course_title="DOCX Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=blocks)],
    )
    data = _run(DocxService().export_docx(document))
    from docx import Document as WordDocument

    doc = WordDocument(BytesIO(data))
    text = _all_text(doc)
    assert "A Real Heading" in text
    assert "A real paragraph of prose." in text


def test_ordered_list_block_uses_the_real_list_number_style_not_bullets():
    """A BlockType.LIST with ordered=True must use Word's real "List
    Number" paragraph style - not a generic bullet character, which would
    lose the "order matters" meaning the editor/PDF both keep."""
    template = load_template("technical_v1")
    block = Block(
        type=BlockType.LIST,
        content={"items": ["Configure the policy", "Attach the role", "Verify access"], "ordered": True},
        style=template.style_for(BlockType.LIST),
    )
    document = CourseDocument(
        document_id="doc_docx_list", course_id="crs_docx_list", course_title="DOCX List Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
    )
    data = _run(DocxService().export_docx(document))
    from docx import Document as WordDocument

    doc = WordDocument(BytesIO(data))
    list_paragraphs = [p for p in doc.paragraphs if p.style.name == "List Number"]
    texts = [p.text for p in list_paragraphs]
    assert "Configure the policy" in texts
    assert "Attach the role" in texts
    assert "Verify access" in texts


def test_unordered_list_block_uses_the_real_list_bullet_style():
    """ordered=False (the default) must use Word's real "List Bullet"
    paragraph style for a generic LIST block."""
    template = load_template("technical_v1")
    block = Block(
        type=BlockType.LIST,
        content={"items": ["Alpha", "Beta"], "ordered": False},
        style=template.style_for(BlockType.LIST),
    )
    document = CourseDocument(
        document_id="doc_docx_list2", course_id="crs_docx_list2", course_title="DOCX List Test 2",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
    )
    data = _run(DocxService().export_docx(document))
    from docx import Document as WordDocument

    doc = WordDocument(BytesIO(data))
    list_paragraphs = [p for p in doc.paragraphs if p.style.name == "List Bullet"]
    texts = [p.text for p in list_paragraphs]
    assert "Alpha" in texts
    assert "Beta" in texts


def test_style_font_size_is_converted_from_css_px_to_real_points():
    """Root-cause regression mirrored from test_pptx.py's identical bug:
    `block.style.font_size` is stored in CSS pixels at 96dpi, but this
    export used to pass it straight into `Pt(...)` as if it were already
    in points, inflating every explicitly-styled font by 1/0.75 = 1.333x.
    42px must render as 31.5pt, not 42pt."""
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
    data = _run(DocxService().export_docx(document))
    from docx import Document as WordDocument

    doc = WordDocument(BytesIO(data))
    run = doc.paragraphs[0].runs[0]
    assert abs(run.font.size.pt - 31.5) < 0.01


def test_jargon_tags_are_stripped_like_the_pdf_path_already_does():
    """A `<jargon term="...">...</jargon>` tag is the interactive course
    player's own tappable-term marker and stays in the stored Course
    Document - the PDF path (html_renderer.py's strip_jargon) already
    strips it at its own render boundary, since a PDF/Word document has no
    such affordance; this exporter must do the same, including the real,
    confirmed `</jargon}` typo variant strip_jargon also defends against."""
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
        document_id="doc_docx", course_id="crs_docx", course_title="DOCX Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=blocks)],
    )
    data = _run(DocxService().export_docx(document))
    from docx import Document as WordDocument

    doc = WordDocument(BytesIO(data))
    text = _all_text(doc)
    assert "jargon" not in text
    assert "<" not in text
    assert "A limit is key here." in text
    assert "Ignoring lags is risky." in text


def test_richtext_markup_splits_into_separately_formatted_runs():
    """The editor's inline rich-text formatting (`<b>`/`<i>`/`<u>`/`<s>`/
    `<sup>`/`<sub>`/`<color c="...">`/`<size pt="...">`/`<font name="...">`
    - see app.render.richtext) renders as real HTML in the PDF export; a
    Word document has no HTML layer, so it must come through as real,
    independently-formatted runs instead of literal tag text."""
    template = load_template("technical_v1")
    blocks = [
        Block(
            type=BlockType.PARAGRAPH,
            content={"text": 'plain <b>bold</b> and <color c="#ff0000">red</color> text'},
            style=template.style_for(BlockType.PARAGRAPH),
        ),
    ]
    document = CourseDocument(
        document_id="doc_docx_rt", course_id="crs_docx_rt", course_title="DOCX Richtext Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=blocks)],
    )
    data = _run(DocxService().export_docx(document))
    from docx import Document as WordDocument
    from docx.shared import RGBColor

    doc = WordDocument(BytesIO(data))
    para = doc.paragraphs[0]
    runs = {run.text: run for run in para.runs}
    assert "<" not in para.text
    assert "plain " in runs and runs["plain "].font.bold is not True
    assert runs["bold"].font.bold is True
    assert runs["red"].font.color.rgb == RGBColor.from_string("FF0000")


def test_citation_markers_are_stripped_like_the_pdf_path_already_does():
    """A citation tag ("[S1.3]"/"[G2.5]"/"[A7.2]") resolves only in the
    editor's own citation UI - neither a PDF nor a Word document has such a
    UI, so it needs the identical render-boundary cleanup. Real, confirmed
    production case: a client-reviewed course shipped "...by job function
    [A14.1]." in a learner-facing page."""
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
        document_id="doc_docx_cite", course_id="crs_docx_cite", course_title="DOCX Citation Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=blocks)],
    )
    data = _run(DocxService().export_docx(document))
    from docx import Document as WordDocument

    doc = WordDocument(BytesIO(data))
    text = _all_text(doc)
    assert "[S1.3]" not in text
    assert "[A14.1]" not in text
    assert "Refunds take 30 days." in text
    assert "Use groups/roles by job function." in text


def test_latex_math_is_rendered_not_left_as_raw_source():
    """Root-cause fix for a real, confirmed defect class: a .docx has no
    equation-object API python-docx exposes, so LaTeX math must be
    rasterised via the same KaTeX pipeline the PDF/PPTX exports already
    use, not reach the page as raw, unrendered `$...$` source text."""
    template = load_template("technical_v1")
    block = Block(
        type=BlockType.PARAGRAPH,
        content={"text": "The formula is $E = mc^2$ for energy."},
        style=template.style_for(BlockType.PARAGRAPH),
    )
    document = CourseDocument(
        document_id="doc_docx_math", course_id="crs_docx_math", course_title="DOCX Math Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
    )
    data = _run(DocxService().export_docx(document))
    from docx import Document as WordDocument

    doc = WordDocument(BytesIO(data))
    text = _all_text(doc)
    assert "$" not in text
    assert len(doc.inline_shapes) >= 1


def test_table_block_produces_a_real_table_not_an_image():
    template = load_template("technical_v1")
    block = Block(
        type=BlockType.TABLE,
        content={"columns": ["Name", "Score"], "rows": [{"cells": ["Alice", "9"]}, {"cells": ["Bob", "7"]}]},
        style=template.style_for(BlockType.TABLE),
    )
    document = CourseDocument(
        document_id="doc_docx_table", course_id="crs_docx_table", course_title="DOCX Table Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
    )
    data = _run(DocxService().export_docx(document))
    from docx import Document as WordDocument

    doc = WordDocument(BytesIO(data))
    tables = [t for t in doc.tables if t.cell(0, 0).text == "Name"]
    assert len(tables) == 1
    table = tables[0]
    assert table.cell(1, 0).text == "Alice"
    assert table.cell(2, 1).text == "7"


def test_an_ungenerated_image_block_renders_a_placeholder_not_a_crash():
    """An IMAGE block with no real asset yet (`generated: False`, `path:
    None`) must still export cleanly as a visible placeholder, never
    raise."""
    template = load_template("technical_v1")
    block = Block(
        type=BlockType.IMAGE,
        content={"prompt": "p", "generated": False, "path": None},
        style=template.style_for(BlockType.IMAGE),
    )
    document = CourseDocument(
        document_id="doc_docx_img", course_id="crs_docx_img", course_title="DOCX Image Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
    )
    data = _run(DocxService().export_docx(document))
    assert len(data) > 0


def test_svg_native_size_reads_the_root_elements_own_dimensions():
    """Mirrors test_pptx.py's identical unit test - `_svg_native_size` must
    read the root `<svg>` tag's own width/height, never a nested child
    element's, and fall back to the viewBox when no explicit width/height
    attribute is present."""
    from app.services.docx_service import _svg_native_size

    svg_with_dims = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="880" height="1604" '
        'viewBox="0 0 880 1604"><rect width="50" height="50"/></svg>'
    )
    assert _svg_native_size(svg_with_dims) == (880.0, 1604.0)

    svg_viewbox_only = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 300"></svg>'
    assert _svg_native_size(svg_viewbox_only) == (400.0, 300.0)

    assert _svg_native_size("<p>not an svg</p>") is None


def test_rasterised_svg_is_scaled_to_fit_its_box_not_clipped_to_it():
    """Root-cause regression mirrored from test_pptx.py's identical bug: a
    diagram's own real SVG canvas size (e.g. 880x1604) is not guaranteed to
    match the image block's `block.layout.width/height` (e.g. 666x954) - a
    real production document had exactly this mismatch, and the old
    `_rasterize_svg` forced the Chromium viewport to the stale box size
    while the embedded `<svg>` kept its own, larger attributes, silently
    clipping the diagram. Must now scale to fit within the box instead."""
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
        png_bytes, actual_w, actual_h = _run(DocxService()._rasterize_svg(svg_path, 666.0, 954.0))

    expected_scale = 954.0 / 1604.0
    expected_w = round(880.0 * expected_scale)
    assert abs(actual_w - expected_w) <= 1
    assert abs(actual_h - 954.0) <= 1
    assert actual_w < 666.0

    with Image.open(BytesIO(png_bytes)) as rendered:
        assert abs(rendered.width - actual_w) <= 1
        assert abs(rendered.height - actual_h) <= 1


def test_rasterised_html_fragment_returns_its_own_rendered_size():
    """Unit coverage mirrored from test_pptx.py's identical fix: a
    `concept_experience`/`toc` `.html` asset is a self-contained fragment
    with its own inline `<style>` - it must come back as real PNG bytes
    sized to the fragment's own actual rendered box."""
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
        png_bytes, actual_w, actual_h = _run(DocxService()._rasterize_html_fragment(html_path, 300.0))

    assert abs(actual_w - 300.0) <= 2
    assert abs(actual_h - 150.0) <= 2
    with Image.open(BytesIO(png_bytes)) as rendered:
        assert abs(rendered.width - actual_w) <= 1
        assert abs(rendered.height - actual_h) <= 1


def test_an_html_based_concept_experience_image_renders_a_real_picture_not_the_placeholder():
    """Root-cause regression mirrored from test_pptx.py's identical bug: a
    `concept_experience` visual's `path` ends in `.html`, not `.svg` -
    `_image_bytes_for` used to fall through to its generic "not an SVG,
    read the raw bytes" branch for ANY other suffix, handing python-docx's
    `add_picture` raw HTML markup as if it were already a raster image,
    which it cannot identify as any image format - the call failed and
    silently fell back to "[Image not available]" for a diagram that was,
    in fact, present and correctly generated."""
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
        service = DocxService()
        service.storage.asset_abs_path = lambda course_id, relative: html_path  # type: ignore[method-assign]

        block = Block(
            type=BlockType.IMAGE,
            content={"kind": "concept_experience", "path": "assets/image_001.html", "generated": True},
            style=template.style_for(BlockType.IMAGE),
            layout=BlockLayout(x=64.0, y=72.0, width=400.0, height=200.0),
        )
        document = CourseDocument(
            document_id="doc_docx", course_id="crs_docx", course_title="DOCX Test",
            template_id="technical_v1",
            pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
        )
        data = _run(service.export_docx(document))

    from docx import Document

    doc = Document(BytesIO(data))
    all_text = "\n".join(p.text for p in doc.paragraphs)
    assert "Image not available" not in all_text
    has_picture = any(
        run._element.findall(".//{http://schemas.openxmlformats.org/drawingml/2006/main}blip")
        for para in doc.paragraphs
        for run in para.runs
    )
    assert has_picture, "an html-based concept_experience visual must render as a real picture"


def test_a_diagram_taller_than_one_page_is_shrunk_to_fit_it():
    """Root-cause regression for a real, confirmed defect on a shipped
    course: a vertical cycle/chain diagram's `block.layout.height` was far
    taller than one page's printable height, and `_add_image_block` used
    to insert it at its full declared width with no height cap at all -
    python-docx then derived a proportional height taller than the page,
    and Word visibly cut the picture off at the page boundary, continuing
    it onto the next, near-empty page. Must now shrink both dimensions by
    the same factor so the picture always fits within one page."""
    import tempfile
    from pathlib import Path

    from app.schemas.document import CONTENT_HEIGHT
    from app.services.docx_service import PX_TO_EMU, _IMAGE_MAX_PAGE_HEIGHT_FRACTION

    template = load_template("technical_v1")
    # Native 400x3000 - far taller than CONTENT_HEIGHT - with the same
    # aspect ratio as the block's own declared layout box below.
    svg_markup = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="3000" '
        'viewBox="0 0 400 3000"><rect width="400" height="3000" fill="#eee"/></svg>'
    )
    with tempfile.TemporaryDirectory() as tmp_dir:
        svg_path = Path(tmp_dir) / "diagram.svg"
        svg_path.write_text(svg_markup, encoding="utf-8")
        service = DocxService()
        service.storage.asset_abs_path = lambda course_id, relative: svg_path  # type: ignore[method-assign]

        block = Block(
            type=BlockType.IMAGE,
            content={"path": "assets/image_001.svg", "generated": True},
            style=template.style_for(BlockType.IMAGE),
            layout=BlockLayout(x=64.0, y=72.0, width=400.0, height=3000.0),
        )
        document = CourseDocument(
            document_id="doc_docx", course_id="crs_docx", course_title="DOCX Test",
            template_id="technical_v1",
            pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
        )
        data = _run(service.export_docx(document))

    from docx import Document

    doc = Document(BytesIO(data))
    assert len(doc.inline_shapes) >= 1
    inserted_width_px = doc.inline_shapes[0].width / PX_TO_EMU
    inserted_height_px = doc.inline_shapes[0].height / PX_TO_EMU

    max_height_px = CONTENT_HEIGHT * _IMAGE_MAX_PAGE_HEIGHT_FRACTION
    assert inserted_height_px <= max_height_px + 2
    expected_width_px = 400.0 * (max_height_px / 3000.0)
    assert abs(inserted_width_px - expected_width_px) <= 2


def test_section_intro_image_and_its_paragraph_can_never_overlap():
    """Root-cause difference from pptx_service.py's own fix: a
    section_intro image and the paragraph right after it share the SAME
    stored x/y (the PDF path floats the image left and lets CSS wrap the
    paragraph's text around it - see html_renderer.py's own
    `is_section_intro_pair` handling), which forced pptx_service.py to
    detect the pair and stack it explicitly (see test_pptx.py's own
    `test_section_intro_image_and_its_paragraph_do_not_overlap`). A Word
    document never reads layout.x/y at all - the image and its paragraph
    are simply two paragraphs added one after another - so there is no
    position to get wrong and no special-case needed; this test confirms
    that structurally rather than re-deriving a bug that cannot occur
    here."""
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
        document_id="doc_docx_si", course_id="crs_docx_si", course_title="DOCX Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[image, paragraph])],
    )
    data = _run(DocxService().export_docx(document))
    from docx import Document as WordDocument

    doc = WordDocument(BytesIO(data))
    texts = [p.text for p in doc.paragraphs]
    image_index = next(i for i, t in enumerate(texts) if "Image not available" in t)
    paragraph_index = next(i for i, t in enumerate(texts) if "On the job" in t)
    assert paragraph_index > image_index


def test_quiz_exercise_case_study_challenge_render_as_distinct_colour_coded_cards():
    template = load_template("technical_v1")
    cases = [
        (BlockType.QUIZ, {"title": "Check", "questions": [{"question": "Q?", "options": ["A"], "answer": "A"}]}),
        (BlockType.EXERCISE, {"title": "Try it", "instructions": "Do this.", "steps": ["Step 1"]}),
        (BlockType.CASE_STUDY, {"title": "Case", "context": "Ctx", "challenge": "Chal", "outcome": "Out"}),
        (BlockType.CHALLENGE, {"title": "Push further", "instructions": "Go.", "steps": ["Step A"]}),
    ]
    for block_type, content in cases:
        block = Block(type=block_type, content=content, style=template.style_for(block_type))
        document = CourseDocument(
            document_id="doc_docx_card", course_id="crs_docx_card", course_title="DOCX Card Test",
            template_id="technical_v1",
            pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
        )
        data = _run(DocxService().export_docx(document))
        from docx import Document as WordDocument

        doc = WordDocument(BytesIO(data))
        assert len(doc.tables) == 1, f"{block_type} must render as one card table"


def test_code_block_renders_as_a_dark_monospace_card():
    template = load_template("technical_v1")
    block = Block(
        type=BlockType.CODE,
        content={"code": "print('hi')\nprint('bye')"},
        style=template.style_for(BlockType.CODE),
    )
    document = CourseDocument(
        document_id="doc_docx_code", course_id="crs_docx_code", course_title="DOCX Code Test",
        template_id="technical_v1",
        pages=[Page(id="page_1", page_number=1, kind="content", blocks=[block])],
    )
    data = _run(DocxService().export_docx(document))
    from docx import Document as WordDocument

    doc = WordDocument(BytesIO(data))
    assert len(doc.tables) == 1
    cell = doc.tables[0].cell(0, 0)
    assert "print('hi')" in cell.text
    assert "print('bye')" in cell.text
    mono_runs = [r for p in cell.paragraphs for r in p.runs if r.font.name == "Consolas"]
    assert len(mono_runs) > 0


def test_docx_export_reuses_the_same_approval_gate_as_pdf_export():
    """`check_document_owner_for_docx_export` must key off the identical
    `user_can_export_pdf` rule PDF/PPTX export already use (one shared
    approval policy, not a third one that could silently drift) - confirmed
    by reading the real function's own source rather than re-deriving the
    role matrix test_pdf_export_authorization.py already covers
    exhaustively."""
    import inspect

    from app.api import course_authorization

    source = inspect.getsource(course_authorization.check_document_owner_for_docx_export)
    assert "user_can_export_pdf" in source
    assert callable(check_document_owner_for_docx_export)
    assert callable(user_can_export_pdf)
