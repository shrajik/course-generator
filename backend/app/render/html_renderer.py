"""Course Document JSON -> HTML.

Pure, deterministic and AI-free: the PDF is just a projection of the document, so
rendering must never introduce content of its own.

Math/scientific notation: real typesetting (fractions, radicals, integrals,
Greek letters, sub/superscripts, chemistry formulas) via client-side KaTeX
(vendored under `static/katex/`, see STATIC_DIR below), not a server-side
markup parser. The key simplification: Jinja's own `{{ para }}` output is
HTML-escaped, but the browser reads it back as literal, un-escaped text via
`textContent` - which is exactly what KaTeX's `renderMathInElement` auto-
render scans to find `$...$`/`$$...$$` math spans (see course.html.j2's own
inline script). So LaTeX source the writer puts directly into paragraph/
list/heading text survives untouched through this whole pipeline and is
typeset correctly once KaTeX's script runs client-side - no new inline-
markup parsing step is needed here at all.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape

from app.course.document.builder import SOURCES_SECTION_KEY
from app.course.document.layout import image_box_height
from app.render.richtext import richtext_to_html
from app.schemas.blocks import BlockType
from app.course.document.code_cell import (
    cell_parts,
    code_lines,
    language_label,
    output_view,
)
from app.course.templates.docx_parser.placeholders import resolve
from app.schemas.document import Block, CourseDocument
from app.schemas.template import CourseTemplate

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

# Vendored once (see STATIC_DIR/katex/, copied from the `katex` npm package)
# rather than inlined into course.html.j2's own <style> block: KaTeX's CSS
# references its font files via relative `url(fonts/KaTeX_*.woff2)` paths,
# which only resolve correctly when the stylesheet is loaded via a real
# <link> at its own on-disk location - inlining the raw CSS text would
# break every one of those font references. Referenced by an absolute
# `file://` URI (mirroring TEMPLATES_DIR's own on-disk-path convention)
# so it resolves from wherever a course's exported HTML/PDF actually lives,
# not relative to that file's own location.
_KATEX_DIR = STATIC_DIR / "katex"


def _katex_uri(*parts: str) -> str:
    return (_KATEX_DIR / Path(*parts)).resolve().as_uri()

_environment = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(["html", "j2"]),
    trim_blocks=True,
    lstrip_blocks=True,
)

_PARAGRAPH_SPLIT = re.compile(r"\n{2,}")

# Matches the exact URL shape `app.course.document.builder._source_blocks`
# writes into a Sources paragraph's text ("{title} — {url}") - deliberately
# scheme-required (http/https only), so this never mistakes an ordinary
# word or a bare domain-looking string elsewhere in course prose for a link.
_LINK_URL_PATTERN = re.compile(r'https?://[^\s<>"\')\]]+')
# Trailing characters that read as sentence punctuation rather than part of
# the URL itself (a period ending the sentence, a comma before the next
# clause) - stripped from the link and re-appended as plain escaped text.
_LINK_TRAILING_PUNCTUATION = ".,;:!?"

# Blocks whose box should render its background/border chrome.
_PANEL_TYPES = {
    BlockType.CALLOUT,
    BlockType.TIP,
    BlockType.WARNING,
    BlockType.QUIZ,
    BlockType.EXERCISE,
    BlockType.CHALLENGE,
    BlockType.CASE_STUDY,
    BlockType.SUMMARY,
    BlockType.LEARNING_OBJECTIVES,
    BlockType.REFLECTION,
    BlockType.STORY,
    BlockType.IMAGE,
}


def _n(value: float | int) -> str:
    """Compact CSS numbers: 80.0 -> '80', 12.50 -> '12.5'."""
    number = float(value)
    return str(int(number)) if number.is_integer() else f"{number:g}"


def _code_panel_css(block: Block) -> str:
    """Code chrome lives on an inner panel so the caption stays readable."""
    style = block.style
    rules = ["display:block"]
    if style.background:
        rules.append(f"background:{style.background}")
    if style.color:
        rules.append(f"color:{style.color}")
    if style.font_family:
        rules.append(f"font-family:{style.font_family}")
    if style.font_size:
        rules.append(f"font-size:{_n(style.font_size)}px")
    if style.line_height:
        rules.append(f"line-height:{style.line_height}")
    if style.border_radius:
        rules.append(f"border-radius:{_n(style.border_radius)}px")
    if style.border_color:
        rules.append(f"border:{_n(style.border_width or 1)}px solid {style.border_color}")
    rules.append(f"padding:{_n(style.padding or 14)}px")
    return ";".join(rules) + ";"


def _css(block: Block, theme: dict[str, Any]) -> str:
    layout = block.layout
    style = block.style
    rules: list[str] = [
        f"left:{_n(layout.x)}px",
        f"top:{_n(layout.y)}px",
        f"width:{_n(layout.width)}px",
        f"min-height:{_n(layout.height)}px",
    ]
    if layout.z_index:
        rules.append(f"z-index:{layout.z_index}")
    if block.type in (BlockType.CODE, BlockType.CODE_CELL):
        # Everything visual is applied to the inner code panel instead. A code
        # cell must be in this branch too: without it the template's dark
        # code style (background, light text, padding) is painted on the WHOLE
        # block - head, code and output alike - and the output, drawn on its
        # own light box, inherits near-white text and becomes unreadable.
        return ";".join(rules) + ";"
    if style.font_family:
        rules.append(f"font-family:{style.font_family}")
    if style.font_size:
        rules.append(f"font-size:{_n(style.font_size)}px")
    if style.font_weight:
        rules.append(f"font-weight:{style.font_weight}")
    if style.line_height:
        rules.append(f"line-height:{style.line_height}")
    if style.color:
        rules.append(f"color:{style.color}")
    if style.align:
        rules.append(f"text-align:{style.align}")
    if style.italic:
        rules.append("font-style:italic")
    if style.letter_spacing:
        rules.append(f"letter-spacing:{_n(style.letter_spacing)}px")
    if block.type in _PANEL_TYPES:
        if style.background:
            rules.append(f"background:{style.background}")
        if style.border_color:
            width = style.border_width or 1
            rules.append(f"border:{_n(width)}px solid {style.border_color}")
        if style.border_radius:
            rules.append(f"border-radius:{_n(style.border_radius)}px")
        if style.padding:
            rules.append(f"padding:{_n(style.padding)}px")
    elif style.background:
        rules.append(f"background:{style.background}")
    if block.type is BlockType.IMAGE:
        rules.append("overflow:hidden")
    return ";".join(rules) + ";"


# `<jargon term="...">term</jargon>` is a *content* marker: the interactive
# course player turns it into a tappable term with a definition, so it stays
# in the stored Course Document. A PDF has no such affordance, and Jinja's
# autoescaping would render the tag as visible text, so it is stripped here -
# at the render boundary only, leaving the document itself untouched.
#
# Deliberately tolerant: a malformed, unclosed or otherwise unexpected jargon
# tag is removed too, so nothing of this shape can reach a PDF again whatever
# the writer emits.
# Attribute-aware rather than a plain `[^>]*`: a term can legitimately
# contain ">" (for example term="Focus > Busyness"), and a naive match would
# stop at that character and leave the rest of the tag visible.
_JARGON_TAG = re.compile(
    r"""</?\s*jargon\b(?:[^>"']|"[^"]*"|'[^']*')*>""",
    re.IGNORECASE,
)
# A real, confirmed writer quirk: a closing tag occasionally comes back as
# `</jargon}` (a `}` where `>` belongs - apparently confused with a
# different interpolation syntax) instead of a well-formed `</jargon>`.
# `_JARGON_TAG` above requires a real `>` to terminate the match at all, so
# that malformed form survives it untouched and reaches the PDF as literal
# text - this second, narrower pattern catches exactly that one broken
# shape (never a bare "}" anywhere else in the text, only right after
# "jargon").
_JARGON_CLOSE_TAG_TYPO = re.compile(r"</\s*jargon\s*}", re.IGNORECASE)


def strip_jargon(value: Any) -> Any:
    """Remove jargon tags from a string, or from every string nested inside a
    list or dict.

    Returns new objects rather than editing in place, so the caller's
    `Block.content` - which the course player still needs the tags in - is
    never mutated.
    """
    if isinstance(value, str):
        return _JARGON_TAG.sub("", _JARGON_CLOSE_TAG_TYPO.sub("", value))
    if isinstance(value, list):
        return [strip_jargon(item) for item in value]
    if isinstance(value, dict):
        return {key: strip_jargon(item) for key, item in value.items()}
    return value


# A citation marker ("[S1.3]", "[G2.5]", "[A7.2]" - see app.schemas.research's
# `render_source_excerpts`/`render_knowledge_excerpts`/
# `render_artifact_excerpts`) is, exactly like a jargon tag just above, a
# *content* marker meant for the interactive EDITOR's own citation UI
# (frontend/src/components/blocks/CitationBadge.tsx turns it into a
# clickable, labelled badge) - never for a learner reading a static PDF/HTML
# export, which has no such UI at all and would otherwise show the raw
# bracket text verbatim. A real, confirmed production case: a client-
# reviewed course shipped "...by job function [A14.1]." in a "Pro tip"
# callout, with the client asking "What is A14.1?" - the citation itself is
# perfectly legitimate (it resolves correctly in the editor), the export
# path is simply the wrong audience for it. Stripped here, at the render
# boundary only (mirroring `strip_jargon` immediately above, never the
# stored Course Document itself, which the editor still needs the real
# marker in).
_CITATION_MARKER = re.compile(r"\s?\[[A-Z]\d+(?:\.\d+)?\]")


def strip_citation_markers(value: Any) -> Any:
    """Remove citation markers from a string, or from every string nested
    inside a list or dict - same shape and same never-mutate-the-original
    contract as `strip_jargon` above."""
    if isinstance(value, str):
        return _CITATION_MARKER.sub("", value)
    if isinstance(value, list):
        return [strip_citation_markers(item) for item in value]
    if isinstance(value, dict):
        return {key: strip_citation_markers(item) for key, item in value.items()}
    return value


def _strip_render_only_markers(value: Any) -> Any:
    """The combined render-boundary cleanup every learner-facing text value
    needs: jargon tags AND citation markers, neither of which belong in a
    static export. Used at every external call site instead of
    `strip_jargon` alone - see that function's own docstring and
    `strip_citation_markers`'s for why each exists independently (the
    editor/course-player still needs jargon tags; citation markers resolve
    only in the editor's own UI) and are only ever composed here, at render
    time.

    Deliberately does NOT also render richtext markup (see `_render_prose`
    below for that) - this function's one other caller
    (`inline_fragments[path]`, a concept_experience/toc block) is already a
    complete, pre-built, trusted raw HTML fragment, not user-authored
    prose; running it through `richtext_to_html`'s leaf-text escaping would
    HTML-escape that fragment's own `<div>`/`<span>` markup into visible
    `&lt;div&gt;` text, breaking the inlined diagram entirely - a real,
    confirmed regression caught by this module's own test suite."""
    return strip_citation_markers(strip_jargon(value))


def _render_prose(value: Any) -> Any:
    """Like `_strip_render_only_markers`, plus a final step rendering
    inline richtext markup (`<b>`/`<i>`/`<color c="...">`/etc. - see
    app.render.richtext) into real HTML instead of stripping it: unlike
    jargon/citations, bold/italic/font/color formatting is meant to survive
    the export, not be removed from it. Scoped to genuine user-authored
    prose only (`Block.content`/ordinary paragraphs) - never Sources
    reference lines (those go through `_linkify`'s own separate escaping,
    which would double-escape or mis-scan a Markup-wrapped string) and
    never a pre-built HTML fragment (see `_strip_render_only_markers`'s own
    docstring for why).

    `richtext_to_html` always returns a `Markup` (even when a value has no
    richtext tags at all), which is exactly what lets this one choke point
    keep covering every block type's `content`/`paragraphs` with no
    template changes needed - Jinja's `{{ para }}` already renders a
    `Markup` unescaped (the same mechanism `_linkify` uses for Sources
    paragraphs), and `richtext_to_html` does its own leaf-text escaping
    first, so a plain string with no markup renders byte-identically to
    Jinja's own default autoescape."""
    return richtext_to_html(_strip_render_only_markers(value))


def _code_context(block: Block) -> dict[str, Any]:
    """A static code block is drawn as the cell's code box - without a Run
    button, status or output."""
    offset = int(block.content.get("code_line_offset") or 0)
    return {
        "label": language_label(str(block.content.get("language") or "")),
        "continued": bool(block.meta.continued),
        "rows": [
            {"n": offset + index + 1, "text": strip_jargon(line)}
            for index, line in enumerate(code_lines(str(block.content.get("code") or "")))
        ],
    }


def _cell_context(block: Block) -> dict[str, Any]:
    """Everything the PDF template needs to draw a code cell.

    Only the recorded result is ever drawn - nothing is executed or invented at
    render time - and it is drawn only while it still belongs to the cell's
    code (see code_cell.output_view). Language, status, stdout, stderr and the
    time are all taken from the normalised result; nothing here knows or cares
    which language ran or how.
    """
    parts = cell_parts(block.content)
    view = output_view(block.content)
    return {
        "label": language_label(str(block.content.get("language") or "")),
        "continued": parts.continued,
        "show_code": parts.show_code,
        "show_output": parts.show_output,
        "rows": [
            {"n": parts.first_line_number + index, "text": strip_jargon(line)}
            for index, line in enumerate(parts.lines)
        ],
        "out": {
            "state": view.state,
            "label": view.label,
            "message": view.message,
            "has_body": view.has_body,
            "is_empty": view.is_empty,
            "stdout": strip_jargon(view.stdout),
            "stderr": strip_jargon(view.stderr),
            "truncated": view.truncated,
        },
    }


def _paragraphs(block: Block) -> list[str]:
    text = str(block.content.get("text") or "")
    return [part.strip() for part in _PARAGRAPH_SPLIT.split(text) if part.strip()]


def _linkify(text: str) -> Markup:
    """Turn `http(s)://` URLs embedded in plain text into real, clickable
    `<a>` tags - scoped to the Sources page only (see its one call site
    below), never applied to ordinary chapter prose, matching the feature's
    own "inspect the existing Sources section" scope.

    Every non-URL run is escaped exactly as Jinja's autoescape already
    would (this function is the one place that escaping happens for a
    Sources paragraph, since returning `Markup` opts the whole string out
    of the template's own autoescape) - only the recognised URL substring
    itself becomes a real anchor tag. `target="_blank" rel="noreferrer"`
    matches the same external-link contract already used elsewhere in this
    app's frontend (see frontend/src/components/editor/QualityPanel.tsx)
    and the parallel frontend/src/lib/content/links.ts parser, so a source
    link behaves identically whether read as an editor/PDF export or the
    live preview."""
    pieces: list[str] = []
    cursor = 0
    for match in _LINK_URL_PATTERN.finditer(text):
        start, end = match.span()
        if start > cursor:
            pieces.append(str(escape(text[cursor:start])))
        url = match.group(0)
        trail = ""
        while url and url[-1] in _LINK_TRAILING_PUNCTUATION:
            trail = url[-1] + trail
            url = url[:-1]
        if not url:  # the "URL" was pure punctuation - nothing left to link
            pieces.append(str(escape(trail)))
            cursor = end
            continue
        safe_url = escape(url)
        pieces.append(f'<a href="{safe_url}" target="_blank" rel="noreferrer">{safe_url}</a>')
        if trail:
            pieces.append(str(escape(trail)))
        cursor = end
    if cursor < len(text):
        pieces.append(str(escape(text[cursor:])))
    return Markup("".join(pieces))


def _source_paragraphs(block: Block) -> list[str | Markup]:
    """Like `_paragraphs`, but for a Sources-section block specifically -
    each paragraph's URL (if any) renders as a real link. Only ever called
    for `block.meta.section_key == SOURCES_SECTION_KEY` (see its call site),
    so this never changes how an ordinary chapter paragraph renders."""
    return [_linkify(_strip_render_only_markers(part)) for part in _paragraphs(block)]


def _image_src(block: Block, asset_prefix: str) -> str | None:
    path = block.content.get("path")
    if not path:
        return None
    return f"{asset_prefix}{path}"


def render_document_html(
    document: CourseDocument,
    template: CourseTemplate,
    *,
    asset_prefix: str = "../",
    language: str = "en",
    inline_fragments: dict[str, str] | None = None,
) -> str:
    theme = template.theme.model_dump(mode="json")
    theme.update(document.meta.theme or {})
    # Resolved values, so the stylesheet never has to express a fallback: an
    # uploaded template that specified no heading face still gets the body
    # face here rather than an empty font-family declaration.
    theme["heading_family"] = theme.get("heading_font_family") or theme["font_family"]
    theme["heading_ink"] = theme.get("heading_color") or theme["text_color"]
    theme["table_border"] = theme.get("table_border_color") or theme["border_color"]
    theme["table_header_bg"] = theme.get("table_header_background") or "transparent"
    theme.setdefault("paragraph_spacing_em", 0.4)
    # Always the template's own value: documents built before this setting
    # was honoured stored the old `false` default in meta.theme, which would
    # otherwise strip the page numbers they have always shown.
    theme["show_page_numbers"] = template.theme.show_page_numbers
    # A DOCX header/footer usually contains placeholders ("{{COURSE_TITLE}} |
    # {{CHAPTER_TITLE}}"). Resolve the ones this renderer can actually know;
    # anything unsupported stays visible as written rather than becoming an
    # empty string (see docx_parser.placeholders.resolve).
    context = {
        "course_title": document.course_title,
        "audience": document.meta.audience or "",
        "language": language,
    }
    theme["header_line"] = resolve(theme.get("header_text") or "", context)
    theme["footer_line"] = resolve(theme.get("footer_text") or "", context)
    geometry = template.theme.geometry()
    inline_fragments = inline_fragments or {}

    pages: list[dict[str, Any]] = []
    for page in document.pages:
        blocks: list[dict[str, Any]] = []
        page_blocks = page.blocks
        index = 0
        while index < len(page_blocks):
            block = page_blocks[index]
            # A section_intro image (see app.course.document.layout.
            # flow_blocks/_section_intro_pair_height) and the paragraph it
            # was paired with share ONE combined reserved box - rendered
            # here as ONE dict (not two) so the template can put them both
            # in real document flow inside that one box, letting Chromium's
            # actual CSS float wrap the paragraph's text around the image -
            # real per-block `position:absolute` (every other block's own
            # scheme) would defeat float entirely, since float only affects
            # normal-flow siblings. The now-consumed paragraph is skipped
            # (index += 2) so it's never ALSO emitted as its own block.
            next_block = page_blocks[index + 1] if index + 1 < len(page_blocks) else None
            is_section_intro_pair = (
                block.type is BlockType.IMAGE
                and (block.content.get("illustration_style") or "") == "section_intro"
                and next_block is not None
                and next_block.type is BlockType.PARAGRAPH
            )
            if is_section_intro_pair:
                paragraph = next_block
                blocks.append(
                    {
                        "type": "section_intro_pair",
                        "content": {},
                        "css": _css(paragraph, theme),
                        # Missing here was a real, confirmed bug: the generic
                        # block path two cases below already strips jargon
                        # from its own `paragraphs` (line ~431) - this
                        # section_intro-paired paragraph is rendered through
                        # a completely separate branch (see this block's own
                        # comment above on why it's one combined dict, not
                        # two), so it needs the exact same call explicitly;
                        # without it, a real `<jargon term="...">...</jargon>`
                        # tag rendered as literal, visible markup in the PDF
                        # on every section that pairs an image with its
                        # lead-in paragraph - the majority of this
                        # template's own sections (Concept/Process/Case/How
                        # It Works/Technical Example/Best Practices/Common
                        # Mistakes all use this exact pairing).
                        "paragraphs": _render_prose(_paragraphs(paragraph)),
                        "image_src": _image_src(block, asset_prefix),
                        "image_width": round(block.layout.width, 2),
                        "image_height": round(block.layout.height, 2),
                        "alt": ""
                        if block.content.get("decorative")
                        else (
                            block.content.get("alt")
                            or block.content.get("alt_text")
                            or block.content.get("purpose")
                            or ""
                        ),
                        "inline_html": None,
                        "image_box": round(block.layout.height, 2),
                        "panel_css": "",
                        "accent": paragraph.style.accent_color or theme.get("accent_color"),
                        "accent_soft": theme.get("surface_color"),
                        "divider_color": paragraph.style.border_color or theme.get("border_color"),
                    }
                )
                index += 2
                continue

            # A concept_experience or toc block is a self-contained static
            # fragment (inline <style>, no script) - an <img src="foo.html">
            # cannot render it at all, so its own markup is inlined straight
            # into the page DOM instead (the caller supplies it, already read
            # from disk, so this function stays filesystem-agnostic). Every
            # other block keeps using image_src, unchanged.
            inline_html = None
            path = block.content.get("path")
            if block.content.get("kind") in ("concept_experience", "toc") and path in inline_fragments:
                # Generated fragments are built from the same AI text, so they
                # can carry the marker too.
                inline_html = _strip_render_only_markers(inline_fragments[path])
            blocks.append(
                {
                    "type": block.type.value,
                    # One choke point: every block type reads its text from
                    # `content` or `paragraphs`, so rendering both covers
                    # headings, tables, quizzes, lists, exercises and captions
                    # without touching each branch of the Jinja template.
                    "content": _render_prose(block.content),
                    "css": _css(block, theme),
                    "paragraphs": (
                        _source_paragraphs(block)
                        if block.meta.section_key == SOURCES_SECTION_KEY
                        else _render_prose(_paragraphs(block))
                    ),
                    "image_src": _image_src(block, asset_prefix),
                    "inline_html": inline_html,
                    "image_box": round(image_box_height(block), 2),
                    "figure_number": block.meta.figure_number,
                    "code": _code_context(block) if block.type is BlockType.CODE else None,
                    "cell": _cell_context(block) if block.type is BlockType.CODE_CELL else None,
                    "accent": block.style.accent_color or theme.get("accent_color"),
                    # Only ever consumed by a `table` block's header-row
                    # background (course.html.j2's one `b.accent_soft`
                    # reference) - must read the SAME `block.style.accent_color`
                    # the live editor's TableBlock.tsx already reads for its
                    # own header background, or a colour picked there
                    # (PropertiesPanel.tsx's "Header background" field) would
                    # render correctly in the editor but silently revert to
                    # the theme's fixed surface_color in the exported PDF - a
                    # real, confirmed mismatch this line used to have.
                    "accent_soft": block.style.accent_color or theme.get("surface_color"),
                    "divider_color": block.style.border_color or theme.get("border_color"),
                }
            )
            index += 1
        pages.append(
            {
                "number": page.page_number,
                "width": page.size.width,
                "height": page.size.height,
                # A real, confirmed bug this closes: the exported PDF's
                # physical page size came from ONE global `@page` rule
                # (`page_width`/`page_height` below, the template's fixed
                # geometry), while a page's own `.page` div can legitimately
                # be taller - `flow_blocks`'s "fresh page, unsplittable and
                # taller than a page" fallback, or the editor's own
                # `growBlock`, can grow a CONTENT page (reflowed back to
                # size by `paginate_for_print` before this ever runs), but
                # a cover/TOC page is deliberately exempt from that reflow
                # (`_needs_repagination` - "cover and contents pages are
                # generated at sheet size") since it's generated fresh at
                # the template's fixed height every time and was never
                # expected to grow - until a user edits its content in the
                # editor. A page taller than the one global `@page` size
                # forces Chromium to spill the excess onto a genuinely
                # blank EXTRA physical page (confirmed on a real exported
                # course: a cover page stored at 1158px against a fixed
                # 1123px sheet produced 25 physical PDF pages for a 24-page
                # document, with page 2 entirely blank and every later page
                # shifted by one). A named `@page` rule per page (below,
                # `page_name`), with the CSS `page` property pointing a
                # `.page` div at its own rule, makes EVERY page's physical
                # PDF size match its own real height - confirmed Chromium
                # honours this (it already renders with
                # `prefer_css_page_size=True`) - so no page, of any kind,
                # can ever force this spillover again, regardless of how it
                # came to be taller than the template's usual page.
                "page_name": f"pg{page.page_number}",
                "background": page.background or theme.get("page_background", "#ffffff"),
                "blocks": blocks,
                "show_footer": page.kind == "content",
            }
        )

    jinja_template = _environment.get_template("course.html.j2")
    return jinja_template.render(
        document=document,
        pages=pages,
        theme=theme,
        language=language,
        page_width=geometry.width,
        page_height=geometry.height,
        margin_x=geometry.margin_x,
        katex_css_uri=_katex_uri("katex.min.css"),
        katex_js_uri=_katex_uri("katex.min.js"),
        katex_auto_render_uri=_katex_uri("auto-render.min.js"),
        katex_mhchem_uri=_katex_uri("mhchem.min.js"),
    )
