"""Both export paths (PDF/print HTML, PPTX) must show the figure number
`assign_figure_numbers` stamped onto `block.meta.figure_number` - a bold
"Figure N" lead-in, with the existing free-text caption (if any) following
it, exactly like a real textbook. A section_intro image never gets one (see
figure_numbering.py's own docstring)."""

from __future__ import annotations

import asyncio
import base64
import re
from io import BytesIO

from app.course.templates.registry import load_template
from app.render.html_renderer import render_document_html
from app.schemas.blocks import BlockType
from app.schemas.document import Block, CourseDocument, DocumentMeta, Page
from app.services.pptx_service import PptxService


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


# The smallest valid 1x1 PNG - real enough for python-pptx's own image-part
# reader to accept it, unlike a few arbitrary bytes.
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAAC0lEQVR4nGMAAQAABQABDQottAAAAABJRU5ErkJggg=="
)


async def _async_result(value):
    return value


def _image_block(block_id: str, *, figure_number: str | None, caption: str = "", **content_overrides) -> Block:
    content = {
        "kind": "illustration", "path": f"assets/{block_id}.png", "alt": "An illustration",
        "caption": caption, "generated": True,
    }
    content.update(content_overrides)
    block = Block(
        id=block_id, type=BlockType.IMAGE, content=content,
        layout={"x": 0, "y": 0, "width": 666, "height": 400, "z_index": 0},
    )
    block.meta.figure_number = figure_number
    return block


def _document(blocks: list[Block]) -> CourseDocument:
    return CourseDocument(
        document_id="d", course_id="c", course_title="T", template_id="technical_v1",
        meta=DocumentMeta(), pages=[Page(id="p1", page_number=1, kind="content", blocks=blocks)],
    )


# --- PDF/print HTML export (course.html.j2) --------------------------------


def test_html_export_shows_the_figure_label_before_the_caption():
    template = load_template("technical_v1")
    document = _document([_image_block("b1", figure_number="1.1", caption="A transformer schematic")])
    html = render_document_html(document, template)
    assert '<span class="figure-label">Figure 1.1</span>: A transformer schematic' in html


def test_html_export_shows_a_bare_figure_label_when_there_is_no_caption_text():
    template = load_template("technical_v1")
    document = _document([_image_block("b1", figure_number="2", caption="")])
    html = render_document_html(document, template)
    assert '<div class="caption"><span class="figure-label">Figure 2</span></div>' in html


def test_html_export_omits_the_caption_entirely_when_there_is_neither():
    template = load_template("technical_v1")
    document = _document([_image_block("b1", figure_number=None, caption="")])
    html = render_document_html(document, template)
    assert '<span class="figure-label">' not in html
    assert 'class="caption"' not in html


def test_html_export_never_labels_a_section_intro_image():
    """figure_numbering.py already refuses to number a section_intro image,
    but this guards the template side too: even if a figure_number were
    somehow set on one, the template must still never show it, matching
    the existing caption suppression for this illustration_style."""
    template = load_template("technical_v1")
    block = _image_block("b1", figure_number="1.1", caption="Intro art", illustration_style="section_intro")
    html = render_document_html(document=_document([block]), template=template)
    assert '<span class="figure-label">' not in html


# --- PPTX export -------------------------------------------------------------


def _pptx_caption_text(data: bytes) -> str:
    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    slide = prs.slides[0]
    texts = [shape.text_frame.text for shape in slide.shapes if shape.has_text_frame]
    # The caption textbox is whichever text frame mentions "Figure" or holds
    # the free-text caption - the heading/image placeholder shapes do not.
    matches = [t for t in texts if t]
    return "\n".join(matches)


def test_pptx_export_bolds_the_figure_label_and_appends_the_caption(monkeypatch):
    monkeypatch.setattr(PptxService, "_image_bytes_for", lambda *a, **k: _async_result((_TINY_PNG, 100.0, 100.0)))
    document = _document([_image_block("b1", figure_number="1.1", caption="A transformer schematic")])
    data = _run(PptxService().export_pptx(document))
    all_text = _pptx_caption_text(data)
    assert "Figure 1.1" in all_text
    assert "A transformer schematic" in all_text

    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    runs = [run for shape in prs.slides[0].shapes if shape.has_text_frame for p in shape.text_frame.paragraphs for run in p.runs]
    label_runs = [r for r in runs if "Figure 1.1" in r.text]
    assert label_runs and label_runs[0].font.bold is True
    caption_runs = [r for r in runs if r.text == "A transformer schematic"]
    assert caption_runs and not caption_runs[0].font.bold


def test_pptx_export_shows_a_bare_figure_label_when_there_is_no_caption(monkeypatch):
    monkeypatch.setattr(PptxService, "_image_bytes_for", lambda *a, **k: _async_result((_TINY_PNG, 100.0, 100.0)))
    document = _document([_image_block("b1", figure_number="3", caption="")])
    data = _run(PptxService().export_pptx(document))
    assert "Figure 3" in _pptx_caption_text(data)


def test_pptx_export_omits_the_caption_textbox_entirely_when_there_is_neither(monkeypatch):
    monkeypatch.setattr(PptxService, "_image_bytes_for", lambda *a, **k: _async_result((_TINY_PNG, 100.0, 100.0)))
    document = _document([_image_block("b1", figure_number=None, caption="")])
    data = _run(PptxService().export_pptx(document))
    assert "Figure" not in _pptx_caption_text(data)
