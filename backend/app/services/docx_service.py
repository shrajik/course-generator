"""Word export: Course Document JSON -> a real, editable .docx.

Sibling to pdf_service.py/pptx_service.py, but a flow-shaped projection
unlike pptx's absolutely-positioned one: a Word document already flows
blocks top-to-bottom in document order - the same order Block.layout.x/y
encodes POSITIONALLY for pptx - so this exporter never reads layout.x/y at
all (only layout.width, where a block's own width genuinely matters, e.g.
an image's or a table's).

This sidesteps an entire bug class pptx_service.py had to work around
explicitly: a section_intro image and the paragraph that floats beside it
in the PDF export share the SAME stored x/y (see html_renderer.py's own
`is_section_intro_pair` handling) because the PDF path uses real CSS
`float: left`. python-pptx has no float equivalent, so placing both shapes
at that position drew one on top of the other until `pptx_service.py`'s
`_add_page` was taught to stack the paragraph below the image instead
(and to push every later block down by the same extra height). Word's
native paragraph flow needs no such special case at all: the image and its
paragraph are simply two paragraphs added one after another, and two
flowing paragraphs can never overlap by construction - there is no x/y to
get wrong.

SVG assets (every diagram/concept_experience/toc visual) and LaTeX math are
rasterised to PNG via the same Playwright/KaTeX pipeline pptx_service.py
already uses - docx, like pptx, has no native SVG embedding or math-object
API. The rasterisation helpers below are a deliberate copy of
pptx_service.py's own (not a shared import), matching this codebase's own
"siblings, not a shared base class" convention for the PDF/PPTX export
pair.
"""

from __future__ import annotations

import os
import re
import tempfile
from io import BytesIO
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Emu, Pt, RGBColor

from app.core.errors import RenderError
from app.core.logging import get_logger
from app.render.html_renderer import STATIC_DIR, strip_citation_markers, strip_jargon
from app.render.richtext import RichRun, parse_richtext
from app.schemas.blocks import BlockType
from app.schemas.document import (
    CONTENT_HEIGHT,
    PAGE_HEIGHT,
    PAGE_MARGIN_BOTTOM,
    PAGE_MARGIN_TOP,
    PAGE_MARGIN_X,
    PAGE_WIDTH,
    Block,
    CourseDocument,
    Page,
)
from app.services.pptx_service import (
    _CARD_STYLES,
    _CODE_CARD_FILL,
    _CODE_CARD_TEXT,
    _DEFAULT_FONT,
    _DEFAULT_TEXT_COLOR,
    _LIST_BLOCK_TYPES,
    _RichFormat,
)
from app.services.storage_service import StorageService, get_storage

log = get_logger(__name__)

_KATEX_DIR = STATIC_DIR / "katex"


def _katex_file_uri(*parts: str) -> str:
    return (_KATEX_DIR / Path(*parts)).resolve().as_uri()


# Same delimiter set course.html.j2's own client-side `renderMathInElement`
# call uses for the PDF path - a text run containing any of these is LaTeX
# math a .docx cannot typeset natively (no OOXML math-object API python-docx
# exposes), so it is rasterised via the exact same KaTeX assets instead of
# being inserted as raw, unrendered source text.
_MATH_SPAN_RE = re.compile(
    r"\$\$(?:.|\n)+?\$\$|\$[^$\n]+?\$|\\\[(?:.|\n)+?\\\]|\\\((?:.|\n)+?\\\)"
)


def _contains_math(text: str) -> bool:
    return bool(text) and bool(_MATH_SPAN_RE.search(text))


# 96 CSS px (the document's own coordinate system, see schemas/document.py's
# PAGE_WIDTH/PAGE_HEIGHT) = 1 inch = 914400 EMU, so 1 px = 9525 EMU - the
# same fixed ratio pptx_service.py uses, kept identical so an image/table
# that's N px wide looks the same physical size across every export format.
PX_TO_EMU = 9525


def _emu(px: float) -> Emu:
    return Emu(int(round(px * PX_TO_EMU)))


_SVG_ROOT_TAG_RE = re.compile(r"<svg\b[^>]*>", re.IGNORECASE)
_SVG_DIM_ATTR_RE = re.compile(r'\b(width|height)\s*=\s*["\']?([\d.]+)')
_SVG_VIEWBOX_RE = re.compile(r'viewBox\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)


def _svg_native_size(svg_markup: str) -> tuple[float, float] | None:
    """Mirrors pptx_service.py's identical helper - the root `<svg>`
    element's own intrinsic width/height (falling back to its viewBox),
    which is not guaranteed to match `block.layout.width/height` for that
    image block (see `_rasterize_svg`'s own docstring)."""
    match = _SVG_ROOT_TAG_RE.search(svg_markup)
    if not match:
        return None
    root_tag = match.group(0)
    dims = dict(_SVG_DIM_ATTR_RE.findall(root_tag))
    if "width" in dims and "height" in dims:
        try:
            return float(dims["width"]), float(dims["height"])
        except ValueError:
            pass
    view_box = _SVG_VIEWBOX_RE.search(root_tag)
    if view_box:
        parts = view_box.group(1).replace(",", " ").split()
        if len(parts) == 4:
            try:
                return float(parts[2]), float(parts[3])
            except ValueError:
                pass
    return None


def _pt_from_css_px(px: float) -> float:
    """Every `BlockStyle.font_size` is stored in CSS pixels at 96dpi - the
    same convention html_renderer.py's own `font-size:{...}px` rule uses
    (see schemas/document.py's PAGE_WIDTH comment) - but python-docx's
    `Pt()` expects real typographic points; 1px at 96dpi is 0.75pt.

    Root-cause fix mirrored from pptx_service.py's identical bug: every
    call site below used to pass `style.font_size` straight into `Pt(...)`
    as if it were already in points, inflating every explicitly-styled
    font by 1/0.75 = 1.333x. An inline `<size pt="N">` richtext override
    (see `app.render.richtext`) is a *different*, already-correct
    convention - its own `pt="..."` attribute name says so - so `fmt.size`
    must never be passed through this conversion, only `style.font_size`
    itself and defaults derived from it."""
    return px * 0.75


def _effective_pt_size(font_size_px: float | None, fallback_pt: float) -> float:
    """`block.style.font_size or 12.0`-shaped expressions throughout this
    module build a derived override size from whichever of the two is set
    - `style.font_size` (CSS px) or a literal pt fallback chosen for when
    there is no explicit style. Converts only the former, leaving an
    already-correct pt literal fallback untouched."""
    return _pt_from_css_px(font_size_px) if font_size_px else fallback_pt


def _hex_to_rgb(value: str | None, default: str = _DEFAULT_TEXT_COLOR) -> RGBColor:
    raw = (value or default).lstrip("#")
    if len(raw) != 6:
        raw = default
    try:
        return RGBColor(int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))
    except ValueError:
        return RGBColor.from_string(default)


def _align_for(value: str | None) -> WD_ALIGN_PARAGRAPH:
    return {
        "left": WD_ALIGN_PARAGRAPH.LEFT,
        "center": WD_ALIGN_PARAGRAPH.CENTER,
        "right": WD_ALIGN_PARAGRAPH.RIGHT,
        "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
    }.get(value or "left", WD_ALIGN_PARAGRAPH.LEFT)


def _shade_cell(cell, hex_color: str) -> None:
    """Cell background colour has no python-docx property - set via the
    standard, well-documented raw `<w:shd>` OOXML element, the same kind of
    stable oxml access python-docx's own `font.bold`/`font.size` setters
    already use underneath (not a private hack)."""
    shading = OxmlElement("w:shd")
    shading.set(qn("w:fill"), hex_color.lstrip("#"))
    cell._tc.get_or_add_tcPr().append(shading)


def _strip_table_borders(table) -> None:
    """Card/callout/code tables use a solid fill, not a visible grid - the
    default table style's own borders would otherwise show through the
    fill as a thin outline."""
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        element = OxmlElement(f"w:{edge}")
        element.set(qn("w:val"), "nil")
        borders.append(element)
    table._tbl.tblPr.append(borders)


def _set_cell_margins(cell, *, top: int = 120, bottom: int = 120, left: int = 180, right: int = 180) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    margins = OxmlElement("w:tcMar")
    for edge, value in (("top", top), ("bottom", bottom), ("left", left), ("right", right)):
        node = OxmlElement(f"w:{edge}")
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")
        margins.append(node)
    tc_pr.append(margins)


def _add_bottom_border(paragraph) -> None:
    """A horizontal rule - Word has no native HR, the standard trick is a
    paragraph with a bottom border and nothing else, via a raw `<w:pBdr>`
    element the same way `_shade_cell` above reaches for raw OOXML."""
    p_pr = paragraph._p.get_or_add_pPr()
    borders = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), "CCCCCC")
    borders.append(bottom)
    p_pr.append(borders)


def _apply_richtext_runs(
    paragraph,
    text: str,
    *,
    base_font_name: str,
    base_size: float,
    base_bold: bool,
    base_italic: bool,
    base_color: RGBColor,
) -> None:
    """Splits `text` into one real docx run per distinctly-formatted span
    (per `app.render.richtext`'s tag set) - mirrors pptx_service.py's own
    `_apply_richtext_runs` exactly, using python-docx's native `Font`
    properties throughout (bold/italic/underline/strike/superscript/
    subscript are all first-class here, unlike pptx which needed raw XML
    for strike/sup/sub)."""

    def walk(nodes: list, fmt: _RichFormat) -> None:
        for node in nodes:
            if isinstance(node, RichRun):
                walk(node.children, fmt.apply(node.tag, node.attr))
                continue
            if not node:
                continue
            run = paragraph.add_run(node)
            run.font.name = fmt.font_name or base_font_name
            run.font.size = Pt(fmt.size or base_size)
            run.font.bold = fmt.bold or base_bold
            run.font.italic = fmt.italic or base_italic
            run.font.underline = fmt.underline
            run.font.strike = fmt.strike
            if fmt.baseline > 0:
                run.font.superscript = True
            elif fmt.baseline < 0:
                run.font.subscript = True
            run.font.color.rgb = RGBColor.from_string(fmt.color) if fmt.color else base_color

    walk(parse_richtext(text), _RichFormat())


# A fraction, not 1.0, of CONTENT_HEIGHT: leaves room on the same page for
# the caption paragraph _add_image_block always adds right after the
# picture - see that method's own docstring for the overflow bug this caps.
_IMAGE_MAX_PAGE_HEIGHT_FRACTION = 0.85


class DocxService:
    def __init__(self, storage: StorageService | None = None) -> None:
        self.storage = storage or get_storage()

    # --- asset handling (deliberate copy of PptxService's own - see module
    # docstring) -------------------------------------------------------------

    async def _rasterize_svg(self, svg_path: Path, width_px: float, height_px: float) -> tuple[bytes, float, float]:
        """Root-cause fix mirrored from pptx_service.py's identical bug:
        `width_px`/`height_px` (from `block.layout`) are not guaranteed to
        match the SVG's own real canvas size (confirmed on a real
        production diagram: a 666x954px layout box holding an 880x1604px
        SVG). This used to force the Chromium viewport to the stale
        `width_px`x`height_px` while the embedded `<svg>` kept its own,
        different `width`/`height` attributes - clipping whatever part of
        the diagram fell outside that viewport. Now scaled to fit within
        the box, preserving aspect ratio (same `img.figure` CSS trick
        html_renderer.py's PDF path already uses), with the real rendered
        size returned alongside the bytes - though `_add_image_block`
        places the picture at `block.layout.width` with auto height either
        way, since python-docx derives a correct, undistorted height from
        an aspect-ratio-correct image regardless of its raw pixel size."""
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:  # pragma: no cover
            raise RenderError(
                "Playwright is not installed - cannot rasterise an SVG asset for DOCX export"
            ) from exc

        svg_markup = svg_path.read_text(encoding="utf-8")
        native = _svg_native_size(svg_markup)
        if native and native[0] > 0 and native[1] > 0:
            scale = min(width_px / native[0], height_px / native[1])
            render_w, render_h = native[0] * scale, native[1] * scale
        else:
            render_w, render_h = width_px, height_px
        width = max(1, int(round(render_w)))
        height = max(1, int(round(render_h)))
        html = (
            "<!doctype html><html><head><style>"
            f"html,body{{margin:0;padding:0;width:{width}px;height:{height}px;background:transparent;}}"
            "svg{display:block;width:100%;height:100%;}"
            "</style></head><body>" + svg_markup + "</body></html>"
        )

        launch_kwargs: dict[str, object] = {"args": ["--no-sandbox"]}
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE")
        if executable:
            launch_kwargs["executable_path"] = executable

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(**launch_kwargs)
            try:
                page = await browser.new_page(viewport={"width": width, "height": height})
                await page.set_content(html, wait_until="load")
                png = await page.screenshot(type="png", omit_background=True)
                return png, float(width), float(height)
            finally:
                await browser.close()

    async def _rasterize_html_fragment(self, html_path: Path, width_px: float) -> tuple[bytes, float, float]:
        """Root-cause fix mirrored from pptx_service.py's identical bug -
        see that method's own docstring for the full story. `_image_bytes_for`
        used to read a `.html` concept_experience asset's raw markup as if
        it were already a raster image, which python-docx's `add_picture`
        cannot identify as any image format - the call failed and silently
        fell back to "[Image not available]" for a diagram that was, in
        fact, present and correctly generated."""
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:  # pragma: no cover
            raise RenderError(
                "Playwright is not installed - cannot rasterise an HTML visual for DOCX export"
            ) from exc

        fragment = html_path.read_text(encoding="utf-8")
        html = (
            "<!doctype html><html><head><style>"
            "html,body{margin:0;padding:0;background:transparent;}"
            "</style></head><body>"
            f'<div id="content" style="display:inline-block;">{fragment}</div>'
            "</body></html>"
        )

        launch_kwargs: dict[str, object] = {"args": ["--no-sandbox"]}
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE")
        if executable:
            launch_kwargs["executable_path"] = executable

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(**launch_kwargs)
            try:
                page = await browser.new_page(viewport={"width": max(2000, int(round(width_px))), "height": 50})
                await page.set_content(html, wait_until="load")
                locator = page.locator("#content")
                box = await locator.bounding_box()
                png = await locator.screenshot(type="png", omit_background=True)
                width = box["width"] if box else width_px
                height = box["height"] if box else width_px
                return png, float(width), float(height)
            finally:
                await browser.close()

    @staticmethod
    def _escape_html(text: str) -> str:
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    async def _rasterize_math_text(
        self,
        block: Block,
        paragraphs: list[tuple[str, dict]],
        *,
        default_size: float,
        default_bold: bool,
    ) -> bytes | None:
        """Render `paragraphs` as one PNG via the same client-side KaTeX
        pipeline the PDF/PPTX paths already use. A .docx has no equation-
        object API python-docx exposes, so any text containing LaTeX math
        would otherwise reach the page as raw, unrendered source text - a
        real, confirmed defect class this closes for docx too."""
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:  # pragma: no cover
            raise RenderError(
                "Playwright is not installed - cannot rasterise LaTeX math for DOCX export"
            ) from exc

        style = block.style
        font_name = style.font_family or _DEFAULT_FONT
        color = f"#{(style.color or _DEFAULT_TEXT_COLOR).lstrip('#')}"
        width_px = max(1, int(round(block.layout.width)))
        base_size = style.font_size or default_size
        line_height = style.line_height or 1.3

        lines_html: list[str] = []
        for text, overrides in paragraphs:
            size = overrides.get("size", base_size)
            bold = overrides.get(
                "bold", default_bold or bool(style.font_weight and style.font_weight >= 600)
            )
            italic = overrides.get("italic", bool(style.italic))
            prefix = (
                f"{overrides['number']}.  "
                if overrides.get("number")
                else ("•  " if overrides.get("bullet") else "")
            )
            lines_html.append(
                f'<p style="margin:0 0 6px 0;font-size:{size}px;'
                f'font-weight:{700 if bold else 400};'
                f'font-style:{"italic" if italic else "normal"};">'
                f"{self._escape_html(prefix + text)}</p>"
            )

        html = f"""<!doctype html><html><head>
<link rel="stylesheet" href="{_katex_file_uri('katex.min.css')}">
<style>
html,body{{margin:0;padding:0;background:transparent;}}
#content{{width:{width_px}px;font-family:{font_name}, sans-serif;color:{color};line-height:{line_height};}}
</style></head><body>
<div id="content">{"".join(lines_html)}</div>
<script src="{_katex_file_uri('katex.min.js')}"></script>
<script src="{_katex_file_uri('auto-render.min.js')}"></script>
<script src="{_katex_file_uri('mhchem.min.js')}"></script>
<script>
(function () {{
  try {{
    window.renderMathInElement(document.getElementById('content'), {{
      delimiters: [
        {{ left: "$$", right: "$$", display: true }},
        {{ left: "$", right: "$", display: false }},
        {{ left: "\\\\[", right: "\\\\]", display: true }},
        {{ left: "\\\\(", right: "\\\\)", display: false }}
      ],
      throwOnError: false
    }});
  }} finally {{
    window.__mathRendered = true;
  }}
}})();
</script>
</body></html>"""

        launch_kwargs: dict[str, object] = {"args": ["--no-sandbox"]}
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE")
        if executable:
            launch_kwargs["executable_path"] = executable

        with tempfile.NamedTemporaryFile(
            "w", suffix=".html", delete=False, encoding="utf-8"
        ) as handle:
            handle.write(html)
            html_path = Path(handle.name)
        try:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(**launch_kwargs)
                try:
                    page = await browser.new_page(viewport={"width": width_px, "height": 50})
                    await page.goto(html_path.resolve().as_uri(), wait_until="load")
                    await page.wait_for_function("window.__mathRendered === true", timeout=5000)
                    return await page.locator("#content").screenshot(type="png", omit_background=True)
                finally:
                    await browser.close()
        finally:
            html_path.unlink(missing_ok=True)

    async def _image_bytes_for(
        self, course_id: str, path: str, width_px: float, height_px: float
    ) -> bytes | None:
        abs_path = self.storage.asset_abs_path(course_id, path)
        if not abs_path.exists():
            return None
        suffix = abs_path.suffix.lower()
        if suffix == ".svg":
            try:
                png, _actual_w, _actual_h = await self._rasterize_svg(abs_path, width_px, height_px)
                return png
            except Exception as exc:  # noqa: BLE001 - never fail the whole export over one asset
                log.warning("Could not rasterise %s for DOCX export: %s", abs_path, exc)
                return None
        if suffix == ".html":
            try:
                png, _actual_w, _actual_h = await self._rasterize_html_fragment(abs_path, width_px)
                return png
            except Exception as exc:  # noqa: BLE001 - never fail the whole export over one asset
                log.warning("Could not rasterise %s for DOCX export: %s", abs_path, exc)
                return None
        return abs_path.read_bytes()

    # --- text helpers ---------------------------------------------------------

    async def _add_paragraphs(
        self,
        doc: Document,
        block: Block,
        paragraphs: list[tuple[str, dict]],
        *,
        default_size: float = 12.0,
        default_bold: bool = False,
        heading_level: int | None = None,
    ) -> None:
        """`paragraphs` is a list of (text, overrides) pairs - the exact
        same shape pptx_service.py's own `_add_textbox` takes; overrides may
        set bold/size/italic/bullet/number for that one paragraph, falling
        back to the block's own BlockStyle for anything not overridden.

        Root-cause fix mirrored from pptx_service.py: when ANY paragraph
        here contains LaTeX math, the whole group is rasterised via
        `_rasterize_math_text` instead of becoming native docx runs - a
        .docx has no equation-object API either, so the raw `$...$` source
        would otherwise reach the page as literal, unrendered text.

        `heading_level`, when given (1-4), applies python-docx's real
        built-in "Heading N" paragraph style - this is what makes a
        heading show up in Word's Navigation Pane and in a native TOC
        field. It is applied before the explicit run-level font/size/
        bold/color below, which still win, so the visual result is
        unchanged - only the semantic outline level is new."""
        if block.type not in (BlockType.CODE, BlockType.CODE_CELL) and any(
            _contains_math(text) for text, _ in paragraphs
        ):
            image_bytes = await self._rasterize_math_text(
                block, paragraphs, default_size=default_size, default_bold=default_bold
            )
            if image_bytes is not None:
                doc.add_picture(BytesIO(image_bytes), width=_emu(block.layout.width))
                return

        style = block.style
        color = _hex_to_rgb(style.color)
        font_name = style.font_family or _DEFAULT_FONT
        align = _align_for(style.align)

        for text, overrides in paragraphs:
            para = doc.add_paragraph()
            if heading_level is not None:
                para.style = doc.styles[f"Heading {heading_level}"]
            para.alignment = overrides.get("align", align)
            if style.line_height:
                para.paragraph_format.line_spacing = style.line_height
            if overrides.get("number"):
                prefixed = f"{overrides['number']}.  {text}"
            elif overrides.get("bullet"):
                prefixed = f"•  {text}"
            else:
                prefixed = text
            _apply_richtext_runs(
                para,
                prefixed,
                base_font_name=font_name,
                base_size=overrides.get(
                    "size", _pt_from_css_px(style.font_size) if style.font_size else default_size
                ),
                base_bold=overrides.get("bold", default_bold or bool(style.font_weight and style.font_weight >= 600)),
                base_italic=overrides.get("italic", bool(style.italic)),
                base_color=overrides.get("color", color),
            )

    async def _add_card(
        self,
        doc: Document,
        block: Block,
        title: str,
        paragraphs: list[tuple[str, dict]],
        *,
        fill_hex: str,
        accent_hex: str | None = None,
        monospace: bool = False,
        default_size: float = 12.0,
    ) -> None:
        """Quiz/exercise/case_study/challenge/callout/code have no native
        Word equivalent either - a shaded, borderless single-cell table
        gives each the same distinct, colour-coded card treatment the PDF/
        PPTX exports already use, so its purpose is obvious at a glance."""
        table = doc.add_table(rows=1, cols=1)
        _strip_table_borders(table)
        cell = table.cell(0, 0)
        _shade_cell(cell, fill_hex)
        _set_cell_margins(cell)

        text_color = _hex_to_rgb(monospace and _CODE_CARD_TEXT or None, _DEFAULT_TEXT_COLOR)
        title_color = _hex_to_rgb(accent_hex, _DEFAULT_TEXT_COLOR)

        title_para = cell.paragraphs[0]
        title_run = title_para.add_run(title)
        title_run.font.bold = True
        title_run.font.size = Pt(default_size - 1)
        title_run.font.color.rgb = title_color
        if monospace:
            title_run.font.name = "Consolas"

        for text, overrides in paragraphs:
            para = cell.add_paragraph()
            prefix = "•  " if overrides.get("bullet") else ""
            run = para.add_run(prefix + text)
            run.font.size = Pt(overrides.get("size", default_size))
            run.font.bold = bool(overrides.get("bold"))
            run.font.italic = bool(overrides.get("italic"))
            run.font.color.rgb = overrides.get("color", text_color)
            if monospace:
                run.font.name = "Consolas"
        # A blank paragraph after the table - Word otherwise merges the next
        # block's content visually right against the card's bottom edge.
        doc.add_paragraph()

    # --- per-block-type renderers --------------------------------------------

    async def _add_block(self, doc: Document, document: CourseDocument, block: Block) -> None:
        # Same render-boundary cleanup pptx_service.py's own `_add_block`
        # applies, for the same reason: `<jargon>` tags and citation markers
        # are meaningful only inside the web editor's own interactive UI -
        # a Word document has neither, so they must be stripped here too
        # rather than reaching the page as visible raw markup.
        content = strip_citation_markers(strip_jargon(block.content))
        btype = block.type

        if btype == BlockType.HEADING:
            level = int(content.get("level") or 2)
            size = {1: 22.0, 2: 18.0, 3: 15.0, 4: 13.0}.get(level, 15.0)
            await self._add_paragraphs(
                doc,
                block,
                [(content.get("text", ""), {})],
                default_size=size,
                default_bold=True,
                heading_level=max(1, min(level, 4)),
            )

        elif btype == BlockType.PARAGRAPH:
            await self._add_paragraphs(doc, block, [(content.get("text", ""), {})])

        elif btype == BlockType.IMAGE:
            await self._add_image_block(doc, document, block)

        elif btype == BlockType.QUOTE:
            paras = [(content.get("text", ""), {"italic": True})]
            attribution = content.get("attribution")
            if attribution:
                paras.append((f"— {attribution}", {"italic": True, "size": _effective_pt_size(block.style.font_size, 12.0) * 0.9}))
            await self._add_paragraphs(doc, block, paras)

        elif btype == BlockType.CALLOUT:
            title = content.get("title") or content.get("variant", "Note").replace("_", " ").title()
            await self._add_card(doc, block, title, [(content.get("text", ""), {})], fill_hex=block.style.background or "F2F2F2")

        elif btype == BlockType.TIP:
            await self._add_card(doc, block, content.get("title", "Pro Tip"), [(content.get("text", ""), {})], fill_hex=block.style.background or "F2F2F2")

        elif btype == BlockType.WARNING:
            await self._add_card(doc, block, content.get("title", "Common Mistake"), [(content.get("text", ""), {})], fill_hex=block.style.background or "F2F2F2")

        elif btype == BlockType.SUMMARY:
            lines = [(f"✓ {t}", {}) for t in content.get("key_takeaways", [])]
            lines += [(f"→ {t}", {}) for t in content.get("next_steps", [])]
            await self._add_card(doc, block, content.get("title", "Summary"), lines or [("", {})], fill_hex=block.style.background or "F2F2F2")

        elif btype in _LIST_BLOCK_TYPES:
            title = content.get("title", "")
            items = content.get("items", [])
            if title:
                await self._add_paragraphs(doc, block, [(title, {"bold": True, "size": _effective_pt_size(block.style.font_size, 12.0) + 1})])
            if content.get("intro"):
                await self._add_paragraphs(doc, block, [(content["intro"], {})])
            style_name = "List Number" if content.get("ordered") else "List Bullet"
            for item in items:
                para = doc.add_paragraph(style=style_name)
                _apply_richtext_runs(
                    para, item,
                    base_font_name=block.style.font_family or _DEFAULT_FONT,
                    base_size=_effective_pt_size(block.style.font_size, 12.0),
                    base_bold=False, base_italic=False,
                    base_color=_hex_to_rgb(block.style.color),
                )

        elif btype == BlockType.STORY:
            paras = []
            if content.get("title"):
                paras.append((content["title"], {"bold": True}))
            paras.append((content.get("text", ""), {}))
            if content.get("takeaway"):
                paras.append((f"Takeaway: {content['takeaway']}", {"italic": True}))
            await self._add_paragraphs(doc, block, paras)

        elif btype == BlockType.CASE_STUDY:
            fill, label, accent_hex = _CARD_STYLES[btype]
            paras = []
            for label_text, key in (("Context", "context"), ("Challenge", "challenge"), ("Outcome", "outcome")):
                if content.get(key):
                    paras.append((f"{label_text}: {content[key]}", {}))
            for action in content.get("actions", []):
                paras.append((action, {"bullet": True}))
            for lesson in content.get("lessons", []):
                paras.append((f"Lesson: {lesson}", {"bullet": True}))
            await self._add_card(doc, block, content.get("title") or label, paras, fill_hex=fill, accent_hex=accent_hex)

        elif btype in (BlockType.EXERCISE, BlockType.CHALLENGE):
            fill, label, accent_hex = _CARD_STYLES[btype]
            paras = [(content.get("instructions", ""), {})]
            paras += [(step, {"bullet": True}) for step in content.get("steps", [])]
            if content.get("expected_outcome"):
                paras.append((f"Expected outcome: {content['expected_outcome']}", {"italic": True}))
            await self._add_card(doc, block, content.get("title") or label, paras, fill_hex=fill, accent_hex=accent_hex)

        elif btype == BlockType.QUIZ:
            fill, label, accent_hex = _CARD_STYLES[btype]
            paras: list[tuple[str, dict]] = []
            for index, question in enumerate(content.get("questions", []), start=1):
                paras.append((f"{index}. {question.get('question', '')}", {"bold": True}))
                for option in question.get("options", []):
                    paras.append((option, {"bullet": True}))
                if question.get("answer"):
                    paras.append((f"Answer: {question['answer']}", {"italic": True}))
            await self._add_card(doc, block, content.get("title") or label, paras, fill_hex=fill, accent_hex=accent_hex)

        elif btype in (BlockType.CODE, BlockType.CODE_CELL):
            code = content.get("code", "")
            lines = [(line or " ", {}) for line in code.splitlines()] or [("", {})]
            await self._add_card(doc, block, "CODE", lines, fill_hex=_CODE_CARD_FILL, accent_hex=_CODE_CARD_TEXT, monospace=True)

        elif btype == BlockType.TABLE:
            self._add_table_block(doc, block)

        elif btype == BlockType.DIVIDER:
            _add_bottom_border(doc.add_paragraph())

        else:  # pragma: no cover - exhaustive over BlockType today; a future
            # new block type falls back to a plain paragraph of its own
            # preview text rather than being silently dropped or crashing.
            preview = block.text_preview()
            if preview:
                await self._add_paragraphs(doc, block, [(preview, {})])

    def _add_table_block(self, doc: Document, block: Block) -> None:
        content = strip_citation_markers(strip_jargon(block.content))
        columns = content.get("columns") or []
        rows = content.get("rows") or []
        n_cols = max(1, len(columns))
        n_rows = len(rows) + (1 if columns else 0)
        if n_rows == 0:
            return
        table = doc.add_table(rows=n_rows, cols=n_cols)
        table.style = "Table Grid"
        row_offset = 0
        if columns:
            for col_index, heading in enumerate(columns):
                cell = table.cell(0, col_index)
                cell.text = str(heading)
                for para in cell.paragraphs:
                    for run in para.runs:
                        run.font.bold = True
                        run.font.size = Pt(11)
            row_offset = 1
        for row_index, row in enumerate(rows):
            cells = row.get("cells") if isinstance(row, dict) else getattr(row, "cells", [])
            for col_index in range(n_cols):
                value = cells[col_index] if col_index < len(cells) else ""
                cell = table.cell(row_index + row_offset, col_index)
                cell.text = str(value)
                for para in cell.paragraphs:
                    for run in para.runs:
                        run.font.size = Pt(10.5)
        caption = content.get("caption")
        if caption:
            cap_para = doc.add_paragraph()
            cap_para.alignment = WD_ALIGN_PARAGRAPH.CENTER
            run = cap_para.add_run(caption)
            run.font.italic = True
            run.font.size = Pt(10)
        doc.add_paragraph()

    async def _add_image_block(self, doc: Document, document: CourseDocument, block: Block) -> None:
        content = strip_citation_markers(strip_jargon(block.content))
        path = content.get("path")
        width_px = block.layout.width
        height_px = max(block.layout.height, 20)
        # Root-cause fix for a real, confirmed defect: this method always
        # inserted the picture at its full declared `width_px`, letting
        # python-docx scale the height to match proportionally with no
        # upper bound at all - a tall diagram (a vertical cycle/ring chain,
        # say) could end up taller than one printable page. Word does not
        # reflow a single inline picture across a page break the way text
        # wraps; it prints the picture at whatever height it was inserted
        # at, so an over-tall one visibly runs off the bottom of its page
        # into the next - confirmed on a real generated course: a 5-node
        # vertical chain diagram cut off mid-node at the page boundary,
        # continuing onto an otherwise near-empty following page. Cap
        # `height_px` at a safe fraction of one page's printable height
        # (leaving room for the caption paragraph that follows on the same
        # page) and shrink `width_px` by the identical factor so the
        # aspect ratio - and therefore the picture itself - is never
        # distorted, only ever made smaller.
        max_height_px = CONTENT_HEIGHT * _IMAGE_MAX_PAGE_HEIGHT_FRACTION
        if height_px > max_height_px:
            shrink = max_height_px / height_px
            width_px *= shrink
            height_px *= shrink
        image_bytes: bytes | None = None
        if path and content.get("generated"):
            image_bytes = await self._image_bytes_for(document.course_id, path, width_px, height_px)
        para = doc.add_paragraph()
        para.alignment = WD_ALIGN_PARAGRAPH.CENTER
        if image_bytes is None:
            run = para.add_run("[Image not available]")
            run.font.italic = True
            run.font.color.rgb = RGBColor(0x88, 0x88, 0x88)
        else:
            para.add_run().add_picture(BytesIO(image_bytes), width=_emu(width_px))
        caption = content.get("caption")
        figure_number = block.meta.figure_number
        if caption or figure_number:
            cap_para = doc.add_paragraph()
            cap_para.alignment = WD_ALIGN_PARAGRAPH.CENTER
            if figure_number:
                label_run = cap_para.add_run(f"Figure {figure_number}" + (": " if caption else ""))
                label_run.font.italic = True
                label_run.font.bold = True
                label_run.font.size = Pt(10)
            if caption:
                text_run = cap_para.add_run(caption)
                text_run.font.italic = True
                text_run.font.size = Pt(10)

    # --- page/document assembly -----------------------------------------------

    def _setup_page(self, doc: Document) -> None:
        """Matches the PDF/PPTX exports' own A4-at-96dpi canvas (see
        schemas/document.py's PAGE_WIDTH/PAGE_HEIGHT/PAGE_MARGIN_*) so an
        image or table that's N px wide looks the same physical size here
        as it does in the other two export formats."""
        section = doc.sections[0]
        section.page_width = _emu(PAGE_WIDTH)
        section.page_height = _emu(PAGE_HEIGHT)
        section.left_margin = _emu(PAGE_MARGIN_X)
        section.right_margin = _emu(PAGE_MARGIN_X)
        section.top_margin = _emu(PAGE_MARGIN_TOP)
        section.bottom_margin = _emu(PAGE_MARGIN_BOTTOM)

    async def _add_page(self, doc: Document, document: CourseDocument, page: Page, *, first: bool) -> None:
        if not first:
            doc.add_page_break()
        # Unlike pptx_service.py's `_add_page`, there is no position-based
        # pairing/shifting logic here at all - see this module's own
        # docstring on why Word's native paragraph flow needs none.
        for block in page.blocks:
            try:
                await self._add_block(doc, document, block)
            except Exception as exc:  # noqa: BLE001 - one malformed block must
                # never take down the whole export; every other page/block
                # still needs to export successfully.
                log.warning(
                    "Skipped block %s (type=%s) on page %s during DOCX export: %s",
                    block.id, block.type, page.page_number, exc,
                )

    async def export_docx(self, document: CourseDocument) -> bytes:
        doc = Document()
        self._setup_page(doc)
        for index, page in enumerate(document.pages):
            await self._add_page(doc, document, page, first=index == 0)

        buffer = BytesIO()
        doc.save(buffer)
        data = buffer.getvalue()
        if not data:
            raise RenderError("DOCX rendering produced an empty file")
        return data

    async def export_docx_to_disk(self, document: CourseDocument) -> Path:
        data = await self.export_docx(document)
        path = self.storage.docx_path(document.course_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        log.info("Exported %s (%s pages, %.1f KB)", path, len(document.pages), len(data) / 1024)
        return path


_service: DocxService | None = None


def get_docx_service() -> DocxService:
    global _service
    if _service is None:
        _service = DocxService()
    return _service
