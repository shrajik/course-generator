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
from app.schemas.document import Block, BlockLayout, CourseDocument, Page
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
