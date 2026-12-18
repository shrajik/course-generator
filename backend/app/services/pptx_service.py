"""PowerPoint export: Course Document JSON -> a real, editable .pptx.

Sibling to pdf_service.py, but a structurally different projection: the PDF
path goes through HTML/CSS/Playwright (a print-shaped renderer), while this
path builds native PowerPoint shapes directly with python-pptx, because a
.pptx has no HTML-rendering step at all - text has to be real runs in a real
text frame, a table has to be a real table shape, not a picture of one.

The document's own pixel-positioned block model (Block.layout.x/y/width/
height, set by the SAME editor/layout engine the PDF path reads) maps onto
slides unusually cleanly: one Page -> one slide, one Block -> one positioned
shape at its own real x/y/width/height, so the exported deck matches what the
editor actually shows instead of a generic top-to-bottom reflow.

SVG assets (every diagram/concept_experience/toc visual) cannot be embedded
in a .pptx directly - python-pptx only accepts raster image bytes - so they
are rasterised to PNG first via the same Playwright/Chromium infrastructure
already used elsewhere in this codebase for SVG verification, not a new
one-off tool.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from dataclasses import dataclass, replace
from io import BytesIO
from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
from pptx.enum.text import PP_ALIGN
from pptx.util import Emu, Pt

from app.core.errors import RenderError
from app.core.logging import get_logger
from app.course.document.layout import text_height
from app.render.html_renderer import STATIC_DIR, strip_citation_markers, strip_jargon
from app.render.richtext import RichRun, parse_richtext
from app.schemas.blocks import BlockType
from app.schemas.document import Block, CourseDocument, Page
from app.services.storage_service import StorageService, get_storage

log = get_logger(__name__)

_KATEX_DIR = STATIC_DIR / "katex"

# Vertical gap, in the same pt units as Block.layout, between a section_intro
# image and the paragraph stacked below it (see `_add_page`'s own comment on
# why pptx stacks instead of floating).
_SECTION_INTRO_STACK_GAP = 12.0


def _katex_file_uri(*parts: str) -> str:
    return (_KATEX_DIR / Path(*parts)).resolve().as_uri()


# Same delimiter set course.html.j2's own client-side `renderMathInElement`
# call uses for the PDF path (see that template's own comment) - a text run
# containing any of these is LaTeX math a .pptx cannot typeset natively (no
# OOXML math-object API in python-pptx), so it is rasterised via the exact
# same KaTeX assets instead of being inserted as raw, unrendered source text.
_MATH_SPAN_RE = re.compile(
    r"\$\$(?:.|\n)+?\$\$|\$[^$\n]+?\$|\\\[(?:.|\n)+?\\\]|\\\((?:.|\n)+?\\\)"
)


def _contains_math(text: str) -> bool:
    return bool(text) and bool(_MATH_SPAN_RE.search(text))

# 96 CSS px (the document's own coordinate system, see schemas/document.py's
# PAGE_WIDTH/PAGE_HEIGHT) = 1 inch = 914400 EMU, so 1 px = 9525 EMU. The same
# fixed ratio PowerPoint/python-pptx itself uses for "pixels at 96 dpi".
PX_TO_EMU = 9525

_DEFAULT_TEXT_COLOR = "1A1A1A"
_DEFAULT_FONT = "Calibri"

_LIST_BLOCK_TYPES = {BlockType.LEARNING_OBJECTIVES, BlockType.REFLECTION, BlockType.LIST}

# Visual card treatment for block types with no native OOXML/interactive
# equivalent (there is no "quiz widget"/"code cell" shape in the PowerPoint
# format, and VBA macros are explicitly out of scope - a real compatibility/
# security risk, not a style choice) - each gets a distinct, color-coded
# bordered card with a small type label instead, so its purpose is obvious
# at a glance the same way it already is in the web editor/PDF view.
_CARD_STYLES: dict[BlockType, tuple[str, str, str]] = {
    # block type -> (fill hex, label text, label/accent hex)
    BlockType.QUIZ: ("E8F0FE", "QUIZ", "1A56C4"),
    BlockType.EXERCISE: ("FFF1E0", "EXERCISE", "B5540A"),
    BlockType.CHALLENGE: ("FDE6EC", "CHALLENGE", "B3184A"),
    BlockType.CASE_STUDY: ("F2E9FB", "CASE STUDY", "5B2C9E"),
}
_CODE_CARD_FILL = "272B33"
_CODE_CARD_TEXT = "E8E8E8"


_SVG_ROOT_TAG_RE = re.compile(r"<svg\b[^>]*>", re.IGNORECASE)
_SVG_DIM_ATTR_RE = re.compile(r'\b(width|height)\s*=\s*["\']?([\d.]+)')
_SVG_VIEWBOX_RE = re.compile(r'viewBox\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)


def _svg_native_size(svg_markup: str) -> tuple[float, float] | None:
    """The root `<svg>` element's own intrinsic width/height (falling back
    to its viewBox) - the diagram/figure's REAL aspect ratio, as generated
    by diagram_renderer.py, which is not guaranteed to match the Course
    Document's own `block.layout.width/height` for that image block (that
    figure is sized by a separate, earlier layout estimate - see
    `_rasterize_svg`'s own docstring for why the two can genuinely
    disagree). Returns None if neither is present/parseable, so the caller
    can fall back to its old behaviour rather than crash."""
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
    """Every `BlockStyle` size field (`font_size`, `letter_spacing`) is
    stored in CSS pixels at 96dpi - the same convention html_renderer.py's
    own `font-size:{...}px`/`letter-spacing:{...}px` rules use (see
    schemas/document.py's PAGE_WIDTH comment, which anchors the whole
    document to that same 96dpi canvas). `Pt()` and OOXML's `spc` attribute
    both expect real typographic points, not pixels - 1px at 96dpi is
    0.75pt.

    Root-cause fix for a real, confirmed bug: every call site below used to
    pass `style.font_size`/`style.letter_spacing` straight into `Pt(...)`
    as if it were already in points, inflating every explicitly-styled
    font (and spacing) by 1/0.75 = 1.333x. That is large enough that normal
    body text no longer fit the box height the layout engine computed for
    it at its real (smaller) size, so it visibly overflowed into the next
    block - confirmed against a real production document's title page,
    where several text boxes with no vertical gap between their nominal
    positions still overlapped on screen because of this.

    Note: an inline `<size pt="N">` richtext override (see
    `app.render.richtext`) is a *different*, already-correct convention -
    its own `pt="..."` attribute name says so, and html_renderer.py already
    renders it as `font-size:{pt}pt` for the PDF path - so `fmt.size` must
    never be passed through this conversion, only `style.font_size` itself
    and defaults derived from it."""
    return px * 0.75


def _effective_pt_size(font_size_px: float | None, fallback_pt: float) -> float:
    """`block.style.font_size or 16.0`-shaped expressions throughout this
    module build a derived override size (e.g. an attribution line at 0.85x
    the body text, a card title a couple of points larger) from whichever
    of the two is set - `style.font_size` (CSS px) or a literal pt fallback
    chosen for when there is no explicit style. Converts only the former,
    exactly like `_pt_from_css_px`, while leaving an already-correct pt
    literal fallback untouched."""
    return _pt_from_css_px(font_size_px) if font_size_px else fallback_pt


def _set_letter_spacing(run, points: float) -> None:
    """`letter_spacing` has no python-pptx property - OOXML exposes it as the
    `spc` attribute (hundredths of a point) on a run's `<a:rPr>`, so this sets
    it directly via the same lxml element python-pptx's own `font.bold`/
    `font.size` setters already operate on underneath (`get_or_add_rPr` is a
    standard, stable python-pptx oxml method, not a private hack)."""
    r_pr = run._r.get_or_add_rPr()
    r_pr.set("spc", str(int(round(points * 100))))


@dataclass(frozen=True)
class _RichFormat:
    """Cumulative inline formatting carried down through nested
    `app.render.richtext` tags while walking the tree - one immutable
    instance per recursion level, built via `_RichFormat.apply(tag, attr)`
    (which returns a NEW instance via `dataclasses.replace`) rather than
    mutated in place, so a sibling span never leaks a parent's formatting
    into another sibling."""

    bold: bool = False
    italic: bool = False
    underline: bool = False
    strike: bool = False
    baseline: int = 0  # OOXML `baseline` units: +30000 ~ superscript, -25000 ~ subscript
    color: str | None = None
    size: float | None = None
    font_name: str | None = None

    def apply(self, tag: str, attr: str) -> "_RichFormat":
        if tag == "b":
            return replace(self, bold=True)
        if tag == "i":
            return replace(self, italic=True)
        if tag == "u":
            return replace(self, underline=True)
        if tag == "s":
            return replace(self, strike=True)
        if tag == "sup":
            return replace(self, baseline=30000)
        if tag == "sub":
            return replace(self, baseline=-25000)
        if tag == "color":
            color = _safe_hex_color(attr)
            return replace(self, color=color) if color else self
        if tag == "size":
            size = _safe_pt_size(attr)
            return replace(self, size=size) if size else self
        if tag == "font":
            name = attr.strip()
            return replace(self, font_name=name) if name else self
        return self


# Same narrow allow-patterns as app.render.richtext's own `_safe_color`/
# `_safe_pt`/`_safe_font_name` (deliberately duplicated rather than
# imported: that module's validators return a value ready to go straight
# into a generated CSS `style="..."` string, which is a different output
# shape than this module needs - an `RGBColor`/`Pt` object).
_HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")


def _safe_hex_color(value: str) -> str | None:
    match = _HEX_COLOR_RE.match(value.strip())
    return match.group(1) if match else None


def _safe_pt_size(value: str) -> float | None:
    try:
        size = float(value.strip())
    except ValueError:
        return None
    return size if 1.0 <= size <= 400.0 else None


def _apply_richtext_runs(
    para,
    text: str,
    *,
    base_font_name: str,
    base_size: float,
    base_bold: bool,
    base_italic: bool,
    base_color: RGBColor,
) -> None:
    """Splits `text` into one real pptx run per distinctly-formatted span
    (per `app.render.richtext`'s tag set), instead of python-pptx's default
    single run per paragraph - the PDF export already renders this same
    markup as real HTML (see html_renderer.py's `_render_prose`); a slide
    deck has no HTML layer, so OOXML run-level formatting is the native
    equivalent. `sup`/`sub`/strikethrough have no python-pptx `Font`
    property - set via the same raw-XML `<a:rPr>` approach
    `_set_letter_spacing` above already uses, not a private hack."""

    def walk(nodes: list, fmt: _RichFormat) -> None:
        for node in nodes:
            if isinstance(node, RichRun):
                walk(node.children, fmt.apply(node.tag, node.attr))
                continue
            if not node:
                continue
            run = para.add_run()
            run.text = node
            run.font.name = fmt.font_name or base_font_name
            run.font.size = Pt(fmt.size or base_size)
            run.font.bold = fmt.bold or base_bold
            run.font.italic = fmt.italic or base_italic
            run.font.underline = fmt.underline
            run.font.color.rgb = RGBColor.from_string(fmt.color) if fmt.color else base_color
            if fmt.strike or fmt.baseline:
                r_pr = run._r.get_or_add_rPr()
                if fmt.strike:
                    r_pr.set("strike", "sngStrike")
                if fmt.baseline:
                    r_pr.set("baseline", str(fmt.baseline))

    walk(parse_richtext(text), _RichFormat())


def _emu(px: float) -> Emu:
    return Emu(int(round(px * PX_TO_EMU)))


def _hex_to_rgb(value: str | None, default: str = _DEFAULT_TEXT_COLOR) -> RGBColor:
    raw = (value or default).lstrip("#")
    if len(raw) != 6:
        raw = default
    try:
        return RGBColor(int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))
    except ValueError:
        return RGBColor.from_string(default)


def _align_for(value: str | None) -> PP_ALIGN:
    return {
        "left": PP_ALIGN.LEFT,
        "center": PP_ALIGN.CENTER,
        "right": PP_ALIGN.RIGHT,
        "justify": PP_ALIGN.JUSTIFY,
    }.get(value or "left", PP_ALIGN.LEFT)


class PptxService:
    def __init__(self, storage: StorageService | None = None) -> None:
        self.storage = storage or get_storage()

    # --- asset handling -----------------------------------------------------

    async def _rasterize_svg(self, svg_path: Path, width_px: float, height_px: float) -> tuple[bytes, float, float]:
        """Renders an SVG asset to PNG bytes via a headless Chromium page -
        reuses the same Playwright dependency the PDF path already
        requires, rather than adding a new SVG library.

        Root-cause fix for a real, confirmed bug: `width_px`/`height_px`
        come from the image block's `block.layout` - a box sized by the
        document's layout engine, independently of the diagram's own real
        rendered canvas size. The two can genuinely disagree (confirmed on
        a real production diagram: a 666x954px layout box holding an
        880x1604px SVG). This used to force the Chromium viewport AND the
        page body to exactly `width_px`x`height_px` while leaving the
        embedded `<svg>` tag's own, different `width`/`height` attributes
        untouched - the SVG does not shrink to fit an HTML body that
        merely surrounds it, so whatever portion of the diagram fell
        outside the forced viewport was silently clipped by the
        screenshot. The PDF path never has this problem: its `img.figure`
        CSS (`max-width:100%;max-height:100%;width:auto;height:auto`)
        already scales the image to fit its box, preserving aspect ratio.
        This mirrors that exact CSS trick on the inline `<svg>` element
        instead, and returns the PNG's own (possibly smaller, letterboxed-
        free) actual pixel size alongside its bytes, so the caller can
        place the picture at its real proportions instead of stretching or
        clipping it back to the stale box."""
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:  # pragma: no cover
            raise RenderError(
                "Playwright is not installed - cannot rasterise an SVG asset for PPTX export"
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
        """Renders a `concept_experience`/`toc` `.html` asset - a self-
        contained fragment with its own inline `<style>` and no script or
        external resource (see html_renderer.py's own comment on inlining
        it straight into the PDF page's DOM rather than an `<img src=...>`,
        which cannot render it at all) - to PNG bytes via the same headless
        Chromium path `_rasterize_svg` already uses.

        Root-cause fix for a real, confirmed bug: `_image_bytes_for` used to
        fall through to its generic "not an SVG, read the raw bytes"
        branch for a `.html` path too, handing python-pptx's `add_picture`
        raw HTML markup as if it were already a raster image - `add_picture`
        cannot identify that as any image format, so the whole call failed
        and (caught by `_add_image_block`'s own `image is None` check, or by
        `_image_bytes_for`'s callers further up) silently fell back to the
        "Image not available" placeholder for a diagram that was, in fact,
        present and correctly generated - the PDF export, which inlines the
        same fragment's live markup, never had this problem. The fragment
        already carries its own fixed pixel size (concept_visual_service
        sizes it to its own box), so a generous viewport plus the rendered
        element's own actual bounding box - not the possibly different
        block layout box `_add_image_block` also knows about - is what gets
        returned, exactly like a diagram SVG's own real canvas size."""
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:  # pragma: no cover
            raise RenderError(
                "Playwright is not installed - cannot rasterise an HTML visual for PPTX export"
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
                # Wide enough that the fragment's own fixed-width markup is
                # never wrapped/clipped by the viewport itself - the real
                # size comes from the element's own bounding box below, not
                # this viewport, mirroring `_rasterize_math_text`'s identical
                # "viewport is just a canvas, not the measurement" approach.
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
        """Render `paragraphs` - the exact same (text, overrides) list
        `_add_textbox` would otherwise turn into native pptx paragraphs -
        as one PNG via the same client-side KaTeX pipeline the PDF path
        already uses (see course.html.j2's own comment on
        `renderMathInElement`). A .pptx has no equation-object API
        python-pptx exposes, so any text containing LaTeX math ($...$,
        $$...$$, \\(...\\), \\[...\\]) would otherwise reach the slide as
        raw, unrendered source text - a real, confirmed defect this closes.
        Scoped to the ordinary rich-text path only (`_add_textbox`'s own
        caller already excludes code blocks, where a literal `$` or `\\(`
        is code, never math); a table cell's own text is out of scope -
        no math was ever observed there in practice."""
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:  # pragma: no cover
            raise RenderError(
                "Playwright is not installed - cannot rasterise LaTeX math for PPTX export"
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
                f"{overrides['number']}.  "
                if overrides.get("number")
                else ("•  " if overrides.get("bullet") else "")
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

        # Written to a real file and navigated to via `page.goto(file://...)`
        # - not `page.set_content()` - on purpose: Chromium's own "not
        # allowed to load local resource" restriction blocks a `file://`
        # script/stylesheet (the KaTeX assets) from a page that was never
        # itself given a `file://` origin, which `set_content()` never
        # does. `pdf_service.py` already writes its HTML to disk and
        # navigates to it for exactly this reason - this mirrors that
        # proven pattern rather than inventing a second one.
        import tempfile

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
    ) -> tuple[bytes, float, float] | None:
        """Returns the image's bytes together with its own actual display
        size - for an SVG, `_rasterize_svg`'s real (aspect-ratio-preserving,
        possibly smaller than the requested box) size; for a raster asset,
        the requested box unchanged, since this codebase's own generated
        raster images are already produced at the same aspect ratio as
        their allocated layout box (unlike diagrams, whose real canvas size
        is computed independently - see `_rasterize_svg`'s docstring)."""
        abs_path = self.storage.asset_abs_path(course_id, path)
        if not abs_path.exists():
            return None
        suffix = abs_path.suffix.lower()
        if suffix == ".svg":
            try:
                return await self._rasterize_svg(abs_path, width_px, height_px)
            except Exception as exc:  # noqa: BLE001 - never fail the whole export over one asset
                log.warning("Could not rasterise %s for PPTX export: %s", abs_path, exc)
                return None
        if suffix == ".html":
            try:
                return await self._rasterize_html_fragment(abs_path, width_px)
            except Exception as exc:  # noqa: BLE001 - never fail the whole export over one asset
                log.warning("Could not rasterise %s for PPTX export: %s", abs_path, exc)
                return None
        return abs_path.read_bytes(), width_px, height_px

    # --- text helpers ---------------------------------------------------------

    async def _add_textbox(
        self,
        slide,
        block: Block,
        paragraphs: list[tuple[str, dict]],
        *,
        default_size: float = 16.0,
        default_bold: bool = False,
        fill: str | None = None,
        force_rounded: bool = False,
    ):
        """`paragraphs` is a list of (text, overrides) pairs; overrides may set
        bold/size/italic/bullet for that one paragraph, falling back to the
        block's own BlockStyle (the same style fields the PDF/editor already
        read) for anything not overridden per-paragraph.

        Uses a real autoshape (rounded rectangle) instead of a plain
        `add_textbox` whenever the block asks for rounded corners
        (`style.border_radius`) or a fill colour is supplied - a plain
        python-pptx text box is a dedicated placeholder type with no
        line/fill/corner-rounding of its own, so getting either requires a
        genuine shape underneath it.

        Root-cause fix for a real, confirmed bug: when ANY paragraph here
        contains LaTeX math, this whole box is rasterised via
        `_rasterize_math_text` instead of built as native pptx text runs -
        a .pptx has no equation-object API to typeset it otherwise, so the
        raw `$...$` source would reach the slide as literal, unrendered
        text. Code blocks never reach this (see `_add_block`'s CODE/
        CODE_CELL branch, which calls `_add_textbox` directly without
        going through the math check - a literal `$` or `\\(` in code is
        code, never math)."""
        if block.type not in (BlockType.CODE, BlockType.CODE_CELL) and any(
            _contains_math(text) for text, _ in paragraphs
        ):
            image_bytes = await self._rasterize_math_text(
                block, paragraphs, default_size=default_size, default_bold=default_bold
            )
            if image_bytes is not None:
                from PIL import Image

                left, top = _emu(block.layout.x), _emu(block.layout.y)
                with Image.open(BytesIO(image_bytes)) as rendered:
                    width, height = _emu(rendered.width), _emu(rendered.height)
                return slide.shapes.add_picture(BytesIO(image_bytes), left, top, width, height)

        style = block.style
        rounded = force_rounded or bool(style.border_radius)
        width, height = _emu(block.layout.width), _emu(max(block.layout.height, 20))
        left, top = _emu(block.layout.x), _emu(block.layout.y)
        if rounded or fill:
            box = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE if rounded else MSO_SHAPE.RECTANGLE, left, top, width, height)
            if fill:
                box.fill.solid()
                box.fill.fore_color.rgb = _hex_to_rgb(fill, "FFFFFF")
            else:
                box.fill.background()
            if style.border_color:
                box.line.color.rgb = _hex_to_rgb(style.border_color, "CCCCCC")
                box.line.width = Pt(style.border_width or 0.75)
            else:
                box.line.fill.background()
        else:
            box = slide.shapes.add_textbox(left, top, width, height)
        frame = box.text_frame
        frame.word_wrap = True
        color = _hex_to_rgb(style.color)
        font_name = style.font_family or _DEFAULT_FONT
        align = _align_for(style.align)

        for index, (text, overrides) in enumerate(paragraphs):
            para = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
            para.alignment = overrides.get("align", align)
            if style.line_height:
                para.line_spacing = style.line_height
            if overrides.get("number"):
                prefixed = f"{overrides['number']}.  {text}"
            elif overrides.get("bullet"):
                prefixed = f"•  {text}"
            else:
                prefixed = text
            # `app.render.richtext` tags inside `text` (the editor's inline
            # rich-text formatting - see that module's own docstring) split
            # this one paragraph into several real runs, each with its own
            # bold/italic/underline/strike/sup-sub/colour/size/font on top
            # of this paragraph's own base style - the PDF export already
            # renders the identical markup as real HTML; a slide has no
            # HTML layer, so per-run OOXML formatting is the equivalent.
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
            if style.letter_spacing:
                for run in para.runs:
                    _set_letter_spacing(run, _pt_from_css_px(style.letter_spacing))
        return box

    async def _add_card_block(self, slide, block: Block, paragraphs: list[tuple[str, dict]]):
        """Quiz/exercise/case_study/challenge have no native OOXML or
        interactive-widget equivalent (and VBA macros are explicitly out of
        scope - a real security/compatibility risk, not a style choice) -
        this gives each a distinct, colour-coded bordered card with a small
        type label instead, so its purpose is obvious at a glance the same
        way it already is in the web editor/PDF view."""
        fill, label, accent_hex = _CARD_STYLES[block.type]
        accent = _hex_to_rgb(accent_hex)
        labelled = [(label, {"bold": True, "size": 11.0, "color": accent})] + paragraphs
        return await self._add_textbox(slide, block, labelled, fill=fill, force_rounded=True)

    # --- per-block-type renderers --------------------------------------------

    async def _add_block(self, slide, document: CourseDocument, block: Block, scale: float = 1.0) -> None:
        # Root-cause fix for a real, confirmed bug: a `<jargon term="...">...
        # </jargon>` tag (the interactive course player's own tappable-term
        # marker - see strip_jargon's docstring) is content, so it stays in
        # the stored Course Document; the PDF path (html_renderer.py) already
        # strips it at its own render boundary for exactly that reason, but
        # this exporter read `block.content` raw, so the literal markup -
        # including the malformed `</jargon}` typo strip_jargon already
        # defends against - rendered as visible garbage text on every
        # affected slide. Stripped once here, the same way, rather than
        # mutating the stored block.
        #
        # `strip_citation_markers` alongside it for the identical reason: a
        # citation marker ("[S1.3]"/"[G2.5]"/"[A7.2]") resolves only in the
        # editor's own citation UI (see that function's own docstring) - a
        # slide deck has no such UI either, so it needs the same render-
        # boundary cleanup the PDF path already gets.
        content = strip_citation_markers(strip_jargon(block.content))
        btype = block.type

        if btype == BlockType.HEADING:
            level = int(content.get("level") or 2)
            size = {1: 30.0, 2: 24.0, 3: 20.0, 4: 17.0}.get(level, 20.0)
            await self._add_textbox(slide, block, [(content.get("text", ""), {})], default_size=size, default_bold=True)

        elif btype == BlockType.PARAGRAPH:
            await self._add_textbox(slide, block, [(content.get("text", ""), {})])

        elif btype == BlockType.IMAGE:
            await self._add_image_block(slide, document, block, scale)

        elif btype == BlockType.QUOTE:
            paras = [(content.get("text", ""), {"italic": True})]
            attribution = content.get("attribution")
            if attribution:
                paras.append((f"— {attribution}", {"italic": True, "size": _effective_pt_size(block.style.font_size, 16.0) * 0.85}))
            await self._add_textbox(slide, block, paras)

        elif btype == BlockType.CALLOUT:
            title = content.get("title") or content.get("variant", "Note").replace("_", " ").title()
            await self._add_callout_box(slide, block, title, [content.get("text", "")])

        elif btype == BlockType.TIP:
            await self._add_callout_box(slide, block, content.get("title", "Pro Tip"), [content.get("text", "")])

        elif btype == BlockType.WARNING:
            await self._add_callout_box(slide, block, content.get("title", "Common Mistake"), [content.get("text", "")])

        elif btype == BlockType.SUMMARY:
            lines = [f"✓ {t}" for t in content.get("key_takeaways", [])]
            lines += [f"→ {t}" for t in content.get("next_steps", [])]
            await self._add_callout_box(slide, block, content.get("title", "Summary"), lines or [""])

        elif btype in _LIST_BLOCK_TYPES:
            title = content.get("title", "")
            items = content.get("items", [])
            paras: list[tuple[str, dict]] = []
            if title:
                paras.append((title, {"bold": True, "size": _effective_pt_size(block.style.font_size, 16.0) + 2}))
            if content.get("intro"):
                paras.append((content["intro"], {}))
            # BlockType.LIST's own `ordered` flag (see ListContent's
            # docstring) - learning_objectives/reflection never set it, so
            # they keep today's exact bullet-char behaviour unchanged. A
            # real counterpart to the `<ol>`/`<ul>` choice course.html.j2
            # now makes for the same content - a sequence where order is
            # part of the meaning gets real "1.", "2.", ... numbers here
            # too, not just a bullet character, the same distinction
            # `_add_textbox`'s "number" override (below) exists to draw.
            if content.get("ordered"):
                paras += [(item, {"number": i + 1}) for i, item in enumerate(items)]
            else:
                paras += [(item, {"bullet": True}) for item in items]
            await self._add_textbox(slide, block, paras or [("", {})])

        elif btype == BlockType.STORY:
            paras = []
            if content.get("title"):
                paras.append((content["title"], {"bold": True}))
            paras.append((content.get("text", ""), {}))
            if content.get("takeaway"):
                paras.append((f"Takeaway: {content['takeaway']}", {"italic": True}))
            await self._add_textbox(slide, block, paras)

        elif btype == BlockType.CASE_STUDY:
            paras = [(content.get("title", "Case Study"), {"bold": True})]
            for label, key in (("Context", "context"), ("Challenge", "challenge"), ("Outcome", "outcome")):
                if content.get(key):
                    paras.append((f"{label}: {content[key]}", {}))
            for action in content.get("actions", []):
                paras.append((action, {"bullet": True}))
            for lesson in content.get("lessons", []):
                paras.append((f"Lesson: {lesson}", {"bullet": True}))
            await self._add_card_block(slide, block, paras)

        elif btype in (BlockType.EXERCISE, BlockType.CHALLENGE):
            paras = [(content.get("title", "Exercise"), {"bold": True}), (content.get("instructions", ""), {})]
            paras += [(step, {"bullet": True}) for step in content.get("steps", [])]
            if content.get("expected_outcome"):
                paras.append((f"Expected outcome: {content['expected_outcome']}", {"italic": True}))
            await self._add_card_block(slide, block, paras)

        elif btype == BlockType.QUIZ:
            paras = [(content.get("title", "Knowledge Check"), {"bold": True})]
            for index, question in enumerate(content.get("questions", []), start=1):
                paras.append((f"{index}. {question.get('question', '')}", {"bold": True}))
                for option in question.get("options", []):
                    paras.append((option, {"bullet": True}))
                if question.get("answer"):
                    paras.append((f"Answer: {question['answer']}", {"italic": True}))
            await self._add_card_block(slide, block, paras)

        elif btype in (BlockType.CODE, BlockType.CODE_CELL):
            code = content.get("code", "")
            code_color = _hex_to_rgb(_CODE_CARD_TEXT)
            lines: list[tuple[str, dict]] = [("CODE", {"bold": True, "size": 11.0, "color": code_color})]
            lines += [(line or " ", {"color": code_color}) for line in code.splitlines()] or [("", {"color": code_color})]
            box = await self._add_textbox(slide, block, lines, default_size=12.0, fill=_CODE_CARD_FILL)
            for para in box.text_frame.paragraphs:
                for run in para.runs:
                    run.font.name = "Consolas"

        elif btype == BlockType.TABLE:
            self._add_table_block(slide, block)

        elif btype == BlockType.DIVIDER:
            line = slide.shapes.add_connector(
                MSO_CONNECTOR.STRAIGHT,
                _emu(block.layout.x), _emu(block.layout.y),
                _emu(block.layout.x + block.layout.width), _emu(block.layout.y),
            )
            line.line.color.rgb = _hex_to_rgb(block.style.border_color, "CCCCCC")

        else:  # pragma: no cover - exhaustive over BlockType today; a future
            # new block type falls back to a plain text box of its own preview
            # text rather than being silently dropped or crashing the export.
            preview = block.text_preview()
            if preview:
                await self._add_textbox(slide, block, [(preview, {})])

    async def _add_callout_box(self, slide, block: Block, title: str, lines: list[str]) -> None:
        paras: list[tuple[str, dict]] = [(title, {"bold": True, "size": _effective_pt_size(block.style.font_size, 16.0) + 1})]
        paras += [(line, {}) for line in lines]
        box = await self._add_textbox(
            slide, block, paras, fill=block.style.background or "F2F2F2", force_rounded=True
        )
        # A math-containing callout rasterises to a picture (see
        # `_add_textbox`'s own math check) - a picture shape has no text
        # frame/margins to set, and its PNG already has no extra padding.
        if box.has_text_frame:
            box.text_frame.margin_left = Pt(10)
            box.text_frame.margin_right = Pt(10)
            box.text_frame.margin_top = Pt(6)
            box.text_frame.margin_bottom = Pt(6)

    def _add_table_block(self, slide, block: Block) -> None:
        content = block.content
        columns = content.get("columns") or []
        rows = content.get("rows") or []
        n_cols = max(1, len(columns))
        n_rows = len(rows) + (1 if columns else 0)
        if n_rows == 0:
            return
        graphic_frame = slide.shapes.add_table(
            n_rows, n_cols, _emu(block.layout.x), _emu(block.layout.y), _emu(block.layout.width), _emu(max(block.layout.height, 20))
        )
        table = graphic_frame.table
        row_offset = 0
        if columns:
            for col_index, heading in enumerate(columns):
                cell = table.cell(0, col_index)
                cell.text = str(heading)
                for para in cell.text_frame.paragraphs:
                    for run in para.runs:
                        run.font.bold = True
                        run.font.size = Pt(13)
            row_offset = 1
        for row_index, row in enumerate(rows):
            cells = row.get("cells") if isinstance(row, dict) else getattr(row, "cells", [])
            for col_index in range(n_cols):
                value = cells[col_index] if col_index < len(cells) else ""
                cell = table.cell(row_index + row_offset, col_index)
                cell.text = str(value)
                for para in cell.text_frame.paragraphs:
                    for run in para.runs:
                        run.font.size = Pt(12)
        caption = content.get("caption")
        if caption:
            caption_top = block.layout.y + block.layout.height + 4
            cap_box = slide.shapes.add_textbox(_emu(block.layout.x), _emu(caption_top), _emu(block.layout.width), _emu(20))
            cap_para = cap_box.text_frame.paragraphs[0]
            cap_para.text = caption
            run = cap_para.runs[0] if cap_para.runs else cap_para.add_run()
            run.font.italic = True
            run.font.size = Pt(11)

    async def _add_image_block(self, slide, document: CourseDocument, block: Block, scale: float = 1.0) -> None:
        content = block.content
        path = content.get("path")
        width_px, height_px = block.layout.width, max(block.layout.height, 20)
        image: tuple[bytes, float, float] | None = None
        if path and content.get("generated"):
            image = await self._image_bytes_for(document.course_id, path, width_px, height_px)
        if image is None:
            placeholder = slide.shapes.add_textbox(_emu(block.layout.x), _emu(block.layout.y), _emu(width_px), _emu(height_px))
            placeholder.fill.solid()
            placeholder.fill.fore_color.rgb = RGBColor(0xEE, 0xEE, 0xEE)
            para = placeholder.text_frame.paragraphs[0]
            para.text = "Image not available"
            para.alignment = PP_ALIGN.CENTER
            if para.runs:
                para.runs[0].font.italic = True
                para.runs[0].font.color.rgb = RGBColor(0x88, 0x88, 0x88)
            return
        image_bytes, actual_w, actual_h = image
        # Root-cause fix for a real, confirmed bug: the picture used to be
        # forced to exactly width_px x height_px (the block's own, possibly
        # stale layout box - see `_rasterize_svg`'s docstring), which
        # stretched it to a different aspect ratio whenever that box didn't
        # match the image's real one. `_image_bytes_for` now returns the
        # image's own actual, aspect-ratio-correct size - placed centred
        # within the original box instead, so it is never stretched, and
        # (being no larger than the box in either dimension) never
        # overflows into whatever follows it on the slide either.
        pic_x = block.layout.x + (width_px - actual_w) / 2
        pic_y = block.layout.y + (height_px - actual_h) / 2
        slide.shapes.add_picture(BytesIO(image_bytes), _emu(pic_x), _emu(pic_y), _emu(actual_w), _emu(actual_h))
        caption = content.get("caption")
        figure_number = block.meta.figure_number
        if caption or figure_number:
            caption_top = block.layout.y + height_px + 4
            cap_box = slide.shapes.add_textbox(_emu(block.layout.x), _emu(caption_top), _emu(width_px), _emu(20))
            cap_para = cap_box.text_frame.paragraphs[0]
            cap_para.alignment = PP_ALIGN.CENTER
            # Bold "Figure N" lead-in as its own run, matching the PDF
            # export's .figure-label treatment, followed by the caption text
            # (if any) as a separate, non-bold run in the same paragraph.
            #
            # Root-cause fix for a real, confirmed bug: this font size used
            # to be a flat Pt(11) regardless of `scale` - but `block.layout`
            # above IS already scaled down on a rare overflow page (see
            # `_add_page`'s own `scale` and `_section_intro_caption_extra`'s
            # docstring). A narrower caption box at a FULL, un-scaled font
            # size wraps to MORE lines, not fewer - so the caption could end
            # up taller, not shorter, than `_section_intro_stacking_extra_height`'s
            # pre-scan assumed when it chose that very `scale`, defeating the
            # whole point of shrinking the page to make room. Scaling the
            # caption's own font size by the same factor as its box keeps the
            # number of wrapped lines - and therefore the real caption height
            # - exactly proportional to `scale`, matching every other scaled
            # text run on the page (see `_scaled_block`).
            caption_font_pt = 11.0 * scale
            if figure_number:
                label_run = cap_para.add_run()
                label_run.text = f"Figure {figure_number}" + (": " if caption else "")
                label_run.font.italic = True
                label_run.font.bold = True
                label_run.font.size = Pt(caption_font_pt)
            if caption:
                text_run = cap_para.add_run()
                text_run.text = caption
                text_run.font.italic = True
                text_run.font.size = Pt(caption_font_pt)

    # --- slide/page assembly -------------------------------------------------

    def _slide_size(self, document: CourseDocument) -> tuple[float, float]:
        """A single .pptx has exactly one global slide size - unlike PDF
        pages, which can each grow independently (see print.py's own
        per-page fitting), every slide here must share one canvas.

        Root-cause fix for a real, confirmed bug: this used to take the
        MAX width/height used by ANY page, reasoning that a shorter page
        would just get harmless blank space below its content. That
        holds for the modest, expected case (a last page that's naturally
        a little short) - it does not hold for a page that genuinely
        overflowed far past a normal page's height (print-fit's own "let
        the CSS grow the box" allowance for an unsplittable block, see
        layout.py). One such page is enough to stretch the shared canvas
        to an extreme, tall-and-narrow aspect ratio - confirmed on a real
        exported deck: 8.27in x 15.15in (ratio 0.55), far taller than
        even an A4 page - which does not make the outlier page "fit
        better"; it makes every OTHER, normal page render as a tiny
        sliver of content at the top of a mostly blank, badly
        proportioned canvas. The shared canvas is now the MODE (most
        common size) - the shape this course's pages actually,
        overwhelmingly use - and `_add_page` scales down the rare
        outlier page's own blocks to fit it instead, so one unusual page
        can no longer distort every normal slide in the deck."""
        if document.pages:
            widths = Counter(page.size.width for page in document.pages)
            heights = Counter(page.size.height for page in document.pages)
            return widths.most_common(1)[0][0], heights.most_common(1)[0][0]
        from app.schemas.document import PAGE_HEIGHT, PAGE_WIDTH

        return PAGE_WIDTH, PAGE_HEIGHT

    @staticmethod
    def _scaled_block(block: Block, scale: float) -> Block:
        """A copy of `block` with its own layout (and font size, so text
        keeps the same visual proportion to its now-smaller box) scaled
        down - never mutates the original, which the caller's next page
        (or the stored document) may still need at full size."""
        scaled = block.model_copy(deep=True)
        scaled.layout.x *= scale
        scaled.layout.y *= scale
        scaled.layout.width *= scale
        scaled.layout.height *= scale
        if scaled.style.font_size:
            scaled.style.font_size *= scale
        return scaled

    @staticmethod
    def _is_section_intro_image(block: Block) -> bool:
        return block.type == BlockType.IMAGE and (block.content.get("illustration_style") or "") == "section_intro"

    @staticmethod
    def _section_intro_caption_extra(block: Block, scale: float = 1.0) -> float:
        """How much extra height `_add_image_block`'s own caption box adds
        below a section_intro image - estimated the same way
        `_section_intro_pair_height` already estimates paragraph wrapping
        for this exact image (an estimate that errs high, not real text
        shaping - python-pptx cannot measure its own rendered text
        either). Shared by `_add_page`'s own stacking fix and its
        pre-scan (`_section_intro_stacking_extra_height`) below, so the
        two can never drift apart.

        `scale` must match whatever `_add_image_block` will actually use for
        this same block's caption font size (see its own docstring) - the
        pre-scan calls this at the default `scale=1.0` (full resolution,
        before any scale factor is even chosen yet), while `_add_page`'s
        real placement passes the page's final, chosen `scale`. Keeping the
        font size and the box width scaled by the SAME factor keeps the
        number of wrapped lines - and therefore this whole estimate -
        exactly proportional to `scale`, which is what makes the pre-scan's
        otherwise-unscaled estimate still a safe upper bound after the real,
        scaled-down caption is actually drawn."""
        caption = block.content.get("caption")
        figure_number = block.meta.figure_number
        if not caption and not figure_number:
            return 0.0
        caption_text = (f"Figure {figure_number}" + (": " if caption else "")) if figure_number else ""
        caption_text += caption or ""
        return 4.0 + text_height(
            caption_text, font_size=(11.0 / 0.75) * scale, width=block.layout.width, line_height=1.3
        )

    def _section_intro_stacking_extra_height(self, page_blocks: list[Block]) -> float:
        """Total extra vertical height every section_intro image+paragraph
        pair on this page will need once stacked (see `_add_page`'s own
        comment on why python-pptx cannot keep them co-positioned like the
        PDF path's CSS float does) - computed BEFORE the page's scale
        factor is chosen.

        Root-cause fix for a real, confirmed bug: `_add_page`'s scale
        factor used to come only from the page's own stored
        `page.size.height`, with no allowance at all for the extra height
        this pptx-only stacking transform inserts. On a real production
        page that was already most of the way down its own page height,
        that extra height alone (~230px, from converting what the PDF
        renders as text floating BESIDE the image into a vertical stack,
        plus the image's own caption) was enough to push a trailing CODE
        block almost entirely off the bottom of an otherwise normally-
        sized slide - a page.size.height comfortably inside the canvas
        gave no hint anything needed scaling at all."""
        total = 0.0
        index = 0
        while index < len(page_blocks):
            block = page_blocks[index]
            next_block = page_blocks[index + 1] if index + 1 < len(page_blocks) else None
            if self._is_section_intro_image(block) and next_block is not None and next_block.type == BlockType.PARAGRAPH:
                total += block.layout.height + self._section_intro_caption_extra(block) + _SECTION_INTRO_STACK_GAP
                index += 2
                continue
            index += 1
        return total

    async def _add_page(
        self, prs: Presentation, document: CourseDocument, page: Page, canvas: tuple[float, float]
    ) -> None:
        canvas_width, canvas_height = canvas
        blank_layout = prs.slide_layouts[6]  # the standard "blank" built-in layout
        slide = prs.slides.add_slide(blank_layout)
        if page.background:
            slide.background.fill.solid()
            slide.background.fill.fore_color.rgb = _hex_to_rgb(page.background, "FFFFFF")
        # This page is the rare outlier the shared canvas (see
        # `_slide_size`) wasn't sized for - scale its own blocks down to
        # fit rather than letting them run off the slide uncropped. The
        # page's OWN declared height is not the whole story here: any
        # section_intro stacking below inserts real extra height this
        # page's stored `page.size.height` never accounted for (see
        # `_section_intro_stacking_extra_height`'s own docstring) - folded
        # in up front so a page that stacking alone pushes past the canvas
        # gets scaled down too, not just a page that was already too tall
        # before any stacking happened.
        stacking_extra = self._section_intro_stacking_extra_height(page.blocks)
        scale = min(
            1.0,
            canvas_width / page.size.width,
            canvas_height / (page.size.height + stacking_extra),
        )
        page_blocks = page.blocks
        index = 0
        # Running total of extra vertical space the section_intro stacking
        # below has inserted so far on THIS page - every block after a
        # stacked pair must be pushed down by the same amount, or it lands
        # back where the pair's own (now taller) box used to end, overlapping
        # it exactly the same way the pair itself used to overlap.
        extra_shift = 0.0
        while index < len(page_blocks):
            block = page_blocks[index]
            try:
                placed = self._scaled_block(block, scale) if scale < 1.0 else block
                if extra_shift:
                    placed = block.model_copy(deep=True) if placed is block else placed
                    placed.layout.y += extra_shift
                # A section_intro image and the paragraph right after it
                # share the SAME stored x/y (see html_renderer.py's own
                # `is_section_intro_pair` handling and
                # app/course/document/layout.py's `_section_intro_pair_height`)
                # because the PDF path floats the image left and lets
                # Chromium's real CSS wrap the paragraph's text around it.
                # A real, confirmed bug: python-pptx has no float - placing
                # both shapes at that same position draws the image
                # directly on top of the paragraph's text. There is no
                # native pptx equivalent of CSS float, so instead of
                # overlapping, the paragraph is moved to start just below
                # the image - a vertical stack reads cleanly in a deck
                # even though it loses the PDF's side-by-side wrap.
                next_block = page_blocks[index + 1] if index + 1 < len(page_blocks) else None
                if self._is_section_intro_image(placed) and next_block is not None and next_block.type == BlockType.PARAGRAPH:
                    paragraph = self._scaled_block(next_block, scale) if scale < 1.0 else next_block.model_copy(deep=True)
                    stack_gap = _SECTION_INTRO_STACK_GAP * scale
                    # Root-cause fix for a real, confirmed bug: `_add_image_block`
                    # inserts its own caption box right below the image whenever
                    # the image has a caption/figure number (very common - this
                    # section_intro image almost always does) - this stacking
                    # fix used to push the paragraph down by only the image's
                    # own height plus `stack_gap`, with no allowance at all for
                    # that caption, so a wrapped (often multi-line, since the
                    # image is narrow) caption and the paragraph below it
                    # overlapped exactly the same way the image and paragraph
                    # used to before this stacking fix existed.
                    caption_extra = self._section_intro_caption_extra(placed, scale)
                    paragraph.layout.y = placed.layout.y + placed.layout.height + caption_extra + stack_gap
                    extra_shift += placed.layout.height + caption_extra + stack_gap
                    await self._add_block(slide, document, placed, scale)
                    await self._add_block(slide, document, paragraph, scale)
                    index += 2
                    continue
                await self._add_block(slide, document, placed, scale)
            except Exception as exc:  # noqa: BLE001 - one malformed block must
                # never take down the whole export; every other page/block
                # still needs to export successfully.
                log.warning(
                    "Skipped block %s (type=%s) on page %s during PPTX export: %s",
                    block.id, block.type, page.page_number, exc,
                )
            index += 1

    async def export_pptx(self, document: CourseDocument) -> bytes:
        prs = Presentation()
        canvas = self._slide_size(document)
        prs.slide_width = _emu(canvas[0])
        prs.slide_height = _emu(canvas[1])

        for page in document.pages:
            await self._add_page(prs, document, page, canvas)

        buffer = BytesIO()
        prs.save(buffer)
        data = buffer.getvalue()
        if not data:
            raise RenderError("PPTX rendering produced an empty file")
        return data

    async def export_pptx_to_disk(self, document: CourseDocument) -> Path:
        data = await self.export_pptx(document)
        path = self.storage.pptx_path(document.course_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        log.info("Exported %s (%s pages, %.1f KB)", path, len(document.pages), len(data) / 1024)
        return path


_service: PptxService | None = None


def get_pptx_service() -> PptxService:
    global _service
    if _service is None:
        _service = PptxService()
    return _service
