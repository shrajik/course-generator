"""Deterministic layout engine.

Estimates each block's height, then flows blocks into fixed-size pages, splitting
long paragraphs / code / lists across page boundaries. The engine writes absolute
`layout` coordinates into the Course Document so the PDF renderer (and later the
visual editor) can position blocks without re-deriving anything.

Heights are estimates, not a full text-shaping engine. The CSS deliberately uses
`min-height`, so a slightly under-estimated block grows rather than clipping.
"""

from __future__ import annotations

import math
import re
from typing import Any

from app.course.document.code_cell import (
    CAPTION_GAP as CELL_CAPTION_GAP,
    HEAD_H as CELL_HEAD_H,
    MIN_CODE_LINES_PER_FRAGMENT,
    ROW_H as CELL_ROW_H,
    cell_body_height,
    code_box_height,
    code_lines,
    output_box_height,
    output_view,
    static_code_height,
)
from app.schemas.blocks import VISUAL_BLOCK_TYPES, BlockType
from app.schemas.template import PageGeometry
from app.schemas.document import (
    CONTENT_HEIGHT,
    CONTENT_WIDTH,
    PAGE_MARGIN_TOP,
    Block,
)

BLOCK_GAP = 18.0
SECTION_GAP = 26.0
MIN_ORPHAN_SPACE = 140.0  # don't leave a heading alone at the bottom of a page

# A page must already hold at least this much *absolute* content before this
# module will break it early to keep a visual with its lead-in text (see
# flow_blocks) - without this floor, a barely-started page (say, just a lone
# heading) would keep breaking itself almost immediately, producing a string
# of near-empty pages instead of the rare, deliberate early break this is
# meant to be. Deliberately a fixed pixel amount, not a fraction of the page:
# a percentage floor (this used to be 35% of CONTENT_HEIGHT) blocks the break
# on a page that's already substantially, genuinely full of text just because
# it hasn't crossed an arbitrary ratio - which is exactly the "text-heavy
# page can't make room for its visual" gap this module exists to close.
#
# Tried raising this to close a specific observed case (a block already
# forced onto its own fresh page, then abandoned again moments later by the
# very next bridging decision) - measured on a real course and reverted: it
# helped that one spot but made the overall page count WORSE elsewhere
# (fewer legitimate early breaks fired, so more visuals landed without
# their lead-in and needed their own separate, less efficient placement).
# This constant trades one failure mode for another at any value; the real
# fix for oversized-visual waste lives in shrink_image_width_to_fit instead.
_MIN_CONTENT_BEFORE_EARLY_BREAK = 150.0

# Real, measured root cause of a spacing/pagination defect PdfSpacingQA
# flags on a genuinely generated course (see app.services.pdf_spacing_qa):
# several of this module's own "does it fit here" checks reject a block by
# only a SMALL margin (confirmed via instrumented runs on a real course:
# e.g. a section_intro pair needing 236.1px against 202.4px available -
# short by 33.7px out of a page that still had over 700px left to fill),
# yet the rejection forfeits the ENTIRE remaining page. Most of these
# checks compare against conservatively-padded height ESTIMATES (this
# file's own stated philosophy: "estimates should err high" - see _SAFETY
# above), so a block that's "over" by a small margin is very often one that
# would genuinely have fit at its REAL rendered height; even for a block
# whose height is exact rather than padded (an image's is - aspect ratio
# times width, no safety factor), this module's own top-of-file docstring
# already establishes why a small overflow is safe regardless: "the CSS
# deliberately uses min-height, so a slightly under-estimated block grows
# rather than clipping" - the box is absolutely positioned with nothing
# else below it on that page, so growing past the nominal boundary costs
# only a little of the page's own bottom margin, never another block.
#
# This tolerance lets a current-page fit check accept a block that's over
# by up to this many pixels, instead of forfeiting the rest of the page for
# a miss the conservative estimate itself made likely to be illusory. The
# ceiling is deliberately small and grounded in the one real, physical
# constraint that matters here, not guessed: the exported PDF's own footer
# (app/render/templates/course.html.j2's `.footer` rule - `bottom: 34px`,
# `padding-top: 8px`, an 11px line) sits with its own top edge roughly 32px
# above CONTENT_HEIGHT's nominal bottom boundary. A block overflowing past
# that boundary by less than this tolerance still lands safely inside that
# gap, never reaching the footer's border-top line - comfortably inside the
# PAGE_MARGIN_BOTTOM (88px) reserve either way. Applied only to "does this
# fit on the page I'm already building" checks, never to "does this fit a
# FRESH, empty page" checks (those stay exact - a block that's genuinely
# too large for an entire page is a different problem this tolerance isn't
# meant to paper over).
#
# Public (not `_`-prefixed): app.course.document.builder's own _page_size_for
# needs this SAME number - a real, confirmed bug otherwise: flow_blocks
# places a block ending just inside this tolerance and calls the page done,
# but _page_size_for used a stricter, zero-tolerance "fits" check of its
# own, so it grew that page's OWN declared size past the fixed print sheet
# height for a block flow_blocks had already decided needed no such thing -
# and a `.page` div taller than the sheet makes Chromium's print engine
# insert its own, uncontrolled page break, stranding whatever's left on a
# near/fully-blank extra PDF page (confirmed by rendering a real export:
# a page ending 17.9px into this tolerance - safely short of the footer -
# still grew to 1140.86px, 17.86px past the 1123px sheet, producing exactly
# one genuinely blank physical PDF page). Keeping both checks reading the
# same constant is what keeps them from drifting apart like this again.
NEAR_FIT_TOLERANCE = 20.0

# `_is_visual_pair` (flow_blocks, below) abandons the CURRENT page's
# remaining space the instant a back-to-back visual pair doesn't fit it -
# correct when what's abandoned is small (the tiny-icon case it exists
# for), but a real, confirmed regression when it isn't: a real course had a
# `table` block miss fitting alongside the `code` block right after it by
# just 3.3px out of ~400px available, and the existing all-or-nothing check
# threw the WHOLE ~400px away rather than place the table (which fits
# easily alone) and let only the trailing block move on. Re-running every
# real course in backend/data/courses/ through this module confirmed the
# fix below (gating the break on this budget) closes cases like that one
# with zero regressions - 282 -> 232 pdf_spacing_qa findings, 0 courses
# newly over the gate's own 15%-blank threshold that weren't already over
# it. Matches that threshold's own number (not imported - this module is
# beneath the services layer; see NEAR_FIT_TOLERANCE's own precedent just
# above for the same kind of deliberate, documented duplication) so both
# modules agree on what "too much to throw away" means.
#
# Deliberately NOT applied to `_pending_visual_run`'s own, separate
# early-break decision just below (text bridging to its explanatory
# visual) even though that one SHOWS the identical shape of waste on some
# real courses - confirmed via backend/tests/test_layout.py, that
# function's bridging guarantee is a deliberate, already-tested trade-off
# in the other direction (stranding a visual without its lead-in text is
# treated as WORSE than the blank space spent to avoid it, by design - see
# e.g. test_a_visual_is_never_stranded_alone_on_a_page_with_no_lead_in_text,
# which accepts a page left ~58% blank specifically to keep that pairing).
# Applying this same budget there breaks that deliberate guarantee instead
# of the unintentional one; _is_visual_pair's two-visuals-with-no-text-
# relationship case has no such designed trade-off backing it, so it's the
# only one of the two this budget is safe to touch.
_MAX_EARLY_BREAK_WASTE = 0.15 * CONTENT_HEIGHT

# How many upcoming non-visual blocks this module will bridge over to find a
# pending visual worth protecting. The writer rarely stacks more than one or
# two paragraphs before a diagram/image; bounding the scan keeps the check
# cheap and stops it from pulling in content that has nothing to do with the
# decision at hand.
_VISUAL_LOOKAHEAD_LIMIT = 3

# Average glyph advance as a fraction of the font size, calibrated against the
# metrics of the fonts Chromium actually falls back to (DejaVu / Liberation /
# Helvetica class). Bold faces are noticeably wider.
_SANS_RATIO = 0.53
_MONO_RATIO = 0.61
_BOLD_FACTOR = 1.12
# Estimates should err high: extra whitespace is harmless, overlap is not.
_SAFETY = 1.06

_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")

_DEFAULT_FONT_SIZE: dict[BlockType, float] = {
    BlockType.HEADING: 26.0,
    BlockType.CODE: 12.5,
    BlockType.CODE_CELL: 12.5,
    BlockType.TABLE: 13.5,
    BlockType.QUOTE: 16.0,
}


def _font_size(block: Block) -> float:
    return float(
        block.style.font_size or _DEFAULT_FONT_SIZE.get(block.type, 15.0)
    )


def _line_height(block: Block) -> float:
    if block.style.line_height:
        return float(block.style.line_height)
    return 1.28 if block.type is BlockType.HEADING else 1.6


def _padding(block: Block) -> float:
    return float(block.style.padding or 0.0)


def wrapped_line_count(text: str, chars_per_line: int, *, wrap_words: bool = True) -> int:
    """Greedy word wrap - matches how a browser breaks lines far better than
    dividing the character count."""
    lines = 0
    for raw_line in str(text).split("\n"):
        if not raw_line.strip():
            lines += 1
            continue
        if not wrap_words:
            lines += max(1, math.ceil(len(raw_line) / chars_per_line))
            continue
        used = 0
        started = False
        for word in raw_line.split():
            needed = len(word) if not started else len(word) + 1
            if started and used + needed > chars_per_line:
                lines += 1
                used = len(word)
            else:
                used += needed
                started = True
            while used > chars_per_line:  # a single word longer than the line
                lines += 1
                used -= chars_per_line
        lines += 1
    return max(lines, 1)


def text_height(
    text: str,
    *,
    font_size: float,
    width: float,
    line_height: float = 1.6,
    mono: bool = False,
    bold: bool = False,
) -> float:
    """Estimate the rendered height of a text run."""
    if not text:
        return 0.0
    ratio = _MONO_RATIO if mono else _SANS_RATIO
    if bold:
        ratio *= _BOLD_FACTOR
    chars_per_line = max(int(width / (font_size * ratio)), 8)
    lines = wrapped_line_count(text, chars_per_line, wrap_words=not mono)
    return lines * font_size * line_height * _SAFETY


def _list_height(items: list[Any], *, font_size: float, width: float, lh: float) -> float:
    total = 0.0
    for item in items:
        total += text_height(
            f"• {item}", font_size=font_size, width=width - 20, line_height=lh
        ) + 4
    return total


MAX_IMAGE_HEIGHT = 430.0
# A deterministic SVG diagram (flow_chart, hierarchy, data_flow_diagram, ...)
# is not a fixed-aspect decorative photo - a diagram with many nodes
# genuinely needs real vertical room (a 14-node flow_chart can easily be
# 800px+ tall at its natural width). Capping it at the same MAX_IMAGE_HEIGHT
# a small photo uses forces a WIDTH-locked box (CONTENT_WIDTH stays fixed)
# into a much shorter height, and since the actual `<img>` keeps its aspect
# ratio (`max-height:100%; width:auto` - see course.html.j2), that shrinks
# the rendered WIDTH just as drastically - confirmed: a real 880x1904
# flow_chart rendered at ~199px wide under the old flat cap, unreadably
# small. This mirrors concept_experience's own ceiling (_MAX_HEIGHT in
# concept_experience_renderer.py) - "as tall as reasonably fits one page,
# no more" - rather than a size meant for a small decorative picture.
MAX_DIAGRAM_IMAGE_HEIGHT = CONTENT_HEIGHT - 100.0
DEFAULT_IMAGE_ASPECT = 0.5625  # 16:9 until the real asset is measured


def caption_height(block: Block) -> float:
    caption = block.content.get("caption")
    if not caption:
        return 0.0
    pad = _padding(block)
    width = float(block.layout.width or CONTENT_WIDTH) - 2 * pad
    return text_height(str(caption), font_size=12.5, width=width, line_height=1.45) + 8


# Kinds whose own renderer already caps its height at roughly one page and
# reports the real (not fixed-aspect) result via content.width/height - see
# app.render.concept_experience_renderer.estimate_pixel_size and
# app.render.toc_renderer.estimate_toc_pixel_size. Every block after one of
# these on the page is positioned from that estimate, so re-capping it here
# with MAX_IMAGE_HEIGHT would silently reintroduce the exact overlap those
# estimates exist to prevent.
_UNCAPPED_IMAGE_KINDS = {"concept_experience", "toc"}


# A picture whose generation failed shows a one-line "Visual unavailable"
# strip, not an empty frame the size of the picture it should have been.
MISSING_IMAGE_BOX_HEIGHT = 36.0


def image_generation_failed(block: Block) -> bool:
    """An image with no file for a REASON worth showing the compact
    "Visual unavailable" placeholder for - either a genuine technical/
    provider failure (`error` is set), or a confirmed QA rejection
    (`omitted_after_qa_failure` is set - see ImageContent's own docstring on
    that field; production risk follow-up, a real, confirmed defect: before
    this field existed, a QA-omitted image fell through to the "simply not
    generated yet" case below and reserved a full ~382pt image-sized blank
    region instead of this 36pt strip). An image that has simply not been
    generated yet has NEITHER of those set, and keeps its full slot."""
    content = block.content
    return (
        block.type is BlockType.IMAGE
        and content.get("kind") != "toc"
        and not content.get("path")
        and bool(content.get("error") or content.get("omitted_after_qa_failure"))
    )


def image_box_height(block: Block, *, width_hint: float | None = None) -> float:
    """Height reserved for the picture itself (excluding caption and padding).

    `MAX_IMAGE_HEIGHT` caps a decorative raster picture's box - reasonable
    there, since a photo at a fixed aspect ratio never needs much vertical
    room. A `kind == "diagram"` SVG gets the taller `MAX_DIAGRAM_IMAGE_HEIGHT`
    instead - it's structured content whose real height reflects real node
    count, not a decorative aspect ratio, so the same small cap would just
    force its rendered WIDTH down too (both dimensions shrink together to
    keep the aspect ratio - see MAX_DIAGRAM_IMAGE_HEIGHT's own docstring).
    The kinds in `_UNCAPPED_IMAGE_KINDS` are not pictures at a fixed aspect
    ratio at all; they manage their own one-page ceiling internally, so any
    cap here would only double (and wrongly shrink) what they already do.

    `width_hint`, when given, is used instead of `block.layout.width` - for
    a block `flow_blocks` hasn't placed yet (a lookahead estimate, e.g.
    `_pending_visual_run`/`_is_visual_pair` peeking at an upcoming block),
    `layout.width` is still unset/default and this is the only way to get
    an accurate number. See `estimate_height`'s own IMAGE branch, the one
    caller that needs this - every other caller runs at actual placement
    time, after `layout.width` is already correct, and omits it.
    """
    if image_generation_failed(block):
        return MISSING_IMAGE_BOX_HEIGHT
    pad = _padding(block)
    raw_width = width_hint if width_hint is not None else float(block.layout.width or CONTENT_WIDTH)
    width = raw_width - 2 * pad
    intrinsic_w = block.content.get("width")
    intrinsic_h = block.content.get("height")
    if intrinsic_w and intrinsic_h:
        aspect = float(intrinsic_h) / float(intrinsic_w)
    else:
        aspect = DEFAULT_IMAGE_ASPECT
    height = width * aspect
    kind = block.content.get("kind")
    if kind in _UNCAPPED_IMAGE_KINDS:
        return height
    # A `textbook` illustration carries its own baked-in labels the same
    # way a `kind == "diagram"` SVG does (see MAX_DIAGRAM_IMAGE_HEIGHT's own
    # comment on why that matters) - a real, confirmed case: a dense 3-panel
    # bench-wiring schematic with ~15 labelled parts, generated at a wide
    # 1536x1024 to keep that text legible (see ImageService._generate_
    # illustration's own `raw_prompt_len` comment), still got its DISPLAYED
    # width squeezed back down by the small-photo cap/shrink floor below -
    # defeating the point of the wider canvas. Treated as a diagram here too.
    if kind == "diagram" and block.content.get("diagram_kind") == "decision_tree":
        # Client spec for the indented-tree redesign (see
        # _layout_decision_tree's own docstring): this kind's own node/
        # label font is fixed and never shrinks, which only holds if its
        # displayed WIDTH is never scaled down either - the `<img>` tag's
        # own `max-height:100%; width:auto` means capping HEIGHT here
        # would shrink the DISPLAYED WIDTH too (the same aspect-ratio-
        # preserving browser behaviour `_UNCAPPED_IMAGE_KINDS` above
        # already works around), silently crushing this fixed font below
        # the page's own 11px floor all over again. Never capped, same
        # treatment as `_UNCAPPED_IMAGE_KINDS` - a sufficiently tall tree
        # instead overflows/gets clipped onto later content rather than
        # ever being shrunk (client spec: "a tall diagram must never be
        # scaled down to fit one page").
        auto_capped = height
    elif kind == "diagram" or (block.content.get("illustration_style") or "") == "textbook":
        auto_capped = min(height, MAX_DIAGRAM_IMAGE_HEIGHT)
    else:
        auto_capped = min(height, MAX_IMAGE_HEIGHT)
    # A real, confirmed bug: the editor lets a person drag/type this block
    # taller (PropertiesPanel's Height field, or the canvas resize handle),
    # writing the new number straight to `block.layout.height` - but BOTH
    # the PDF export (html_renderer.py calls this same function) and the
    # editor canvas itself (style.ts's `imageBoxHeight`, deliberately
    # mirroring this formula) threw that choice away by recomputing height
    # from width*aspect fresh every time, re-clamped at the small cap above.
    # A deliberate resize must survive, the same way it already does for
    # every other block type. `layout.height` is the FULL reserved block -
    # picture + caption + padding, built by estimate_height's own IMAGE
    # branch as `image_box_height(...) + caption + 2*pad + 8` - so recover
    # just the picture's share of it the same way that formula built it up,
    # and only let it OVERRIDE the cap, never shrink below it (a document
    # that has never been resized keeps today's exact numbers).
    is_intro = (block.content.get("illustration_style") or "") == "section_intro"
    caption = 0.0 if is_intro else caption_height(block)
    requested = float(block.layout.height or 0.0) - caption - 2 * pad - 8
    return max(auto_capped, requested)


# A page's remaining space below this (px) isn't worth shrinking an image
# into - too little room left for the result to be a useful picture, so the
# normal "doesn't fit, move it whole to a fresh page" handling applies.
_MIN_SHRINK_AVAILABLE = 260.0
# Never shrink an ordinary photo/illustration's rendered WIDTH below this
# fraction of the normal full content width - a measured, deliberate floor
# so a tight page can never squeeze a picture down to an illegible sliver
# just to avoid moving it to a fresh page.
_MIN_SHRINK_WIDTH_FRACTION = 0.55
# A diagram carries its own text (node/axis labels) baked into the raster -
# shrinking its width shrinks that text too, in a way an ordinary photo
# never risks. Its own floor is still gentler than an ordinary photo's (at
# most a ~30% reduction, vs up to 45% for a photo) so a diagram's labels
# stay reasonably sized, while still being enough to close the common
# near-miss case (confirmed via a real generated course: a diagram needing
# only a modest narrowing - e.g. 880x559 needing ~73% of its full width -
# to fit a page that would otherwise strand a block ahead of it with 500-
# 800px wasted). A diagram that would need MORE than this to fit still
# moves whole to a fresh page, same as before - this is a bounded
# trade-off, not an unlimited one.
_MIN_DIAGRAM_SHRINK_WIDTH_FRACTION = 0.70


def shrink_image_width_to_fit(
    block: Block, available: float, *, min_fraction_override: float | None = None
) -> float | None:
    """If `block` (an ordinary photo/illustration image with a known real
    aspect ratio) doesn't fit in `available` px at its normal full width, but
    would fit at some narrower width that's still a legible picture, return
    that narrower width - callers place the image at that width instead of
    bumping it whole to a fresh page. None when shrinking isn't applicable
    (no real aspect ratio yet, a kind that manages its own sizing) or isn't
    worthwhile (too little `available` room, or the fit would need going
    narrower than _MIN_SHRINK_WIDTH_FRACTION allows).

    A real, measured fix: an unsplittable visual that's merely a little too
    tall for what's left on the page used to always forfeit that ENTIRE
    remaining space (sometimes 300-900px) by moving whole to a fresh page -
    confirmed via a real generated course - even though a very slightly
    narrower rendering of the exact same picture would have fit perfectly
    well. Width (not height) is what's solved for, deliberately: every
    caller of this same image's height - image_box_height, caption_height -
    already derives its number from `block.layout.width`, so setting a
    narrower width keeps the image, its aspect ratio and its caption's own
    wrap width all self-consistent through the ordinary, unchanged code path
    instead of this function having to special-case any of them.

    `min_fraction_override`, when given, replaces the normal per-kind floor
    below - app.course.document.diagram_compaction's own last-resort lever
    uses a lower one than this function's ordinary, every-page floor, since
    by the time it calls this the alternative is already a page confirmed
    (by the PDF spacing QA gate) to be wasting up to ~80% of its own space,
    a worse outcome than a narrower-than-usual diagram.
    """
    content = block.content
    kind = content.get("kind")
    if kind in _UNCAPPED_IMAGE_KINDS or (content.get("illustration_style") or "") == "section_intro":
        return None
    # Real, client-reported bug: a structured diagram's node/edge text is
    # drawn at a deliberately chosen, legible size by its own layout
    # function - this is a pure uniform zoom of the WHOLE rendered image,
    # so narrowing it (even within the "gentler" floor below) shrinks that
    # text right along with it, undoing the careful per-kind sizing this
    # file's own renderer does. A client explicitly asked that a diagram's
    # text never shrink to save page space - a box/canvas should grow to
    # fit its own text instead (already true everywhere in diagram_
    # renderer.py), never the other way around. gap_scale (render_diagram_
    # svg_fitting, used by app.course.document.diagram_compaction's own
    # lever 1) is still available to recover page space for the kinds it
    # supports, since it only tightens spacing between nodes and never
    # touches font or box size - only this width-zoom lever is disabled for
    # diagrams; everything else (an ordinary photo/illustration) keeps its
    # own existing floor unchanged.
    if kind == "diagram":
        return None
    intrinsic_w = content.get("width")
    intrinsic_h = content.get("height")
    if not intrinsic_w or not intrinsic_h:
        return None  # no real aspect ratio yet (placeholder) - nothing to measure a shrink against
    if available < _MIN_SHRINK_AVAILABLE:
        return None

    full_width = float(block.layout.width or CONTENT_WIDTH)
    # Same reasoning as image_box_height's own diagram/textbook pairing just
    # above it: a textbook illustration's baked-in labels are just as
    # vulnerable to a width shrink as a diagram's - give it the same gentler
    # floor (so a page that would need to squeeze it past that point instead
    # moves it whole to a fresh page, where it renders at its real full
    # width) rather than the small-decorative-photo floor.
    is_label_dense = kind == "diagram" or (content.get("illustration_style") or "") == "textbook"
    if min_fraction_override is not None:
        min_fraction = min_fraction_override
    else:
        min_fraction = _MIN_DIAGRAM_SHRINK_WIDTH_FRACTION if is_label_dense else _MIN_SHRINK_WIDTH_FRACTION
    min_width = full_width * min_fraction
    pad = _padding(block)
    aspect = float(intrinsic_h) / float(intrinsic_w)
    if aspect <= 0:
        return None
    non_image_reserve = caption_height(block) + 2 * pad + 8
    image_budget = available - non_image_reserve
    if image_budget <= 0:
        return None  # no room left for the picture at all, caption alone exhausts it

    # total(width) = min((width - 2*pad) * aspect, cap) + non_image_reserve is
    # non-decreasing in width, and (by construction - see this function's own
    # docstring, callers only reach here once the FULL width didn't fit) the
    # cap can't be what's blocking the fit here: if it were, the full-width
    # box would already have been exactly `cap + non_image_reserve`, which
    # would mean `available >= image_budget + non_image_reserve >= cap +
    # non_image_reserve` - i.e. it would already have fit. So the uncapped,
    # purely-linear solution for "the width whose aspect-driven height is
    # exactly image_budget" is the one width worth checking.
    candidate = image_budget / aspect + 2 * pad
    if candidate < min_width or candidate >= full_width:
        return None
    return round(candidate, 2)


# A section_intro illustration (see app.schemas.blocks.ImageContent's own
# docstring on illustration_style) is deliberately small and float:left in
# the PDF export, with its section's first paragraph wrapping around its
# right/bottom edge - never the full CONTENT_WIDTH an ordinary image gets.
# 4:3 to match the exact size ImageService generates/crops these to.
SECTION_INTRO_IMAGE_WIDTH = 210.0
SECTION_INTRO_IMAGE_ASPECT = 0.75  # 4:3
SECTION_INTRO_FLOAT_GAP = 16.0  # matches the PDF template's own float margin-right


def _is_section_intro(block: Block) -> bool:
    return block.type is BlockType.IMAGE and (block.content.get("illustration_style") or "") == "section_intro"


def _section_intro_pair_height(image: Block, paragraph: Block, image_h: float) -> float:
    """The ONE combined reserved height for a section_intro image and the
    paragraph it floats beside in the PDF export - an estimate, not real
    two-region text shaping (this module's whole philosophy: estimates err
    high, `min-height` in the CSS tolerates it - see this file's own
    docstring). Assumes as many of the paragraph's lines as fit within the
    image's own height wrap in the narrower space beside it; anything left
    over wraps at the full content width below the image, once its height
    is exhausted - matching how the real float actually behaves in
    Chromium."""
    font_size = _font_size(paragraph)
    lh = _line_height(paragraph)
    pad = _padding(paragraph)
    text = str(paragraph.content.get("text") or "")
    if not text.strip():
        return image_h
    narrow_width = max(CONTENT_WIDTH - SECTION_INTRO_IMAGE_WIDTH - SECTION_INTRO_FLOAT_GAP - 2 * pad, 60.0)
    full_width = max(CONTENT_WIDTH - 2 * pad, 60.0)
    narrow_cpl = max(int(narrow_width / (font_size * _SANS_RATIO)), 8)
    full_cpl = max(int(full_width / (font_size * _SANS_RATIO)), 8)
    max_lines_beside = max(int(image_h / (font_size * lh)), 1)
    lines_if_narrow_only = wrapped_line_count(text, narrow_cpl)
    if lines_if_narrow_only <= max_lines_beside:
        # The whole paragraph fits beside the image at the narrow width.
        text_h = lines_if_narrow_only * font_size * lh * _SAFETY
        return max(image_h, text_h)
    # Overflows past the image's own height - the first max_lines_beside
    # narrow-width lines sit beside it; a rough character budget estimates
    # how much text that covers, and the remainder wraps at the full width
    # below it.
    consumed_chars = max_lines_beside * narrow_cpl
    remainder = text[consumed_chars:]
    remainder_lines = wrapped_line_count(remainder, full_cpl) if remainder.strip() else 0
    text_h = (max_lines_beside + remainder_lines) * font_size * lh * _SAFETY
    return max(image_h, text_h)


def _code_cell_height(block: Block, th: Any) -> float:
    """Height of a code cell: head row + code box + output box (+ caption).

    The geometry comes from code_cell.py, which also owns the CSS numbers the
    PDF and the editor draw with - so what is reserved here is what is
    painted there. The output box is always accounted for in the state it
    will actually be drawn in: real output, or a one-line "not executed" /
    "stale" strip. (Reserving it only when output existed is what let the
    editor's own banners grow past their slot.)
    """
    content = block.content
    height = cell_body_height(content, float(block.layout.width or CONTENT_WIDTH))
    caption = content.get("caption")
    if caption and not content.get("cell_continued"):
        height += th(caption, size=12.5) + CELL_CAPTION_GAP
    return height


def estimate_height(block: Block) -> float:
    """Height in CSS px for one block at the document content width."""
    content = block.content
    font_size = _font_size(block)
    lh = _line_height(block)
    pad = _padding(block)
    width = float(block.layout.width or CONTENT_WIDTH) - 2 * pad
    t = block.type

    is_bold = t is BlockType.HEADING or (block.style.font_weight or 0) >= 600

    def th(
        value: Any, *, size: float | None = None, mono: bool = False, bold: bool | None = None
    ) -> float:
        return text_height(
            str(value or ""),
            font_size=size or font_size,
            width=width,
            line_height=lh,
            mono=mono,
            bold=is_bold if bold is None else bold,
        )

    if t is BlockType.HEADING:
        return th(content.get("text")) + 10

    if t is BlockType.PARAGRAPH:
        return th(content.get("text"))

    if t is BlockType.IMAGE:
        # A section_intro picture is small and drawn without a caption.
        # It's also laid out at SECTION_INTRO_IMAGE_WIDTH, not the full
        # content width this function otherwise assumes - a real, confirmed
        # bug: `_pending_visual_run`/`_is_visual_pair` (flow_blocks) call
        # this on an UPCOMING section_intro block before flow_blocks has
        # set its real `layout.width`, so without this hint the fallback-
        # to-CONTENT_WIDTH here overestimates its height ~3x (full-width
        # aspect-ratio box vs the true narrow one), making the lookahead
        # wrongly conclude a small heading+icon pair "won't fit" the
        # current page and force an early break that strands them alone on
        # a near-empty fresh page - confirmed via a real generated course
        # whose "Common mistakes" heading+icon landed on its own 20%-full
        # page for exactly this reason.
        is_intro = _is_section_intro(block)
        caption = 0.0 if is_intro else caption_height(block)
        width_hint = SECTION_INTRO_IMAGE_WIDTH if is_intro else None
        # Same reasoning as the section_intro case just above - a diagram
        # diagram_compaction.py already narrowed (see its own module
        # docstring, and the matching lookup in flow_blocks's own width-
        # assignment) must be estimated at ITS real, persisted width here
        # too, or this lookahead would overestimate its height and bridge
        # it away again right after compaction narrowed it specifically to
        # avoid that.
        if width_hint is None and content.get("kind") == "diagram":
            compacted_width = content.get("compacted_display_width")
            if compacted_width:
                width_hint = float(compacted_width)
        return image_box_height(block, width_hint=width_hint) + caption + 2 * pad + 8

    if t is BlockType.QUOTE:
        return th(content.get("text")) + (th(content.get("attribution"), size=13) or 0) + 2 * pad

    if t in (BlockType.CALLOUT, BlockType.TIP, BlockType.WARNING):
        title = 22.0 if content.get("title") else 0.0
        return title + th(content.get("text")) + 2 * pad

    if t is BlockType.CODE:
        # Same box as a code cell (head row + numbered rows), so the height is
        # exactly the rendered line count - no fixed size, no padding guesses.
        caption = content.get("caption")
        height = static_code_height(content, float(block.layout.width or CONTENT_WIDTH))
        return height + (th(caption, size=12.5) + CELL_CAPTION_GAP if caption else 0)

    if t is BlockType.CODE_CELL:
        return _code_cell_height(block, th)

    if t is BlockType.TABLE:
        rows = content.get("rows") or []
        columns = content.get("columns") or []
        col_width = max(width / max(len(columns), 1), 60)
        header = 20 + font_size * lh
        body = 0.0
        for row in rows:
            cells = row.get("cells", []) if isinstance(row, dict) else []
            tallest = max(
                [
                    text_height(str(cell), font_size=font_size, width=col_width - 16, line_height=lh)
                    for cell in cells
                ]
                or [font_size * lh]
            )
            body += tallest + 16
        caption = content.get("caption")
        return header + body + (th(caption, size=12.5) + 8 if caption else 0) + 2 * pad + 4

    if t is BlockType.QUIZ:
        total = 26.0 + 2 * pad
        for question in content.get("questions") or []:
            total += th(question.get("question")) + 6
            total += len(question.get("options") or []) * (font_size * lh + 6)
            total += th(f"Answer: {question.get('answer','')}", size=font_size - 1)
            total += th(question.get("explanation"), size=font_size - 1) + 12
        return total

    if t in (BlockType.EXERCISE, BlockType.CHALLENGE):
        total = 26.0 + 2 * pad + th(content.get("instructions"))
        total += _list_height(content.get("steps") or [], font_size=font_size, width=width, lh=lh)
        total += _list_height(content.get("hints") or [], font_size=font_size, width=width, lh=lh)
        if content.get("expected_outcome"):
            total += th(f"Expected outcome: {content['expected_outcome']}") + 8
        return total + 12

    if t is BlockType.CASE_STUDY:
        total = 26.0 + 2 * pad
        for key in ("context", "challenge", "outcome"):
            if content.get(key):
                total += 20 + th(content[key])
        total += _list_height(
            content.get("actions") or [], font_size=font_size, width=width, lh=lh
        )
        total += _list_height(
            content.get("lessons") or [], font_size=font_size, width=width, lh=lh
        )
        return total + 20

    if t is BlockType.STORY:
        total = (22.0 if content.get("title") else 0.0) + th(content.get("text")) + 2 * pad
        if content.get("takeaway"):
            total += th(f"Takeaway: {content['takeaway']}") + 10
        return total

    if t is BlockType.SUMMARY:
        total = 26.0 + 2 * pad
        total += _list_height(
            content.get("key_takeaways") or [], font_size=font_size, width=width, lh=lh
        )
        if content.get("next_steps"):
            total += 22 + _list_height(
                content["next_steps"], font_size=font_size, width=width, lh=lh
            )
        return total + 8

    if t is BlockType.DIVIDER:
        return 24.0

    if t in (BlockType.LEARNING_OBJECTIVES, BlockType.REFLECTION):
        total = 26.0 + 2 * pad
        if content.get("intro"):
            total += th(content["intro"]) + 6
        total += _list_height(
            content.get("items") or [], font_size=font_size, width=width, lh=lh
        )
        return total + 8

    if t is BlockType.LIST:
        # Unlike LEARNING_OBJECTIVES/REFLECTION, a LIST block's optional
        # `title` is plain bolded body text (see course.html.j2), not a
        # fixed-height colour-accent label bar - so it costs `th(title)`
        # like any other line of text, not a flat 26.0.
        total = 2 * pad
        if content.get("title"):
            total += th(content["title"]) + 6
        if content.get("intro"):
            total += th(content["intro"]) + 6
        total += _list_height(
            content.get("items") or [], font_size=font_size, width=width, lh=lh
        )
        return total + 8

    # Unknown type - be generous.
    return th(content.get("text")) + 40


# ---------------------------------------------------------------------------
# splitting
# ---------------------------------------------------------------------------

_SPLITTABLE_LIST_KEYS: dict[BlockType, str] = {
    BlockType.LEARNING_OBJECTIVES: "items",
    BlockType.REFLECTION: "items",
    BlockType.LIST: "items",
    BlockType.SUMMARY: "key_takeaways",
    # Root-cause fix for a real, confirmed bug: a QUIZ block with enough
    # questions to exceed a full page was never splittable at all (missing
    # from this table), so `flow_blocks`'s own "Fresh page, unsplittable
    # and taller than a page" fallback let the PAGE grow past the sheet
    # height instead - which `paginate_for_print` can only repair for a
    # CODE_CELL (`split_code_cell`), never a quiz, so the leftover sliver
    # spilled onto its own near/fully-blank PDF page that the spacing QA
    # gate (checking the pre-print page list, never what print-repagination
    # produces) never saw. `estimate_height`'s own QUIZ branch already
    # sums a fixed `questions` list item-by-item, exactly the shape
    # `_split_list` already splits correctly for every entry above - same
    # mechanism, no new splitting logic needed. `_split_list`'s own
    # `tail_content["title"] = ""` already keeps "Knowledge Check" from
    # repeating on the continuation fragment, the same contract every
    # other entry in this table already gets for its own title/heading.
    BlockType.QUIZ: "questions",
    # Root-cause fix for a real, confirmed bug (reported as "page 2 of the
    # exported PDF is completely blank"): EXERCISE/CHALLENGE/TABLE were
    # never in this table, so a long exercise or a many-row table that
    # alone exceeded a page's height hit `flow_blocks`'s own "Fresh page,
    # unsplittable and taller than a page" fallback - the same mechanism
    # the QUIZ fix above already documents, just never extended to these
    # kinds. `paginate_for_print` can only repair that for a CODE_CELL
    # (`split_code_cell`), so the grown page's own trailing sliver spilled
    # past the next `.page` div's own CSS height, landing on its own
    # near/fully-blank physical PDF sheet while the footer - anchored to
    # the GROWN page's bottom, not the sheet's - rode along onto the
    # fragment after it. EXERCISE/CHALLENGE split on "steps" - their
    # largest, most variable field by far - with `_split_list`'s own
    # special-case below moving `instructions`/`hints`/`expected_outcome`
    # to whichever fragment they logically belong on. TABLE splits on
    # "rows" - the header (`columns`) is untouched content, so it
    # naturally repeats on a continuation fragment, exactly as a reader
    # expects a table's header to carry over a page break.
    BlockType.EXERCISE: "steps",
    BlockType.CHALLENGE: "steps",
    BlockType.TABLE: "rows",
}

MIN_FRAGMENT_HEIGHT = 70.0


def _clone(block: Block, content: dict[str, Any], *, continued: bool) -> Block:
    meta = block.meta.model_copy(update={"continued": continued})
    clone = Block(
        id=block.id if not continued else f"{block.id}_c{int(continued)}",
        type=block.type,
        content=content,
        style=block.style.model_copy(deep=True),
        layout=block.layout.model_copy(deep=True),
        meta=meta,
    )
    return clone


def split_block(block: Block, available: float) -> tuple[Block, Block] | None:
    """Split `block` so the first part fits in `available` px. None if impossible."""
    if available < MIN_FRAGMENT_HEIGHT:
        return None

    content = block.content
    t = block.type

    if t is BlockType.PARAGRAPH:
        return _split_text(block, content.get("text", ""), available, key="text")

    if t is BlockType.CODE:
        return _split_lines(block, content.get("code", ""), available, key="code")

    # Root-cause fix for the same "page 2 of the exported PDF is completely
    # blank" bug the EXERCISE/CHALLENGE/TABLE entries in
    # `_SPLITTABLE_LIST_KEYS` above fix: CALLOUT/TIP/WARNING/STORY/QUOTE's
    # bulk is a single `text` string (see their own `estimate_height`
    # branches), not a list, so they can't go through `_split_list` at all -
    # they were simply never splittable, same unsplittable-and-taller-than-
    # a-page fallback as before.
    if t in (BlockType.CALLOUT, BlockType.TIP, BlockType.WARNING, BlockType.STORY, BlockType.QUOTE):
        return _split_prose_block(block, available)

    list_key = _SPLITTABLE_LIST_KEYS.get(t)
    if list_key:
        return _split_list(block, list_key, available)

    return None


def _split_prose_block(block: Block, available: float) -> tuple[Block, Block] | None:
    """Splits CALLOUT/TIP/WARNING/STORY/QUOTE exactly like a PARAGRAPH - same
    sentence-then-word fallback as `_split_text`, which this reuses as-is.
    `title` (CALLOUT/TIP/WARNING/STORY) is a prefix: shown once, on the first
    fragment only, cleared from the tail - the same "don't repeat a label
    the reader already saw" contract `_split_list` already gives its own
    kinds' `title`/`intro`. A trailing field that logically comes AFTER the
    text (STORY's `takeaway`, QUOTE's `attribution`) is the exact mirror:
    held off the head (which hasn't reached it yet) and kept only on the
    tail, the final fragment."""
    result = _split_text(block, block.content.get("text", ""), available, key="text")
    if result is None:
        return None
    head, tail = result
    if block.type in (BlockType.CALLOUT, BlockType.TIP, BlockType.WARNING, BlockType.STORY):
        tail.content["title"] = ""
    trailing_key = {BlockType.STORY: "takeaway", BlockType.QUOTE: "attribution"}.get(block.type)
    if trailing_key:
        head.content[trailing_key] = ""
    return head, tail


def _fits(block: Block, available: float) -> bool:
    return estimate_height(block) <= available


def _split_text(
    block: Block, text: str, available: float, *, key: str
) -> tuple[Block, Block] | None:
    parts = _SENTENCE_RE.split(text or "")
    if len(parts) < 2:
        # A single very long sentence: fall back to splitting on words.
        parts = (text or "").split()
        if len(parts) < 8:
            return None
    for cut in range(len(parts) - 1, 0, -1):
        head_text = " ".join(parts[:cut]).strip()
        head = _clone(block, {**block.content, key: head_text}, continued=False)
        if _fits(head, available):
            tail_text = " ".join(parts[cut:]).strip()
            if not tail_text:
                return None
            tail = _clone(block, {**block.content, key: tail_text}, continued=True)
            return head, tail
    return None


def _split_lines(
    block: Block, text: str, available: float, *, key: str
) -> tuple[Block, Block] | None:
    lines = (text or "").split("\n")
    if len(lines) < 4:
        return None
    for cut in range(len(lines) - 1, 0, -1):
        head = _clone(block, {**block.content, key: "\n".join(lines[:cut])}, continued=False)
        if _fits(head, available):
            head.meta = head.meta.model_copy(update={"continued": block.meta.continued})
            tail_content = {**block.content, key: "\n".join(lines[cut:]), "caption": ""}
            if block.type is BlockType.CODE:
                # Keep the line numbers continuous across the page break.
                tail_content["code_line_offset"] = int(block.content.get("code_line_offset") or 0) + cut
            return head, _clone(block, tail_content, continued=True)
    return None


def _split_list(block: Block, key: str, available: float) -> tuple[Block, Block] | None:
    items = list(block.content.get(key) or [])
    if len(items) < 2:
        return None
    for cut in range(len(items) - 1, 0, -1):
        head = _clone(block, {**block.content, key: items[:cut]}, continued=False)
        if _fits(head, available):
            # Real, confirmed gap this closes: only "title" was ever cleared
            # here, so a LEARNING_OBJECTIVES/REFLECTION/LIST block with an
            # `intro` sentence repeated that same sentence a second time,
            # right before the continuation fragment's items - the same
            # "a continued block must not re-show what the reader already
            # saw" contract "title" already gets, just missed for `intro`.
            tail_content = {**block.content, key: items[cut:], "title": "", "intro": ""}
            if key == "key_takeaways":
                tail_content["next_steps"] = block.content.get("next_steps") or []
                head.content["next_steps"] = []
            if key == "questions":
                # A quiz's own questions are numbered "1.", "2.", ... purely
                # from their position within THIS block's own list (see
                # course.html.j2's `{{ loop.index }}`) - a continuation
                # fragment's list starts over at index 0, which would
                # silently restart the visible numbering at "1." instead of
                # continuing from where the previous page left off. Same
                # "carry an offset across the split" contract
                # split_code_cell already keeps for a code cell's own line
                # numbers (`cell_line_offset`) - course.html.j2 adds this to
                # `loop.index` when rendering.
                tail_content["question_offset"] = int(block.content.get("question_offset") or 0) + cut
            if key == "steps":
                # `instructions` sets up the exercise before step 1 - shown
                # only on the first fragment, never repeated (same "title"/
                # "intro" contract above). `hints`/`expected_outcome` come
                # AFTER the steps are done - held off the head (which
                # hasn't reached them yet) and kept only on the tail, the
                # exact mirror of `instructions`.
                tail_content["instructions"] = ""
                head.content["hints"] = []
                head.content["expected_outcome"] = ""
            if key == "rows":
                # A table's caption describes the whole table once, not
                # each page fragment of it - same "don't repeat a label
                # the reader already saw" contract as "title" above.
                tail_content["caption"] = ""
            return head, _clone(block, tail_content, continued=True)
    return None


def split_code_cell(
    block: Block, available: float, capacity: float
) -> tuple[Block, Block] | None:
    """Split a code cell that is too tall for ANY page, for printing only.

    A cell is one logical block, so the rule is the opposite of paragraphs and
    plain code: it is never split just because it does not fit the space left
    on this page. Returning None sends the whole cell to the top of a fresh
    page, which is almost always what is wanted. Only a cell taller than a full
    page (`capacity`) - which no amount of moving can fix - is split.

    Two safe cuts, in order of preference:

    * if all the code fits here but the output does not: code on this page,
      output alone on the next. The output is atomic and capped
      (MAX_OUTPUT_LINES), so it always fits a page on its own.
    * otherwise cut the code between two lines. The last fragment carries the
      output, and a fragment never leaves a one- or two-line stub behind.

    Fragments exist only in the copy made for printing (see
    app.course.document.print); a stored document always holds whole cells.
    """
    if estimate_height(block) <= capacity:
        return None

    content = block.content
    width = float(block.layout.width or CONTENT_WIDTH)
    lines = code_lines(str(content.get("code") or ""))
    offset = int(content.get("cell_line_offset") or 0)
    shows_output = not content.get("cell_hide_output")
    # Staleness is judged against the whole cell's code, not a fragment's.
    whole = content.get("cell_code", content.get("code"))
    base = {**content, "cell_code": whole}

    def fragment(start: int, stop: int, *, output: bool, continued: bool) -> Block:
        piece = {
            **base,
            "code": "\n".join(lines[start:stop]),
            "cell_line_offset": offset + start,
            "cell_hide_output": not output,
            "cell_continued": continued or bool(content.get("cell_continued")),
        }
        if continued or content.get("cell_continued"):
            piece["caption"] = ""
        return _clone(block, piece, continued=continued)

    # Cut 1: the whole code fits here, only the output does not.
    if shows_output:
        code_only = fragment(0, len(lines), output=False, continued=False)
        if estimate_height(code_only) <= available:
            tail_content = {
                **base,
                "code": "",
                "cell_hide_code": True,
                "cell_hide_output": False,
                "cell_continued": True,
                "caption": "",
            }
            return code_only, _clone(block, tail_content, continued=True)

    # Cut 2: between two lines of code.
    floor = MIN_CODE_LINES_PER_FRAGMENT
    if len(lines) < 2 * floor:
        return None
    for cut in range(len(lines) - 1, floor - 1, -1):
        if len(lines) - cut < 2 and not shows_output:
            continue  # would strand a single line on its own page
        head = fragment(0, cut, output=False, continued=False)
        if estimate_height(head) <= available:
            return head, fragment(cut, len(lines), output=shows_output, continued=True)
    return None


# ---------------------------------------------------------------------------
# flow
# ---------------------------------------------------------------------------


def _visual_run_height(run: list[Block], queue_after_current: list[Block]) -> float:
    """The height `flow_blocks` should reserve to keep `run` together on one
    page - `sum(estimate_height(b) for b in run) + gaps`, with two real,
    confirmed corrections for what comes right after `run`'s own terminal
    visual - `_pending_visual_run` itself stops AT that visual, so without
    these this function only ever sees the visual's own small standalone
    box, never the block right after it that (in practice) is almost always
    the visual's own caption/explanation/callout:

    1. Section_intro pairing: when the terminal visual is a section_intro
       image about to be floated beside the paragraph immediately following
       it (see flow_blocks' own section_intro-pair special case),
       `estimate_height` alone can only measure the image's small standalone
       box (SECTION_INTRO_IMAGE_WIDTH, no caption) - it has no way to know a
       float-pairing is coming, so it can't account for the paragraph's own
       wrapped text, which usually dominates the pair's REAL combined height
       (see `_section_intro_pair_height`). Confirmed via instrumented runs on
       a real generated course: this under-count let the lookahead conclude
       a heading+pair group "fits" by a comfortable margin (an image-only
       estimate of ~157px against ~299px available), when the pair's TRUE
       height (236px, paragraph-dominated) left only ~220px once the heading
       itself was placed - so the heading placed normally instead of
       bridging early, and the pair, now needing its own separately (and
       correctly) computed full height, missed the page by a narrow margin
       moments later and landed alone with 700+px of the page wasted.

    2. Everything else: a terminal visual that is NOT float-paired (every
       other image kind, including a plain decorative section icon with no
       `illustration_style`, a diagram, a table - or a section_intro image
       whose next block isn't a paragraph, which flow_blocks itself falls
       back to rendering as an ordinary standalone picture) is placed as its
       own separate, stacked block, immediately followed by whatever block
       comes next - a callout, a list, a table - which this function must
       simply ADD, not re-derive a float formula for. Root-cause fix for a
       real, confirmed bug (identical in shape to the one above, just
       un-gated from section_intro+paragraph): a heading plus a small
       decorative icon "fit" the lookahead's old estimate by a wide margin,
       placed normally, and the callout/table that was actually meant to
       read right alongside it then missed the now-smaller remaining space
       and bumped alone to a fresh page - stranding the heading+icon on the
       first page with hundreds of pixels of blank space never reclaimed.

    `queue_after_current` is the block queue as seen immediately after
    `run[0]` (`run`'s own `current_block`) - exactly what
    `_pending_visual_run`/`_is_visual_pair` were already called with."""
    total = sum(estimate_height(b) for b in run) + BLOCK_GAP * (len(run) - 1)
    terminal = run[-1]
    following_index = len(run) - 1  # run = [current_block, *bridged], so this many queue items were consumed
    following = (
        queue_after_current[following_index] if following_index < len(queue_after_current) else None
    )
    if _is_section_intro(terminal) and following is not None and following.type is BlockType.PARAGRAPH:
        image_h = image_box_height(terminal, width_hint=SECTION_INTRO_IMAGE_WIDTH) + 2 * _padding(terminal)
        pair_h = _section_intro_pair_height(terminal, following, image_h)
        total += pair_h - estimate_height(terminal)
    elif (
        following is not None
        and following.type is not BlockType.HEADING
        and following.type not in VISUAL_BLOCK_TYPES
    ):
        # A HEADING starts a new section (nothing to bridge to), and another
        # visual is already its own protected case (_is_visual_pair) - both
        # excluded here so this correction never double-counts either.
        total += estimate_height(following) + BLOCK_GAP
    return total


def _is_visual_pair(current_block: Block, queue: list[Block]) -> list[Block] | None:
    """Two visuals placed directly back-to-back, nothing between them - e.g.
    a diagram-only template slot (technical_v1.json's `visual_explanation`)
    where the writer adds a small section_intro icon immediately followed by
    the section's real diagram image, with no paragraph allowed in between.
    A real, confirmed bug: when the second image didn't fit the remaining
    page space, it alone got bumped to a fresh page (images aren't
    splittable), stranding the first - often just a heading + a small icon -
    alone on an otherwise near-empty page. Returns `[current_block, next]`
    only when both are visuals with nothing between them; None otherwise -
    deliberately narrower than `_pending_visual_run`'s bridging lookahead
    below, which already handles the (more common) text-then-visual case."""
    if current_block.type not in VISUAL_BLOCK_TYPES or not queue:
        return None
    nxt = queue[0]
    return [current_block, nxt] if nxt.type in VISUAL_BLOCK_TYPES else None


def _pending_visual_run(current_block: Block, queue: list[Block]) -> list[Block] | None:
    """If a visual is coming up within a short, bridgeable run of non-visual
    blocks starting right after `current_block`, return
    `[current_block, ...bridged blocks..., visual]` - the whole group that
    needs to land on the same page together. None when `current_block` is
    itself a visual (nothing to "keep it with"), no visual appears within
    `_VISUAL_LOOKAHEAD_LIMIT` blocks, or a HEADING appears first.

    A heading marks a new section starting - the lookahead stops there
    rather than bridging through it. A real, measured bug: without this, a
    block from the PREVIOUS section (e.g. that section's own closing
    learning_objectives) could get bridged across an intervening heading to
    "protect" a visual that actually belongs to, and is already properly
    led into by, the NEW section - confirmed via a real generated course
    where this stranded a lone learning_objectives block alone on a page
    with 80%+ blank space, for a diagram two blocks and one heading later
    that was never what it was "explaining" in the first place. The new
    section's own heading, once IT becomes `current_block` on a later
    iteration, still bridges forward to protect its own diagram - unchanged
    and correct; what's removed is only reaching backward across the
    section boundary to begin with.
    """
    if current_block.type in VISUAL_BLOCK_TYPES:
        return None
    run = [current_block]
    for candidate in queue[:_VISUAL_LOOKAHEAD_LIMIT]:
        if candidate.type is BlockType.HEADING:
            return None
        run.append(candidate)
        if candidate.type in VISUAL_BLOCK_TYPES:
            return run
    return None


def _make_ids_unique(pages: list[list[Block]]) -> None:
    """Give every block on every page its own id.

    Splitting names a tail `{id}_c1`. Re-flowing a document whose blocks were
    already split splits a fragment again and mints an id an existing fragment
    already has, so two blocks shared one id. The editor keys its blocks by id:
    with duplicates React left a ghost copy of a code fragment drawn over the
    following pages. The first holder keeps its id; later ones are chained with
    another `_c1` - the form the layout validator already recognises.
    """
    seen: set[str] = set()
    for page in pages:
        for block in page:
            while block.id in seen:
                block.id = f"{block.id}_c1"
            seen.add(block.id)


def flow_blocks(
    blocks: list[Block],
    *,
    geometry: PageGeometry | None = None,
    split_oversized_cells: bool = False,
) -> list[list[Block]]:
    """Position blocks and group them into pages. Mutates layout coordinates.

    `geometry` is the page box to flow into - an uploaded template can carry
    its own (see app.course.templates.docx_parser.style). Omitting it uses the
    built-in box, so every existing caller and both built-in templates
    paginate exactly as they always have.

    `split_oversized_cells` is for printing only. A stored document keeps every
    code cell whole (an editor edits one cell, not fragments of it); when the
    PDF is made, a cell taller than a page is split so nothing is drawn past
    the sheet - see split_code_cell and app.course.document.print.
    """
    box = geometry or PageGeometry()
    margin_top = box.margin_top
    margin_x = box.margin_x
    content_width = box.content_width
    pages: list[list[Block]] = []
    current: list[Block] = []
    y = margin_top
    bottom = margin_top + box.content_height
    # A width _pending_visual_run decided on for a not-yet-placed trailing
    # image, ahead of that image reaching the front of the queue - see its
    # own call site below for why.
    preset_widths: dict[str, float] = {}

    def start_new_page() -> None:
        nonlocal current, y
        if current:
            pages.append(current)
        current = []
        y = margin_top

    def try_shrink_trailing_visual(run: list[Block], run_height: float, space_here: float) -> bool:
        """`run` doesn't fit in `space_here` at normal size. If `run` ends in
        an eligible image (not yet placed - its layout isn't set), see
        whether narrowing just that image (see shrink_image_width_to_fit)
        would make the WHOLE run fit after all, and if so record that width
        in `preset_widths` for when the image itself reaches the front of
        the queue. True on success - the caller should skip its own
        start_new_page() and let the run place normally.

        `run_height` is the caller's own (possibly corrected) reserved
        height for `run` - see `_visual_run_height` - not re-derived from
        `run`'s own blocks here. Root-cause fix for a real, confirmed bug:
        the old `image_budget = space_here - non_trailing_total` ignored
        any correction `_visual_run_height` added for a block that follows
        the run's own terminal visual (a section_intro pairing, or the
        trailing-block correction right below it) - so whenever the image
        ALONE already fit comfortably, this reported "shrinking succeeded"
        (trivially, no shrink even needed) and told the caller to skip its
        own early page break, even though the REAL reason for that break -
        the follow-up block - was never actually addressed. `deficit` is
        "how far over the available space the corrected run really is";
        only shrinking the image by at least that much can close it, since
        nothing else in `run` (or whatever follows it) is shrinkable here.
        `image_budget - deficit` reduces to the exact old formula whenever
        `run_height` carries no such correction (run_height ==
        non_trailing_total + estimate_height(trailing)), so this is a
        strict generalisation, not a behaviour change for that case."""
        trailing = run[-1]
        if trailing.type is not BlockType.IMAGE:
            return False
        deficit = run_height - space_here
        image_budget = estimate_height(trailing) - deficit
        if image_budget <= 0:
            return False
        trailing.layout.width = content_width  # the geometry-correct baseline shrink_image_width_to_fit measures from
        shrunk_width = shrink_image_width_to_fit(trailing, image_budget)
        if shrunk_width is None:
            return False
        preset_widths[trailing.id] = shrunk_width
        return True

    queue = list(blocks)
    while queue:
        block = queue.pop(0)

        # A section_intro image and the paragraph it floats beside (see
        # SECTION_INTRO_IMAGE_WIDTH's own docstring) get ONE combined
        # reserved box instead of two separate ones - the image sits INSIDE
        # the paragraph's own vertical span via CSS float in the PDF export,
        # so it must never also add its own separate slot above/below it.
        # Scoped deliberately narrow (retry on a fresh page, or give up and
        # fall back to an ordinary standalone image; never attempt to split
        # the paragraph across a page boundary) - see this module's own
        # "estimates err high, min-height tolerates it" philosophy; a rare
        # edge case landing a line or two off is harmless, a broken pair
        # isn't.
        if (
            block.type is BlockType.IMAGE
            and (block.content.get("illustration_style") or "") == "section_intro"
            and queue
            and queue[0].type is BlockType.PARAGRAPH
        ):
            paragraph = queue[0]
            block.layout.x = margin_x
            block.layout.width = SECTION_INTRO_IMAGE_WIDTH
            image_h = image_box_height(block) + 2 * _padding(block)
            paragraph.layout.x = margin_x
            paragraph.layout.width = content_width
            combined_h = _section_intro_pair_height(block, paragraph, image_h)
            gap = (BLOCK_GAP if current else 0.0)

            if y + gap + combined_h <= bottom + NEAR_FIT_TOLERANCE:
                block.layout.y = y + gap
                block.layout.height = round(image_h, 2)
                block.layout.z_index = 1  # paints over the paragraph in the (non-floating) editor canvas
                paragraph.layout.y = y + gap
                paragraph.layout.height = round(combined_h, 2)
                current.append(block)
                current.append(paragraph)
                y = paragraph.layout.y + combined_h
                queue.pop(0)  # consume the paragraph - it's part of this pair
                continue
            # Real, confirmed bug (same class as the generic "doesn't fit"
            # retry further below - see its own comment): bouncing this pair
            # to yet another fresh page unconditionally leaves a `current`
            # that is ONLY the heading(s) this section just started on this
            # page stranded there, blank but for that heading. Falling
            # through to the "give up on pairing" default handling just
            # below instead (exactly as already happens when `current` is
            # empty) keeps the heading paired with real content.
            if current and not all(b.type is BlockType.HEADING for b in current):
                start_new_page()
                queue.insert(0, block)  # retry the whole pair together, at the top of a fresh page
                continue
            # Doesn't fit even alone on a fresh page - give up on pairing and
            # fall through to the default handling below, which will lay
            # this image out as an ordinary full-width standalone picture
            # (block.layout.width gets overwritten to content_width just
            # below); the paragraph stays queued and is processed normally
            # on the next iteration.

        # A section_intro picture with no paragraph to sit beside (its section
        # opens with a list, a callout, a quiz...) keeps its small size. It
        # used to fall through to full width, which blew a 4:3 thumbnail up to
        # a page-wide 665x465 picture. A width _pending_visual_run already
        # pre-decided for this exact block (see its own call site) wins over
        # both - it already accounted for what's left on the page.
        # A width diagram_compaction.py already decided on for THIS diagram
        # (see its own module docstring) - persisted on the block itself
        # (unlike `preset_widths`, which only survives one flow_blocks call)
        # so it keeps applying across every future reflow, exactly like
        # SECTION_INTRO_IMAGE_WIDTH's own unconditional-by-kind override
        # just below. Real, confirmed gap this closes: compaction's own
        # gap_scale lever (render_diagram_svg_fitting) is a no-op for any
        # diagram kind outside the ring-process family (concept_map,
        # circuit_schematic, periodic_table...), so those kinds never got a
        # second chance to avoid stranding a page's remainder.
        compacted_width = (
            block.content.get("compacted_display_width")
            if block.type is BlockType.IMAGE and block.content.get("kind") == "diagram"
            else None
        )
        if compacted_width:
            block.layout.x = margin_x + (content_width - float(compacted_width)) / 2
            block.layout.width = float(compacted_width)
            height = estimate_height(block)
            gap = 0.0
            if current:
                gap = SECTION_GAP if block.type is BlockType.HEADING else BLOCK_GAP
            if y + gap + height <= bottom + NEAR_FIT_TOLERANCE:
                block.layout.y = y + gap
                block.layout.height = round(height, 2)
                current.append(block)
                y = block.layout.y + height
                continue
            # Didn't actually fit (budget stale/wrong) - fall through to the
            # ordinary full-width handling below rather than trust a number
            # that's no longer accurate.
            block.content.pop("compacted_display_width", None)

        preset_width = preset_widths.pop(block.id, None)
        if preset_width is not None:
            # A real, confirmed bug: left at margin_x (the line just below,
            # unconditionally, before this branch existed) with a width
            # narrower than content_width, the block - and everything
            # inside its own .figure-box, which only centers WITHIN its own
            # parent box (course.html.j2) - renders pinned to the page's
            # left edge instead of centered, exactly like an unshrunk image
            # would be. Centering x here is what shrink_image_width_to_fit's
            # OTHER call site (the direct "doesn't fit, try shrink" fallback
            # below) already does for the same reason - this path was
            # simply missing it.
            block.layout.width = preset_width
            block.layout.x = margin_x + (content_width - preset_width) / 2
        else:
            block.layout.x = margin_x
            block.layout.width = SECTION_INTRO_IMAGE_WIDTH if _is_section_intro(block) else content_width
        height = estimate_height(block)

        gap = 0.0
        if current:
            gap = SECTION_GAP if block.type is BlockType.HEADING else BLOCK_GAP

        # Never leave a heading stranded at the bottom of a page.
        if (
            block.type is BlockType.HEADING
            and current
            and y + gap + height + MIN_ORPHAN_SPACE > bottom
        ):
            start_new_page()
            gap = 0.0

        # Never let two visuals placed directly back-to-back get split
        # across a page boundary (see _is_visual_pair) - deliberately NOT
        # gated behind _MIN_CONTENT_BEFORE_EARLY_BREAK like the lookahead
        # below: the bug this fixes is exactly a SMALL amount of preceding
        # content (a bare heading + a small icon) getting stranded alone,
        # so requiring "enough content already" first would silence the
        # protection in precisely the case that needs it.
        if current:
            visual_pair = _is_visual_pair(block, queue)
            if visual_pair is not None:
                pair_height = _visual_run_height(visual_pair, queue)
                space_here = bottom - (y + gap)
                would_strand_pair = pair_height > space_here + NEAR_FIT_TOLERANCE
                pair_fits_a_fresh_page = pair_height <= box.content_height
                if would_strand_pair:
                    # Always attempted (has a real side effect - narrows
                    # block.layout.width in place on success - so it must
                    # run here regardless of the waste budget below, not
                    # get short-circuited out of running by `and`).
                    shrunk = try_shrink_trailing_visual(visual_pair, pair_height, space_here)
                    # Real, confirmed bug: shrink_image_width_to_fit now
                    # refuses any `kind == "diagram"` trailing visual
                    # outright (see its own docstring - a client explicitly
                    # asked that a diagram's text never shrink to save page
                    # space), so `shrunk` is unconditionally False for one -
                    # `worth_abandoning`'s own waste budget below exists to
                    # avoid moving to a fresh page when shrinking was a
                    # genuinely viable alternative that just wasn't tried
                    # yet; for a diagram, shrinking was NEVER a real
                    # alternative at all, so gating the move behind that
                    # same budget would (and, before this fix, genuinely
                    # did - a real generated course's heading+icon+diagram
                    # slot) let the two visuals split across pages anyway
                    # whenever the wasted space happened to exceed the
                    # budget, silently breaking this function's own "never
                    # split a back-to-back visual pair" guarantee for the
                    # one visual kind now most likely to need it.
                    trailing_kind = visual_pair[-1].content.get("kind")
                    worth_abandoning = trailing_kind == "diagram" or space_here <= _MAX_EARLY_BREAK_WASTE
                    if not shrunk and pair_fits_a_fresh_page and worth_abandoning:
                        start_new_page()
                        gap = 0.0

        # Never let a visual (image/table/code) get separated from the text
        # immediately before it - the writer places that text right next to
        # the visual specifically because it explains it (see WRITER_SYSTEM's
        # pacing rule), but plain sequential packing has no notion of that
        # relationship: it only checks whether *this* block fits, so a
        # paragraph (or two) can fill a page right up to the edge and leave
        # the very visual it was building up to stranded alone at the top of
        # the next page - a genuinely text-only page followed by a visual
        # with no lead-in, not the 60/40 mix the writer intended. Looking
        # ahead to find that pending visual (bridging over a short run of
        # non-visual blocks, not just a single one - see
        # _pending_visual_run) and breaking early keeps the whole group
        # together on the same page instead. Bounded so it can't cascade:
        # the lookahead only bridges a few blocks, and only fires once this
        # page already holds a reasonable amount of content
        # (_MIN_CONTENT_BEFORE_EARLY_BREAK) so it can't produce a string of
        # near-empty pages.
        if current and (y - margin_top) >= _MIN_CONTENT_BEFORE_EARLY_BREAK:
            run = _pending_visual_run(block, queue)
            if run is not None:
                run_height = _visual_run_height(run, queue)
                space_here = bottom - (y + gap)
                would_strand_visual = run_height > space_here + NEAR_FIT_TOLERANCE
                fits_a_fresh_page = run_height <= box.content_height
                if would_strand_visual and not try_shrink_trailing_visual(run, run_height, space_here) and fits_a_fresh_page:
                    start_new_page()
                    gap = 0.0

        if y + gap + height <= bottom + NEAR_FIT_TOLERANCE:
            block.layout.y = y + gap
            block.layout.height = round(height, 2)
            current.append(block)
            y = block.layout.y + height
            continue

        # Doesn't fit: try to split it across the page boundary.
        available = bottom - (y + gap)

        # An ordinary photo/illustration doesn't split like text - but it
        # doesn't have to move whole to a fresh page either. If a slightly
        # narrower rendering of the SAME picture (never below
        # _MIN_SHRINK_WIDTH_FRACTION of its normal width) fits what's left
        # here, use that instead of forfeiting the whole remaining space -
        # see shrink_image_width_to_fit's own docstring for the measured bug
        # this closes.
        if block.type is BlockType.IMAGE and current:
            shrunk_width = shrink_image_width_to_fit(block, available)
            if shrunk_width is not None:
                original_width = block.layout.width
                block.layout.width = shrunk_width
                shrunk_height = estimate_height(block)
                # shrink_image_width_to_fit solves a closed-form approximation
                # that assumes the caption's own height doesn't change at the
                # narrower width - usually true, but a caption that wraps to
                # an extra line at the narrower width can make the real
                # estimate taller than planned. Verify against the real
                # estimator and roll back rather than risk the block
                # overflowing its own page (see this file's own "estimates
                # err high, min-height tolerates it" rule - tolerated only
                # when the OVER-estimate is on the safe side, never here).
                if shrunk_height <= available:
                    block.layout.x = margin_x + (content_width - shrunk_width) / 2  # stay centered, not left-pinned
                    block.layout.y = y + gap
                    block.layout.height = round(shrunk_height, 2)
                    current.append(block)
                    y = block.layout.y + block.layout.height
                    continue
                block.layout.width = original_width

        if block.type is BlockType.CODE_CELL:
            pieces = (
                split_code_cell(block, available, box.content_height)
                if split_oversized_cells
                else None
            )
        else:
            pieces = split_block(block, available)
        if pieces is not None:
            head, tail = pieces
            head.layout.x = margin_x
            head.layout.width = content_width
            head.layout.y = y + gap
            head.layout.height = round(estimate_height(head), 2)
            current.append(head)
            start_new_page()
            queue.insert(0, tail)
            continue

        # Real, confirmed bug (production course audit): bouncing this
        # still-oversized/unsplittable block to yet another fresh page
        # unconditionally, with no regard for what `current` already holds,
        # leaves `current` behind exactly as it was - and when `current` is
        # ONLY the heading(s) this chapter/section just started on this very
        # page (the orphan-heading guard above moved them here precisely so
        # real content would follow), that page gets committed holding
        # nothing but a bare heading: a genuinely blank-looking page to a
        # reader, the exact defect a real generated course's review flagged.
        # Moving the block on anyway, growing THIS page instead (the same
        # "place it and let the page grow, never clip" fallback just below
        # already uses for the single-block, still-too-tall case - see
        # `_page_size_for`, which sizes each page from its own blocks) keeps
        # the heading paired with its own content rather than stranding it.
        if current and not all(b.type is BlockType.HEADING for b in current):
            # Retry the whole block at the top of a fresh page.
            start_new_page()
            queue.insert(0, block)
            continue

        # Fresh page, unsplittable and taller than a page: place it and let the
        # CSS grow the box rather than clipping the content.
        block.layout.y = y + gap
        block.layout.height = round(height, 2)
        current.append(block)
        y = block.layout.y + height

    if current:
        pages.append(current)
    _make_ids_unique(pages)
    return pages


def page_visual_fraction(page: list[Block]) -> float:
    """The fraction of `page`'s own rendered height (each block's already-
    computed `layout.height`, plus the gaps between them) taken up by
    VISUAL_BLOCK_TYPES blocks - a real, measured 60/40 number computed from
    the exact same heights the layout engine itself placed, not a proxy like
    word count. Call only on a page `flow_blocks` has already laid out (every
    block needs `layout.height` set). Returns 0.0 for an empty page."""
    if not page:
        return 0.0
    visual_height = sum(b.layout.height for b in page if b.type in VISUAL_BLOCK_TYPES)
    total_height = sum(b.layout.height for b in page) + BLOCK_GAP * (len(page) - 1)
    return visual_height / total_height if total_height else 0.0
