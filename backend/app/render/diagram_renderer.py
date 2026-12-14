"""DiagramSpec -> SVG.

Pure and AI-free, the same philosophy as `app.render.html_renderer`: the model
only supplies structured content (nodes/edges/kind); every pixel here is
produced by deterministic code, on the course's own theme colours, so a
diagram always renders crisp labels and never drifts from the brand.
"""

from __future__ import annotations

import contextvars
import hashlib
import math
import re
import uuid
from collections import deque
from typing import Callable
from xml.sax.saxutils import escape

from app.render.graph_math import nice_ticks, sample_function
from app.render.textbook_palette import resolve_color_role, stroke_width_for
from app.schemas.diagram import (
    SHAPE_TYPES,
    DiagramEdge,
    DiagramNode,
    DiagramSpec,
    SchematicShape,
    SchematicState,
)
from app.schemas.document import CONTENT_WIDTH
from app.schemas.template import TemplateTheme

# The current render's "increase text size" multiplier (DiagramSpec.
# label_scale, clamped to [1.0, 1.5] - see that field's own docstring) -
# set once, at the top of `render_diagram_svg`, and read by every "owns its
# own box/circle sizing math" primitive below (`_node_block`, `_circle_
# node_size`, `_draw_diamond`, `_draw_process_box`, `_fit_boxed_text`,
# `_anchored_label`, `_edge_label`, `_key_table_rows`, `_ideal_process_
# box_size`, `_ideal_decision_box_size`, `_ideal_fishbone_cause_size`,
# `_draw_attribute_oval`) via `_scaled_font_size()`. A contextvar (not a
# plain module global) specifically so this never leaks across concurrent
# renders - `render_diagram_svg` can be called from several requests at
# once (a course generating many diagrams in parallel), and a plain global
# would let one render's scale silently bleed into another's. Each of
# those primitives applies it EXACTLY ONCE, at its own entry point, to
# whatever nominal font_size it was called with - `_wrap`/`_text`
# themselves stay unscaled (they draw/measure at whatever font_size they
# are handed), so nothing downstream of one of these entry points ever
# double-scales.
_label_scale_ctx: contextvars.ContextVar[float] = contextvars.ContextVar("_diagram_label_scale", default=1.0)


def _scaled_font_size(font_size: float) -> float:
    return font_size * _label_scale_ctx.get()


CANVAS_WIDTH = 880.0
MARGIN = 40.0
# A course document renders this SVG scaled down to fit its block width -
# CONTENT_WIDTH (666px) at this canvas's own 880px, a ~0.757x scale even
# for a perfectly ordinary, non-oversized diagram (see
# app.services.diagram_render_qa.readability_issues, which computes this
# exact ratio). Sized so the ON-PAGE, POST-SCALE result meets a firm
# minimum: >= 14px for a node title, >= 12px for a subtitle/detail line,
# working backward from that scale factor (14 / 0.757 = 18.5, 12 / 0.757 =
# 15.9) - not just "looks reasonable in isolation" the way the previous
# 17.5/14.0 values were picked, which left the DETAIL line at an
# effective ~10.6px post-scale, under even a lenient reading-size floor.
LABEL_SIZE = 19.0
DETAIL_SIZE = 16.0
LINE_HEIGHT = 1.35
BOX_PADDING = 16.0
# A ring/wheel node's own label font size (_circle_node's default) -
# smaller than LABEL_SIZE (a per-node circle has less real estate than a
# box), but NOT arbitrarily so: even the smallest possible diagram canvas
# (CANVAS_WIDTH, 880px) scales down to ~0.757x at the page's real
# CONTENT_WIDTH (666px). The old 15.0 only cleared MIN_READABLE_PX
# (app.services.diagram_render_qa) - a hard "not illegible" gate, not the
# comfortable-reading target this module's own docstring sets (line ~62-67:
# >=14px post-scale, i.e. raw >=18.5) - diagram-correctness audit found this
# ring text effectively ~11.35px post-scale, the same category of complaint
# that drove LABEL_SIZE's own 17.5->19.0 fix above. Matches LABEL_SIZE now.
# app.services.diagram_render_qa.readability_issues needs this exact value
# too (not LABEL_SIZE) to correctly judge whether a wide multi-node ring's
# text is still legible once scaled to page width.
RING_LABEL_SIZE = 19.0
KEY_TABLE_LABEL_SIZE = 16.0  # diagram-correctness audit: raised to clear this module's own >=12px post-scale detail-line target (raw >=15.9)
BADGE_RADIUS = 15.0
_SANS_RATIO = 0.56
# Bold glyphs are noticeably wider than the plain-weight ratio above
# accounts for - `course.document.layout` already applies an equivalent
# factor (`_BOLD_FACTOR`) to its own text estimator for exactly this
# reason. Every node's `label` renders at font-weight 600 (see
# `_node_block`), so wrapping it with the plain ratio underestimates its
# real width - confirmed real: a 76-character bold label passed the
# plain-ratio character budget (78 chars) yet still visually overflowed
# its box in a real browser render.
_BOLD_RATIO = _SANS_RATIO * 1.12

# --- schematic panel geometry -------------------------------------------
PANEL_HEIGHT = 300.0
PANEL_GAP = 30.0
PANEL_CAPTION_SIZE = 14.5

# --- flow_chart/process semantic colouring ------------------------------
# Fixed, not theme-derived - a flowchart's start/end/decision colouring is a
# universal convention (green = start, red = end, purple = decision), the
# same reason app.render.concept_experience_renderer's palette is also fixed
# rather than following the course's brand theme. Role is auto-detected from
# the node's own in/out-degree (see _flow_role), never a field the model has
# to set - a linear chain's first node has no incoming edge (start), its
# last has no outgoing edge (end), and any node with 2+ outgoing edges is
# inherently a decision, by construction.
#
# Each entry is the role's own HUE only (not yet a (fill, stroke) pair) -
# _node_colors below derives the actual rich/dark "badge" fill the same way
# _cycling_color_bold already does for every other kind (hue itself as the
# fill, a further-darkened shade of that same hue as the border): a real,
# confirmed client complaint ("dark colours implement karo" - repeated more
# than once) was that this one colour table was the single place in the
# whole renderer still left on the old pale-fill/saturated-stroke
# convention, since it predates _cycling_color_bold and was never migrated
# alongside it.
_FLOW_ROLE_HUES = {
    "start": "#16a34a",  # green
    "end": "#dc2626",  # red
    "decision": "#7e22ce",  # purple
    "process": "#1d4ed8",  # blue
}

_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _tint(hex_color: str, *, toward_white: float = 0.82) -> str:
    """A light fill tone for a bold `hex_color` stroke - blends toward white
    by `toward_white` (0..1), matching the existing palette's own light-fill/
    dark-stroke convention (e.g. "#bbf7d0" is roughly "#16a34a" blended 85%
    toward white)."""
    text = hex_color.lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    r, g, b = (int(text[i : i + 2], 16) for i in (0, 2, 4))
    blend = lambda c: round(c + (255 - c) * toward_white)  # noqa: E731
    return f"#{blend(r):02x}{blend(g):02x}{blend(b):02x}"


def _shade(hex_color: str, *, toward_black: float = 0.25) -> str:
    """A darker fill tone for a bold `hex_color` - blends toward black by
    `toward_black` (0..1), the mirror of `_tint`'s blend-toward-white. Used
    for a pseudo-3D shape's own shadowed face (e.g. an isometric cube's
    top/side faces, always drawn darker than its front face to read as
    receiving less direct light)."""
    text = hex_color.lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    r, g, b = (int(text[i : i + 2], 16) for i in (0, 2, 4))
    blend = lambda c: round(c * (1 - toward_black))  # noqa: E731
    return f"#{blend(r):02x}{blend(g):02x}{blend(b):02x}"


def _relative_luminance(hex_color: str) -> float:
    """WCAG relative luminance (0 black .. 1 white) of a hex colour - the
    standard sRGB-gamma-corrected formula. See _readable_text_colors, the
    only caller: deciding whether a node's own fill needs white or dark
    text on top of it, rather than every layout function guessing."""
    text = hex_color.lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    r, g, b = (int(text[i : i + 2], 16) for i in (0, 2, 4))

    def channel(value: int) -> float:
        c = value / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def _readable_text_colors(fill: str, theme: TemplateTheme) -> tuple[str, str]:
    """(label_color, detail_color) that stay legible on top of `fill` -
    white + a soft light-grey secondary once a fill is dark/saturated
    enough to need it (the real WCAG luminance threshold, not a guess),
    else the theme's own ordinary text/muted colours exactly as before.
    This is what lets every generically-coloured node (see _CYCLING_
    PALETTES' own richer, more saturated fills) stay readable without each
    of this module's ~30 layout functions having to work out its own
    light/dark text choice."""
    if _relative_luminance(fill) < 0.45:
        return "#ffffff", "#e4e9f2"
    return theme.text_color, theme.muted_color


def _flow_role_colors(role: str) -> tuple[str, str]:
    """(fill, border) for one of _FLOW_ROLE_HUES' fixed roles - the same
    rich/dark "badge" derivation _cycling_color_bold already applies for
    every other kind (the hue itself as the fill, a further-darkened shade
    of that same hue as the border), applied here too so flow_chart's own
    fixed start/end/decision/process colouring isn't the one place in this
    module still stuck on the old pale-fill convention."""
    hue = _FLOW_ROLE_HUES.get(role, _FLOW_ROLE_HUES["process"])
    return hue, _shade(hue, toward_black=0.3)


def _node_colors(node: DiagramNode, role: str) -> tuple[str, str]:
    """(fill, stroke) for drawing `node` - Edit Visuals (flowchart editor):
    the node's own `color` override when it's a valid hex, else the role's
    existing fixed _FLOW_ROLE_COLORS pair, byte-identical to before this
    override existed."""
    if _HEX_RE.match(node.color.strip()):
        stroke = node.color.strip()
        return (_tint(stroke), stroke)
    return _flow_role_colors(role)

# hierarchy: root = purple, its direct children = teal, everything deeper =
# a plain neutral fill - same fixed, universal-convention colouring as
# _FLOW_ROLE_COLORS above, indexed by level (clamped to the last entry for
# any level deeper than this list covers).
_HIERARCHY_LEVEL_COLORS = [
    ("#ddd6fe", "#6d28d9"),  # purple - root
    ("#99f6e4", "#0f766e"),  # teal - direct children
    ("#f1f5f9", "#64748b"),  # neutral - everything deeper
]


def _break_long_word(word: str, chars_per_line: int) -> list[str]:
    """Break one whitespace-delimited token too long for a single line into
    pieces, preferring the rightmost HYPHEN within budget (so "sign-off"
    breaks as "sign-" / "off", the normal typographic convention) over an
    arbitrary character cut - which only kicks in when the token has no
    hyphen within budget at all (a long identifier/URL). Every piece but
    the last is guaranteed <= chars_per_line; the last may be shorter and is
    meant to keep flowing into the caller's own line-accumulation logic."""
    pieces: list[str] = []
    remainder = word
    while len(remainder) > chars_per_line:
        budget = remainder[:chars_per_line]
        hyphen_at = budget.rfind("-")
        if hyphen_at > 0:
            pieces.append(remainder[: hyphen_at + 1])
            remainder = remainder[hyphen_at + 1 :]
        else:
            pieces.append(remainder[:chars_per_line])
            remainder = remainder[chars_per_line:]
    pieces.append(remainder)
    return pieces


def _wrap(text: str, *, font_size: float, width: float, max_lines: int = 3, bold: bool = False) -> list[str]:
    """Greedy word wrap; mirrors the ratio `course.document.layout` uses so
    diagram text density looks consistent with the rest of the page. Pass
    `bold=True` for any text that renders at font-weight >= 600 (every
    node's `label` does) - see `_BOLD_RATIO`'s own docstring for why this
    matters; wrapping bold text with the plain-weight ratio underestimates
    its real width and lets it overflow its box even though it "fit" the
    (wrong) character budget.

    A single "word" longer than one whole line on its own (a long
    identifier, URL, or hyphen-free compound term with no spaces to break
    on) is broken across as many lines as it needs, the same safeguard
    `course.document.layout.wrapped_line_count` already has for ordinary
    page text - this module's own wrap never had it, and a real
    76-character unbroken bold label confirmed the gap: it rendered as one
    line that overflowed straight past its node's right edge instead of
    wrapping (caught by `app.services.diagram_render_qa`'s text-overflow
    check). A real HYPHENATED word (e.g. "sign-off", "follow-up") breaks at
    its own hyphen whenever that leaves a short-enough piece - a confirmed,
    reported case ("text broke na ho jaise kahin ek jagah likha ho" - text
    shouldn't break awkwardly in one place) found "Legal/sign-o/ff?"-style
    fragments from a raw character cut landing mid-syllable; only a word
    with no usable hyphen (or one whose hyphen-bounded piece is STILL too
    long) falls back to the plain character cut."""
    text = " ".join((text or "").split())
    if not text:
        return []
    ratio = _BOLD_RATIO if bold else _SANS_RATIO
    chars_per_line = max(int(width / (font_size * ratio)), 6)
    words = text.split(" ")
    lines: list[str] = []
    current: list[str] = []
    length = 0

    def flush() -> None:
        nonlocal current, length
        if current:
            lines.append(" ".join(current))
            current, length = [], 0

    for word in words:
        if len(word) > chars_per_line:
            *forced_lines, word = _break_long_word(word, chars_per_line)
            for piece in forced_lines:
                flush()
                lines.append(piece)
        add = len(word) + (1 if current else 0)
        if current and length + add > chars_per_line:
            flush()
            current, length = [word], len(word)
        else:
            current.append(word)
            length += add
    flush()
    if len(lines) > max_lines:
        lines = lines[: max_lines - 1] + [lines[max_lines - 1].rstrip() + "…"]
    return lines


def _text(
    x: float,
    y: float,
    lines: list[str],
    *,
    font_size: float,
    weight: int,
    color: str,
    font_family: str,
    anchor: str = "middle",
) -> tuple[str, float]:
    if not lines:
        return "", 0.0
    spans = []
    for i, line in enumerate(lines):
        dy = 0 if i == 0 else font_size * LINE_HEIGHT
        spans.append(f'<tspan x="{x:.1f}" dy="{dy:.1f}">{escape(line)}</tspan>')
    svg = (
        f'<text x="{x:.1f}" y="{y:.1f}" font-size="{font_size:.1f}" '
        f'font-weight="{weight}" fill="{color}" text-anchor="{anchor}" '
        f'font-family="{escape(font_family)}">{"".join(spans)}</text>'
    )
    return svg, font_size * LINE_HEIGHT * len(lines)


def _arrow_marker(id_: str, color: str) -> str:
    return (
        f'<marker id="{id_}" viewBox="0 0 10 10" refX="8" refY="5" '
        f'markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
        f'<path d="M0,0 L10,5 L0,10 z" fill="{color}"/></marker>'
    )


# Shared, global soft-shadow filter id - unlike _arrow_marker (whose colour
# varies per diagram/per accent theme, which is why render_diagram_svg's own
# final assembly suffixes IT with a per-render-unique tag to stop one
# diagram's accent colour leaking into a sibling diagram's arrows on the
# same printed page), this filter's definition never varies: it's always
# the exact same subtle drop-shadow regardless of theme or kind, so two
# sibling diagrams on one page defining the identical id with the identical
# content is harmless (the DOM just uses whichever matches - there is no
# "wrong colour" failure mode here the way there was for markers), and it
# is emitted unconditionally by render_diagram_svg's own final assembly
# (once per render) rather than threaded through every one of the ~20
# layout functions the way a per-diagram marker has to be.
_SHADOW_FILTER_ID = "diagram-soft-shadow"


def _soft_shadow_filter(id_: str = _SHADOW_FILTER_ID) -> str:
    """A subtle, theme-independent drop shadow (small offset, soft blur, low
    opacity) - the "lifted off the page" look real presentation-software
    SmartArt cards/badges use, without needing a per-node/per-colour
    variant (see this function's own id comment above)."""
    return (
        f'<filter id="{id_}" x="-40%" y="-40%" width="180%" height="180%">'
        f'<feDropShadow dx="0" dy="2" stdDeviation="2.2" flood-color="#0f172a" flood-opacity="0.16"/>'
        f"</filter>"
    )


def _sheen_overlay_rect(x: float, y: float, width: float, height: float, rx: float) -> str:
    """A soft top-half highlight over a filled box - simulates a gentle
    gradient/glossy sheen using only a second solid, semi-transparent white
    shape (never an SVG <linearGradient>, which WOULD need a per-colour
    def id - see _cycling_color's "every node can carry its own arbitrary
    hex colour" contract - and would reintroduce exactly the kind of
    per-render id-collision risk _arrow_marker's own uuid-suffix fix
    exists to prevent). Purely decorative: drawn after the base box, before
    any text, so it can never affect text layout or contrast."""
    # `opacity`, not `fill-opacity` - a real, confirmed collision: this
    # module's own swimlane renderer identifies its lane bands by querying
    # for "the only <rect> elements with a fill-opacity" (test_diagrams.py's
    # own test_swimlane_draws_a_full_height_lane_band_not_just_a_header),
    # so a sheen overlay using that same attribute name silently inflated
    # that count on every node box drawn inside a lane. `opacity` achieves
    # the identical visible transparency (this rect has no stroke, so the
    # two attributes are visually equivalent here) without colliding with
    # that unrelated convention.
    top_h = max(height * 0.46, 1.0)
    return (
        f'<rect x="{x:.1f}" y="{y:.1f}" width="{width:.1f}" height="{top_h:.1f}" rx="{rx:.1f}" '
        f'fill="#ffffff" opacity="0.16" style="pointer-events:none"/>'
    )


def _sheen_overlay_circle(cx: float, cy: float, r: float) -> str:
    """Same technique as _sheen_overlay_rect, for a circular icon badge - a
    smaller, upward-and-left-offset semi-transparent white circle, the
    classic "glossy sphere" highlight a real SmartArt icon-in-a-circle
    uses."""
    hr = r * 0.62
    hx = cx - r * 0.28
    hy = cy - r * 0.32
    return f'<circle cx="{hx:.1f}" cy="{hy:.1f}" r="{hr:.1f}" fill="#ffffff" opacity="0.22" style="pointer-events:none"/>'


# ---------------------------------------------------------------------------
# icon badges (smart_art/chevron_process/funnel/honeycomb/puzzle_pieces)
# ---------------------------------------------------------------------------

# Every drawer below is pure geometry (circles/rects/polygons/lines only,
# no text glyph, no emoji/unicode symbol, no external asset) - the same
# reason every OTHER shape in this module is drawn this way (see this
# file's own module docstring): a glyph font falls back inconsistently
# across the editor, the Playwright PDF export and a reader's own device,
# which is exactly the "never garbled, never a font-dependent surprise"
# guarantee this whole renderer exists to give diagram text. Each drawer
# takes a LOCAL coordinate box of roughly -12..12 (a 24x24 "icon grid",
# the same convention a real icon font's glyphs are designed to) and is
# wrapped in a `translate(cx,cy) scale(r/14)` group by `_draw_icon` - so a
# drawer never needs to know its own final size or position.
def _icon_person(color: str) -> str:
    return f'<circle cx="0" cy="-5" r="4.2" fill="{color}"/><path d="M-7,10 Q0,-2 7,10 Z" fill="{color}"/>'


def _icon_people(color: str) -> str:
    return (
        f'<circle cx="-5" cy="-5" r="3.4" fill="{color}"/><path d="M-10,9 Q-5,0 0,9 Z" fill="{color}"/>'
        f'<circle cx="5" cy="-5" r="3.4" fill="{color}"/><path d="M0,9 Q5,0 10,9 Z" fill="{color}"/>'
    )


def _icon_gear(color: str) -> str:
    teeth = []
    for i in range(8):
        angle = math.pi * 2 * i / 8
        x1, y1 = 7.0 * math.cos(angle), 7.0 * math.sin(angle)
        x2, y2 = 10.5 * math.cos(angle), 10.5 * math.sin(angle)
        teeth.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="{color}" stroke-width="3.2"/>')
    return "".join(teeth) + f'<circle cx="0" cy="0" r="6.5" fill="none" stroke="{color}" stroke-width="2.6"/>'


def _icon_lock(color: str) -> str:
    return (
        f'<path d="M-5,-2 L-5,-5 A5,5 0 0 1 5,-5 L5,-2" fill="none" stroke="{color}" stroke-width="2.4"/>'
        f'<rect x="-7" y="-2" width="14" height="11" rx="2" fill="{color}"/>'
    )


def _icon_shield(color: str) -> str:
    return f'<path d="M0,-11 L9,-6 L9,2 Q9,9 0,12 Q-9,9 -9,2 L-9,-6 Z" fill="{color}"/>'


def _icon_chart_bar(color: str) -> str:
    return (
        f'<rect x="-9" y="2" width="5" height="9" fill="{color}"/>'
        f'<rect x="-2" y="-4" width="5" height="15" fill="{color}"/>'
        f'<rect x="5" y="-9" width="5" height="20" fill="{color}"/>'
    )


def _icon_chart_line(color: str) -> str:
    return (
        f'<polyline points="-10,8 -3,0 3,4 10,-8" fill="none" stroke="{color}" stroke-width="2.4" '
        f'stroke-linecap="round" stroke-linejoin="round"/>'
        f'<circle cx="10" cy="-8" r="2" fill="{color}"/>'
    )


def _icon_idea(color: str) -> str:
    return (
        f'<circle cx="0" cy="-3" r="7" fill="{color}"/>'
        f'<rect x="-3.5" y="5" width="7" height="4" rx="1.2" fill="{color}"/>'
    )


def _icon_check(color: str) -> str:
    return f'<polyline points="-7,0 -2,6 8,-7" fill="none" stroke="{color}" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>'


def _icon_warning(color: str) -> str:
    # The exclamation mark is cut OUT of the filled triangle (even-odd
    # fill) rather than drawn on top in a second, hardcoded colour - any
    # fixed colour there would turn invisible against a same-coloured icon
    # (confirmed: white-on-white when this draws as a white icon on an
    # accent-coloured badge, this module's own default).
    return (
        f'<path fill-rule="evenodd" fill="{color}" d="M0,-11 L11,9 L-11,9 Z '
        f"M-1.3,-4 L1.3,-4 L0.9,3 L-0.9,3 Z "
        f'M-1.5,5.5 A1.5,1.5 0 1 0 1.5,5.5 A1.5,1.5 0 1 0 -1.5,5.5 Z"/>'
    )


def _icon_clock(color: str) -> str:
    return (
        f'<circle cx="0" cy="0" r="10" fill="none" stroke="{color}" stroke-width="2.4"/>'
        f'<line x1="0" y1="0" x2="0" y2="-6" stroke="{color}" stroke-width="2.2" stroke-linecap="round"/>'
        f'<line x1="0" y1="0" x2="4.5" y2="2" stroke="{color}" stroke-width="2.2" stroke-linecap="round"/>'
    )


def _icon_target(color: str) -> str:
    return (
        f'<circle cx="0" cy="0" r="10" fill="none" stroke="{color}" stroke-width="2.2"/>'
        f'<circle cx="0" cy="0" r="6" fill="none" stroke="{color}" stroke-width="2.2"/>'
        f'<circle cx="0" cy="0" r="2" fill="{color}"/>'
    )


def _icon_arrow(color: str) -> str:
    return f'<path d="M-9,-6 L3,-6 L3,-10 L11,0 L3,10 L3,6 L-9,6 Z" fill="{color}"/>'


def _icon_document(color: str) -> str:
    # The two text lines are CUT OUT of the filled page shape (even-odd
    # fill) rather than drawn on top in a second, hardcoded colour - see
    # `_icon_warning`'s own comment on why a fixed overlay colour goes
    # invisible against a same-coloured icon. The folded top-right corner
    # is already absent from the outer path itself (the diagonal from
    # (3,-10) to (7,-6) cuts it off), no separate cutout needed for that.
    return (
        f'<path fill-rule="evenodd" fill="{color}" d="M-7,-10 L3,-10 L7,-6 L7,10 L-7,10 Z '
        f"M-4,-0.7 L4,-0.7 L4,0.7 L-4,0.7 Z "
        f'M-4,3.3 L4,3.3 L4,4.7 L-4,4.7 Z"/>'
    )


def _icon_scales(color: str) -> str:
    """Scales of justice - a vertical post + horizontal beam, a pan (open
    arc) hanging from each end, used for "policy"/"permission"/"compliance"
    content (e.g. an IAM-style allow/deny evaluation) distinct from
    _icon_check's single checkmark."""
    return (
        f'<line x1="0" y1="-9" x2="0" y2="8" stroke="{color}" stroke-width="2.2"/>'
        f'<line x1="-9" y1="-7" x2="9" y2="-7" stroke="{color}" stroke-width="2.2" stroke-linecap="round"/>'
        f'<line x1="-9" y1="-7" x2="-9" y2="-2" stroke="{color}" stroke-width="1.8"/>'
        f'<line x1="9" y1="-7" x2="9" y2="-2" stroke="{color}" stroke-width="1.8"/>'
        f'<path d="M-13,-2 A4.3,4.3 0 0 0 -4.7,-2 Z" fill="{color}"/>'
        f'<path d="M4.7,-2 A4.3,4.3 0 0 0 13,-2 Z" fill="{color}"/>'
        f'<rect x="-6" y="7" width="12" height="2.4" rx="1.2" fill="{color}"/>'
    )


def _icon_bucket(color: str) -> str:
    """A storage bucket/pail (narrower base, wider rim, a handle arc) -
    distinct from _icon_database's cylinder, for content that names a
    concrete storage container (e.g. "S3 bucket") rather than a generic
    database."""
    return (
        f'<path d="M-8,-5 L8,-5 L6,9 L-6,9 Z" fill="{color}"/>'
        f'<path d="M-6,-5 A6,5 0 0 1 6,-5" fill="none" stroke="{color}" stroke-width="2"/>'
    )


def _icon_database(color: str) -> str:
    return (
        f'<rect x="-8" y="-7" width="16" height="14" fill="{color}"/>'
        f'<ellipse cx="0" cy="7" rx="8" ry="3" fill="{color}"/>'
        f'<ellipse cx="0" cy="-7" rx="8" ry="3" fill="{color}"/>'
    )


def _icon_cloud(color: str) -> str:
    return (
        f'<circle cx="-5" cy="2" r="5.5" fill="{color}"/><circle cx="3" cy="-1" r="7" fill="{color}"/>'
        f'<circle cx="9" cy="3" r="4.5" fill="{color}"/><rect x="-9" y="2" width="20" height="6" rx="3" fill="{color}"/>'
    )


def _icon_globe(color: str) -> str:
    return (
        f'<circle cx="0" cy="0" r="10" fill="none" stroke="{color}" stroke-width="2.2"/>'
        f'<ellipse cx="0" cy="0" rx="4.2" ry="10" fill="none" stroke="{color}" stroke-width="1.8"/>'
        f'<line x1="-10" y1="0" x2="10" y2="0" stroke="{color}" stroke-width="1.8"/>'
    )


def _icon_mail(color: str) -> str:
    # The flap is CUT OUT of the filled envelope (even-odd fill), same
    # reasoning as `_icon_warning`/`_icon_document` above.
    return (
        f'<path fill-rule="evenodd" fill="{color}" d="M-10,-6 L10,-6 L10,7 L-10,7 Z '
        f'M-10,-6 L0,2 L10,-6 Z"/>'
    )


def _icon_search(color: str) -> str:
    return (
        f'<circle cx="-1.5" cy="-1.5" r="6.5" fill="none" stroke="{color}" stroke-width="2.4"/>'
        f'<line x1="3.5" y1="3.5" x2="10" y2="10" stroke="{color}" stroke-width="2.8" stroke-linecap="round"/>'
    )


def _icon_flag(color: str) -> str:
    return (
        f'<line x1="-6" y1="-10" x2="-6" y2="11" stroke="{color}" stroke-width="2.2"/>'
        f'<path d="M-6,-9 L9,-5 L-6,-1 Z" fill="{color}"/>'
    )


def _icon_star(color: str) -> str:
    points = []
    for i in range(10):
        radius = 10.5 if i % 2 == 0 else 4.4
        angle = math.pi / 2 * 3 + math.pi * i / 5
        points.append(f"{radius * math.cos(angle):.1f},{-radius * math.sin(angle):.1f}")
    return f'<polygon points="{" ".join(points)}" fill="{color}"/>'


def _icon_money(color: str) -> str:
    return (
        f'<circle cx="0" cy="0" r="10.5" fill="none" stroke="{color}" stroke-width="2.2"/>'
        f'<line x1="0" y1="-6" x2="0" y2="6" stroke="{color}" stroke-width="2"/>'
        f'<path d="M-3.5,-3.5 Q4,-3.5 4,-0.5 Q4,2.5 -3.5,2.5 Q4,2.5 4,5.5 Q4,8.5 -3.5,8.5" '
        f'fill="none" stroke="{color}" stroke-width="1.8" transform="translate(0,-2.5) scale(0.8)"/>'
    )


def _icon_calendar(color: str) -> str:
    return (
        f'<rect x="-9" y="-7" width="18" height="17" rx="1.5" fill="{color}"/>'
        f'<rect x="-9" y="-7" width="18" height="5" fill="#ffffff" opacity="0.4"/>'
        f'<line x1="-5" y1="-10" x2="-5" y2="-5" stroke="{color}" stroke-width="2" stroke-linecap="round"/>'
        f'<line x1="5" y1="-10" x2="5" y2="-5" stroke="{color}" stroke-width="2" stroke-linecap="round"/>'
    )


def _icon_link(color: str) -> str:
    return (
        f'<rect x="-10" y="-4" width="11" height="8" rx="4" fill="none" stroke="{color}" stroke-width="2.4" '
        f'transform="rotate(-30)"/>'
        f'<rect x="-1" y="-4" width="11" height="8" rx="4" fill="none" stroke="{color}" stroke-width="2.4" '
        f'transform="rotate(-30)"/>'
    )


# Keyed by every lowercased keyword a diagram spec's `node.icon` may use -
# several synonyms per concept (see DIAGRAM_SYSTEM's own icon guidance)
# since the model picking "people" vs "team" vs "users" for the same idea
# is exactly the kind of near-miss a strict single-keyword match would
# silently drop (drawing no icon at all, never an error - see
# `_draw_icon`'s own docstring).
_ICON_DRAWERS: dict[str, Callable[[str], str]] = {
    "person": _icon_person, "user": _icon_person, "individual": _icon_person,
    "people": _icon_people, "team": _icon_people, "users": _icon_people, "group": _icon_people,
    "gear": _icon_gear, "settings": _icon_gear, "process": _icon_gear, "config": _icon_gear, "configuration": _icon_gear,
    "lock": _icon_lock, "security": _icon_lock, "password": _icon_lock, "privacy": _icon_lock,
    "shield": _icon_shield, "protection": _icon_shield, "defense": _icon_shield, "safety": _icon_shield,
    "chart": _icon_chart_bar, "chart_bar": _icon_chart_bar, "analytics": _icon_chart_bar, "data": _icon_chart_bar, "metrics": _icon_chart_bar,
    "chart_line": _icon_chart_line, "growth": _icon_chart_line, "trend": _icon_chart_line, "progress": _icon_chart_line,
    "idea": _icon_idea, "lightbulb": _icon_idea, "insight": _icon_idea, "innovation": _icon_idea,
    "check": _icon_check, "success": _icon_check, "complete": _icon_check, "done": _icon_check, "quality": _icon_check,
    "warning": _icon_warning, "alert": _icon_warning, "risk": _icon_warning, "caution": _icon_warning, "issue": _icon_warning,
    "clock": _icon_clock, "time": _icon_clock, "schedule": _icon_clock, "speed": _icon_clock,
    "target": _icon_target, "goal": _icon_target, "objective": _icon_target, "focus": _icon_target,
    "arrow": _icon_arrow, "direction": _icon_arrow, "next": _icon_arrow,
    "document": _icon_document, "file": _icon_document, "report": _icon_document, "policy": _icon_document,
    "database": _icon_database, "data_store": _icon_database,
    "bucket": _icon_bucket, "storage": _icon_bucket, "s3": _icon_bucket, "container": _icon_bucket,
    "scales": _icon_scales, "justice": _icon_scales, "compliance": _icon_scales, "permission": _icon_scales, "evaluation": _icon_scales,
    "cloud": _icon_cloud, "network": _icon_cloud, "infrastructure": _icon_cloud,
    "globe": _icon_globe, "world": _icon_globe, "global": _icon_globe,
    "mail": _icon_mail, "email": _icon_mail, "message": _icon_mail, "communication": _icon_mail,
    "search": _icon_search, "research": _icon_search, "discover": _icon_search, "analysis": _icon_search,
    "flag": _icon_flag, "milestone": _icon_flag, "start": _icon_flag,
    "star": _icon_star, "quality_star": _icon_star, "premium": _icon_star, "featured": _icon_star,
    "money": _icon_money, "cost": _icon_money, "budget": _icon_money, "finance": _icon_money, "revenue": _icon_money,
    "calendar": _icon_calendar, "date": _icon_calendar, "plan": _icon_calendar, "planning": _icon_calendar,
    "link": _icon_link, "connection": _icon_link, "integration": _icon_link,
}


def _draw_icon(icon: str, *, cx: float, cy: float, r: float, color: str = "#ffffff") -> str:
    """One pictogram, centred at (cx, cy), scaled to roughly fit radius
    `r`. `icon` is matched case/whitespace-insensitively against
    `_ICON_DRAWERS` - an unrecognised or blank value draws nothing (""),
    never an error and never a placeholder glyph that would misrepresent
    what the model actually asked for."""
    drawer = _ICON_DRAWERS.get(icon.strip().lower().replace(" ", "_").replace("-", "_"))
    if drawer is None:
        return ""
    scale = r / 14.0
    # class="diagram-icon" marks this subtree as decorative glyph artwork
    # in small LOCAL coordinates - app.services.diagram_render_qa's edge/
    # node geometry scan (which has no notion of SVG `transform`) relies on
    # this exact class name to skip it, never misreading an icon's own
    # path/line coordinates as absolute canvas geometry.
    return (
        f'<g class="diagram-icon" transform="translate({cx:.1f},{cy:.1f}) scale({scale:.3f})">'
        f"{drawer(color)}</g>"
    )


# A node's icon badge, when present - the SAME visual language across every
# kind that calls this (smart_art, chevron_process, funnel, honeycomb,
# puzzle_pieces): a solid accent-coloured circle with the pictogram drawn
# in white inside it, same proportions a real presentation-software
# SmartArt "icon in a circle" layout uses.
_ICON_BADGE_RADIUS = 22.0


def _icon_badge(node: DiagramNode, *, cx: float, cy: float, theme: TemplateTheme, color: str | None = None) -> str:
    icon_svg = _draw_icon(node.icon, cx=cx, cy=cy, r=_ICON_BADGE_RADIUS * 0.56, color="#ffffff")
    if not icon_svg:
        return ""
    fill = color or theme.accent_color
    return (
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{_ICON_BADGE_RADIUS:.1f}" fill="{fill}" '
        f'filter="url(#{_SHADOW_FILTER_ID})"/>'
        f"{_sheen_overlay_circle(cx, cy, _ICON_BADGE_RADIUS)}"
        f"{icon_svg}"
    )


def _node_block(
    node: DiagramNode,
    *,
    x: float,
    y: float,
    width: float,
    theme: TemplateTheme,
    badge: str | None = None,
    emphasis: bool = False,
    box_shape: str = "rounded",
    colors: tuple[str, str] | None = None,
    icon_badge: bool = False,
    icon_color: str | None = None,
) -> tuple[str, float]:
    """One box: label (bold) + wrapped detail. Returns (svg, height).
    `emphasis` marks the central/focal subject of a concept map - a heavier,
    accent-toned box so a reader's eye lands on it first. `colors`, when
    given, is (fill, stroke) and overrides `emphasis`'s own colour choice -
    for flow_chart's semantic start/end/process colouring (see
    _FLOW_ROLE_COLORS), which is about the node's ROLE, not focal emphasis.
    `box_shape` only changes the background's own border - every text/
    wrapping/tooltip rule below is completely shape-independent, so a new
    shape can never reintroduce a text-fit bug already solved for the
    default "rounded" box:
    "rounded" (default) - a rounded rectangle, same as always.
    "sharp" - a plain rectangle (data_flow_diagram's external entity,
    er_diagram's entity).
    "store" - an open-ended rectangle: top/bottom border only, no left/right
    sides - the standard notation for a data_flow_diagram data store.
    "pill" - a fully-rounded stadium shape (flow_chart's start/end nodes).

    `icon_badge`, when true AND `node.icon` resolves to a known pictogram
    (see `_ICON_DRAWERS`), draws that pictogram in a bigger accent-coloured
    circle in place of the small numbered badge - the "icon in a circle"
    look real presentation-software SmartArt uses (smart_art/
    chevron_process callers only; every other kind leaves this False and
    keeps today's numbered-badge/no-badge look unchanged). Falls back to
    the ordinary numbered `badge` when the node's icon is blank or
    unrecognised, so a diagram never silently loses its step numbering
    just because the model left `icon` empty on one node."""
    label_size = _scaled_font_size(LABEL_SIZE)
    detail_size = _scaled_font_size(DETAIL_SIZE)
    has_icon = icon_badge and bool(_ICON_DRAWERS.get(node.icon.strip().lower().replace(" ", "_").replace("-", "_")))
    # UI/UX polish: a real, confirmed inconsistency - when icon_badge=True
    # but this one node's own `icon` keyword didn't resolve (see
    # `_ICON_DRAWERS`), this used to silently fall through to the ordinary
    # SMALL flat same-colour numbered badge below (no shadow, no sheen, no
    # per-item colour) while its sibling items with a recognised icon got
    # the bigger shadowed/sheened/palette-coloured circle - on a real
    # generated smart_art list this read as "half finished" (some items
    # polished, some plain) rather than one consistent design. When a step
    # number is available, the unrecognised-icon case now gets the exact
    # same premium circle with the number inside instead of a pictogram -
    # every item in an icon_badge list gets identical visual treatment
    # regardless of whether its own icon keyword happened to resolve.
    numbered_icon_circle = icon_badge and not has_icon and bool(badge)
    reserved_w = (2 * _ICON_BADGE_RADIUS + 14.0) if (has_icon or numbered_icon_circle) else (28.0 if badge else 0.0)
    inner_w = width - 2 * BOX_PADDING - reserved_w
    text_x = x + BOX_PADDING + reserved_w

    # Colour resolved up front (not after the text, as before) so the label/
    # detail text colour can react to how dark the resolved fill actually is
    # - see _readable_text_colors. Priority order unchanged from before this
    # move: an explicit `colors=` pair, then Edit Visuals' per-node override,
    # then an icon_badge accent, then the plain/emphasis default.
    if colors is not None:
        fill, stroke = colors
        stroke_width = 2.0
    elif _HEX_RE.match(node.color.strip()):
        # Edit Visuals (flowchart editor)'s per-node colour override, for
        # every kind that doesn't already compute its own semantic `colors`
        # pair (flow_chart/process/decision_tree's role colouring via
        # `_node_colors` above still takes priority when a caller passes
        # `colors=` explicitly) - without this, a manual colour pick on e.g.
        # a concept_map/hierarchy/tree node persisted correctly to the spec
        # but was silently discarded on every render, since those layout
        # functions call this with `colors=None` and never look at
        # `node.color` themselves.
        stroke = node.color.strip()
        fill = _tint(stroke)
        stroke_width = 2.5 if emphasis else 1.5
    elif icon_badge and icon_color:
        # UI/UX polish: an icon_badge list (smart_art's own "list" style,
        # its only real caller - see `_layout_vertical`) used to draw its
        # own badge circle in a different colour per item (see `icon_color`
        # below) while the card itself stayed flat `theme.surface_color`/
        # `theme.border_color` regardless - a real, confirmed "half
        # decorated" look on a real generated smart_art list (colourful
        # icon circles sitting on identical plain grey cards). Giving the
        # card itself the SAME per-item colour the badge already uses gives
        # every item its own consistent visual identity, the real
        # "SmartArt list" look, instead of one colour accent floating on an
        # otherwise undifferentiated stack of cards.
        #
        # Universal "dark, rich colours, not washed-out pastels" fix, found
        # by an exhaustive audit that force-rendered and colour-checked
        # EVERY flow_chart/smart_art style's own real pixels (every other
        # style already uses this exact "hue as fill, darker shade as
        # border" convention - see `_cycling_color_bold`/
        # `_flow_role_colors` - this was the one spot still pale-tinting a
        # bold colour as the fill instead): the card's own fill used to be
        # `_tint(icon_color)`, the OLD pale convention this whole codebase
        # moved away from everywhere else, with the real hue relegated to
        # a thin border - this was the one `smart_art` style (its own
        # DEFAULT/fallback one) still shipping washed-out cards. `icon_color`
        # itself (already a validated, sufficiently dark hue - see
        # `_cycling_color`'s own palette entries) is now the fill directly;
        # `_readable_text_colors` below already auto-switches the label/
        # detail text to white once it sees how dark this fill actually is.
        fill = icon_color
        stroke = _shade(icon_color, toward_black=0.3)
        stroke_width = 1.5
    else:
        fill = theme.accent_soft if emphasis else theme.surface_color
        stroke = theme.accent_color if emphasis else theme.border_color
        stroke_width = 2.5 if emphasis else 1.5
    label_color, detail_color = _readable_text_colors(fill, theme)

    # Unbounded (999, not a real cap): the box below sizes itself from
    # however many lines come back, so capping here only ever threw away
    # real content rather than preventing overflow - a confirmed bug that
    # every other `_wrap` caller in this file (e.g. _layout_balance_comparison)
    # already avoids the same way. See this function's _layout_comparison
    # caller for the symptom (a comparison box's detail text cut off mid-
    # sentence with a trailing "…" even though the box had room to grow).
    label_lines = _wrap(node.label, font_size=label_size, width=inner_w, max_lines=999, bold=True) or ["—"]
    detail_lines = _wrap(node.detail, font_size=detail_size, width=inner_w, max_lines=999)

    # Short content stuck to the left edge of a box far wider than it needs
    # reads as broken, not as a paragraph - a real, confirmed complaint on
    # a wide data_flow_diagram entity box ("Prerequisites"), and again on a
    # data_flow_diagram STORE box carrying both a label and a short one-
    # line detail ("Velocity gradient" / "2x2 matrix icon (...)") inside a
    # box spanning the full canvas width, which the original "only when
    # there's no detail line at all" rule left stuck left with most of the
    # box empty. The real distinguishing test is how much of the box the
    # content actually NEEDS, not whether a detail line exists - a short
    # few-line block that fills well under half the available width still
    # reads as a header/caption, however many of those lines there are; a
    # genuinely long wrapped paragraph (where most of the width IS used)
    # still reads better left-aligned, exactly as before.
    total_lines = len(label_lines) + len(detail_lines)
    widest_line_w = max(
        [len(line) * label_size * _BOLD_RATIO for line in label_lines]
        + [len(line) * detail_size * _SANS_RATIO for line in detail_lines],
        default=0.0,
    )
    center_block = reserved_w == 0.0 and total_lines <= 3 and widest_line_w < inner_w * 0.55
    label_anchor = "middle" if center_block else "start"
    label_x = (x + width / 2) if center_block else text_x
    content_top = y + BOX_PADDING
    label_svg, label_h = _text(
        label_x,
        content_top + label_size,
        label_lines,
        font_size=label_size,
        weight=600,
        color=label_color,
        font_family=theme.font_family,
        anchor=label_anchor,
    )
    bottom = content_top + label_h
    detail_svg = ""
    if detail_lines:
        bottom += 4
        detail_svg, detail_h = _text(
            label_x if center_block else text_x,
            bottom + detail_size * 0.9,
            detail_lines,
            font_size=detail_size,
            weight=400,
            color=detail_color,
            font_family=theme.font_family,
            anchor=label_anchor,
        )
        bottom += detail_h

    height = max(bottom - y + BOX_PADDING, 2 * BOX_PADDING + label_size + 6)

    # The tooltip carries the *full* label/detail even when the box itself had
    # to truncate the wrapped text - hovering always reveals everything.
    tooltip = node.label.strip()
    if node.detail.strip():
        tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()

    parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
    if box_shape == "pill":
        parts.append(
            f'<rect class="diagram-box" x="{x:.1f}" y="{y:.1f}" width="{width:.1f}" height="{height:.1f}" '
            f'rx="{height / 2:.1f}" fill="{fill}" stroke="{stroke}" stroke-width="{stroke_width}" '
            f'filter="url(#{_SHADOW_FILTER_ID})"/>'
        )
        parts.append(_sheen_overlay_rect(x, y, width, height, height / 2))
    elif box_shape == "store":
        # Open-ended: a borderless fill (for text contrast) plus separate
        # top/bottom lines only - never left/right, which is what makes this
        # notation read as "store" rather than "box" at a glance.
        parts.append(
            f'<rect class="diagram-box" x="{x:.1f}" y="{y:.1f}" width="{width:.1f}" height="{height:.1f}" '
            f'fill="{fill}" stroke="none"/>'
        )
        parts.append(
            f'<line x1="{x:.1f}" y1="{y:.1f}" x2="{x + width:.1f}" y2="{y:.1f}" '
            f'stroke="{stroke}" stroke-width="{stroke_width}"/>'
        )
        parts.append(
            f'<line x1="{x:.1f}" y1="{y + height:.1f}" x2="{x + width:.1f}" y2="{y + height:.1f}" '
            f'stroke="{stroke}" stroke-width="{stroke_width}"/>'
        )
    else:
        rx = 0 if box_shape == "sharp" else 10
        parts.append(
            f'<rect class="diagram-box" x="{x:.1f}" y="{y:.1f}" width="{width:.1f}" height="{height:.1f}" '
            f'rx="{rx}" fill="{fill}" stroke="{stroke}" stroke-width="{stroke_width}" '
            f'filter="url(#{_SHADOW_FILTER_ID})"/>'
        )
        parts.append(_sheen_overlay_rect(x, y, width, height, rx))
    if has_icon:
        icon_cx = x + BOX_PADDING + _ICON_BADGE_RADIUS
        icon_cy = y + height / 2
        parts.append(_icon_badge(node, cx=icon_cx, cy=icon_cy, theme=theme, color=icon_color))
    elif numbered_icon_circle:
        icon_cx = x + BOX_PADDING + _ICON_BADGE_RADIUS
        icon_cy = y + height / 2
        fill_b = icon_color or theme.accent_color
        parts.append(
            f'<circle cx="{icon_cx:.1f}" cy="{icon_cy:.1f}" r="{_ICON_BADGE_RADIUS:.1f}" fill="{fill_b}" '
            f'filter="url(#{_SHADOW_FILTER_ID})"/>'
        )
        parts.append(_sheen_overlay_circle(icon_cx, icon_cy, _ICON_BADGE_RADIUS))
        parts.append(
            f'<text x="{icon_cx:.1f}" y="{icon_cy + 6.0:.1f}" font-size="18" font-weight="700" '
            f'fill="#ffffff" text-anchor="middle" font-family="{escape(theme.font_family)}">{escape(badge)}</text>'
        )
    elif badge is not None:
        cy = y + BOX_PADDING + BADGE_RADIUS - 2
        cx = x + BOX_PADDING + BADGE_RADIUS - 6
        parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{BADGE_RADIUS:.1f}" fill="{theme.accent_color}"/>')
        parts.append(
            f'<text x="{cx:.1f}" y="{cy + 4.5:.1f}" font-size="13" font-weight="700" '
            f'fill="#ffffff" text-anchor="middle" font-family="{escape(theme.font_family)}">{escape(badge)}</text>'
        )
    parts.append(label_svg)
    if detail_svg:
        parts.append(detail_svg)
    group = f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>'
    return group, height


# Same post-scale reasoning as LABEL_SIZE/DETAIL_SIZE above - 12 / 0.757 = 15.9.
EDGE_LABEL_FONT_SIZE = 16.0
EDGE_LABEL_MAX_WIDTH = 200.0
EDGE_LABEL_LINE_GAP = 14.0  # vertical distance between wrapped lines
# The REAL floor the font-shrink fallback below must respect - a real,
# confirmed bug its first version had: it shrank toward `_MIN_READABLE_PX`
# (11.0), the SVG-LOCAL safety net every other kind's own font-shrink loop
# targets, without accounting for the fact that concept_map's wheel is
# scaled down from its own CANVAS_WIDTH to the page's real CONTENT_WIDTH
# before anyone ever reads it - the exact same post-scale reasoning the
# comment directly above already used to calibrate EDGE_LABEL_FONT_SIZE
# itself (12 / 0.757 = 15.9), just never carried through to this
# fallback. Confirmed by direct render: a shrunk font of 11.46 (comfortably
# above the generic MIN_READABLE_PX floor) still rendered at ~8.7px on the
# real page once scaled - caught by `diagram_render_qa.edge_label_font_
# size_issues` once that check was wired on, exactly the gap this
# constant closes. Uses CANVAS_WIDTH (the wheel's own fixed baseline, not
# whatever it may grow to) as the conservative assumption - growth only
# ever makes the real requirement stricter, so this is the right floor to
# aim for even though it can't see a later grow step from here.
_EDGE_LABEL_MIN_SCALED_FONT = 12.0 * CANVAS_WIDTH / CONTENT_WIDTH
# Duplicated from `diagram_render_qa._FONT_FLOOR_EDGE_LABEL` deliberately,
# same "kept in lockstep" convention `_MIN_READABLE_PX` already uses in
# this file (importing that module back here would be circular - it
# imports FROM this one). Used by `_layout_concept_wheel`'s own font-floor
# compensation against the ACTUAL canvas_w a diagram ends up with (not the
# fixed baseline `_EDGE_LABEL_MIN_SCALED_FONT` above conservatively
# assumes) - see that function's own docstring for why the direction here
# is an INCREASE, not a shrink, once canvas genuinely grows.
_EDGE_LABEL_FLOOR_PX = 12.0


def _edge_label_tier(line_count: int) -> str:
    """Short/medium/long classification built purely from `_wrap`'s own
    output (line count) - not a new measurement system, just a thin label
    for callers that want to react to a pill's rough size (e.g. giving a
    taller pill a little more collision-retry search room). "short" is a
    single line, "medium" is 2 lines (the pre-existing cap every diagram
    kind already rendered without truncating), "long" is anything that
    needed 3+ lines to say without cutting it off."""
    if line_count <= 1:
        return "short"
    if line_count <= 2:
        return "medium"
    return "long"


def _edge_label_layout(
    text: str, *, max_width: float, max_lines: int, allow_shrink: bool, font_scale: float = 1.0,
    min_font: float | None = None,
) -> tuple[list[str], float, float, float]:
    """Shared sizing core for `_edge_label_pill_width`/`_edge_label` -
    returns (lines, font_size, pill_width, pill_height), computed exactly
    once so both functions always agree on what will actually be drawn
    (the collision checks in `_layout_concept_wheel` depend on this).

    `max_lines`/`allow_shrink` default to this function's ORIGINAL,
    unconditional behaviour (wrap to 2 lines, truncate with an ellipsis
    past that - `_wrap`'s own long-standing contract) for every existing
    caller across every other diagram kind (flow_chart, decision_tree,
    hierarchy, cycle, ...), which never pass these new parameters and so
    are byte-for-byte unaffected by anything below. Only concept_map's own
    call sites opt into the wider, truncation-free behaviour.

    `font_scale` (also opt-in, defaults to 1.0 - a pure no-op for every
    existing caller) multiplies the nominal font before anything else runs
    - `_layout_concept_wheel`'s own font-floor compensation uses this to
    counteract a diagram's own canvas growth (see that function's
    docstring on why the needed direction is an INCREASE, not a shrink).

    `min_font` (opt-in, defaults to None - meaning "use `_EDGE_LABEL_MIN_
    SCALED_FONT`, the floor calibrated for the fixed BASELINE canvas")
    lets a caller whose diagram's canvas has actually GROWN past that
    baseline pass the real, current floor instead - a real, confirmed
    bug the default alone can't fix: once `font_scale` > 1.0 (canvas
    grown), the nominal font is ALREADY exactly at the grown canvas's own
    floor (that's how `font_scale` itself is defined), so multiplying the
    baseline's fixed constant by `font_scale` does not track the same
    ratio and can let the shrink search below drop a hair under the
    REAL current floor - confirmed by direct render (a font that should
    clear 12.0px rendered at 11.9px). Passing the real floor explicitly
    closes that gap exactly, with zero effect on any caller that leaves
    it at None.

    When `allow_shrink` is set and the text still doesn't fit within
    `max_lines` at the nominal font size (a confirmed ellipsis would
    result), this progressively shrinks the font instead of accepting
    that truncation - the same "more lines, then a smaller font, never
    silent data loss" fallback `_layout_decision_tree`'s own font-shrink
    loop already uses (mirroring its `_MIN_READABLE_PX` floor so a shrunk
    edge label never renders illegibly small) - reserved for genuinely
    long/pathological text a reasonable relationship phrase would never
    hit at the normal `max_lines` budget."""
    font_size = _scaled_font_size(EDGE_LABEL_FONT_SIZE) * font_scale
    inner_w = max_width - 16.0
    lines = _wrap(text, font_size=font_size, width=inner_w, max_lines=max_lines)
    if allow_shrink and lines and lines[-1].endswith("…"):
        # A genuine safety valve, not the normal path - but root-caused and
        # retuned (production audit): the original version searched font-
        # shrink-first, line-count-second - it accepted the FIRST (even
        # tiny) font reduction that happened to fit within a flat, already-
        # generous +4-line budget, which meant an ordinary ~50-80 character
        # phrase (not pathological at all) could land as a tall, narrow
        # 6-8 line "needle" pill on its very first shrink attempt, simply
        # because that budget was available on every attempt regardless of
        # whether fewer extra lines would have worked just as well with a
        # smaller shrink. That needle shape is exactly what starved dense,
        # many-satellite wheels of the tangential room adjacent spokes'
        # labels need (confirmed: the tangential gap between adjacent spoke
        # midpoints is a fixed geometric quantity no amount of offset
        # retrying can create more of - the fix belongs here, in the shape
        # the pill is given in the first place, not in the retry search).
        #
        # Inverted: tries to keep the ORIGINAL `max_lines` budget first
        # (extra=0), shrinking the font from nominal down to the
        # readability floor looking for a fit within THAT line count -
        # only escalates to one more line, back at the nominal font
        # again, once the floor genuinely can't make the current line
        # budget work. This favours "same line count, a bit smaller font"
        # over "nominal font, several more lines" for exactly the same
        # ordinary-length text that used to reach for the full +4 lines
        # immediately, producing a visibly more compact (shorter, not
        # needle-thin) pill - with zero per-length/per-count special-
        # casing, since every text length runs through the identical
        # search.
        # The shrink floor itself must track `font_scale`/`min_font` too -
        # a real, confirmed bug an earlier version had: a FIXED floor here
        # silently undid Fix C's whole-diagram font compensation for
        # exactly the long/pathological labels that most need it, since
        # this inner search would happily shrink a scaled-up starting font
        # all the way back down past the floor the compensation was trying
        # to raise. `min_font`, when the caller provides it, is the real,
        # CURRENT-canvas floor (see this function's own docstring on why
        # `_EDGE_LABEL_MIN_SCALED_FONT * font_scale` alone isn't quite the
        # same number and can land a hair under it).
        min_scaled_font = min_font if min_font is not None else (_EDGE_LABEL_MIN_SCALED_FONT * font_scale)
        best: tuple[list[str], float] | None = None
        last_attempt: tuple[list[str], float] = (lines, font_size)
        for extra in range(0, 5):
            candidate_max_lines = max_lines + extra
            shrunk = font_size
            while True:
                candidate = _wrap(text, font_size=shrunk, width=inner_w, max_lines=candidate_max_lines)
                if candidate:
                    last_attempt = (candidate, shrunk)
                if candidate and not candidate[-1].endswith("…"):
                    best = (candidate, shrunk)
                    break
                if shrunk <= min_scaled_font:
                    break
                shrunk = max(shrunk * 0.92, min_scaled_font)
            if best:
                break
        # Genuinely pathological input even the most generous budget can't
        # cleanly fit: keep the last, smallest-font/most-lines attempt
        # actually tried (never loop forever) - same last-resort contract
        # as before, just reached via a search that tries the more compact
        # shapes first.
        lines, font_size = best if best else last_attempt
    if not lines:
        return [], font_size, 0.0, 0.0
    longest = max(len(line) for line in lines)
    width = min(max(longest * font_size * _SANS_RATIO + 14, 40.0), max_width)
    _nominal_with_scale = _scaled_font_size(EDGE_LABEL_FONT_SIZE) * font_scale
    line_gap = _scaled_font_size(EDGE_LABEL_LINE_GAP) * (font_size / _nominal_with_scale)
    base_height = _scaled_font_size(18.0) * (font_size / _nominal_with_scale)
    height = base_height + (len(lines) - 1) * line_gap
    return lines, font_size, width, height


def _edge_label_pill_width(
    text: str, *, max_width: float = EDGE_LABEL_MAX_WIDTH, max_lines: int = 2, allow_shrink: bool = False,
    font_scale: float = 1.0, min_font: float | None = None,
) -> float:
    """The real pixel width `_edge_label` will draw this exact text's pill
    at - extracted so a caller can reserve layout space based on what a
    label ACTUALLY needs (a real, confirmed case: `_layout_concept_wheel`
    reserving a flat worst-case gap on every spoke, regardless of that
    diagram's own label lengths, pushed several ordinary short-label
    diagrams' canvases wide enough to fail the readability floor that a
    tighter, label-driven gap would have cleared easily). Returns 0.0 for
    blank text - the same "nothing to draw" contract `_edge_label` itself
    uses, so a caller can tell "no label, use the plain default gap" from
    "a real but short label, a small gap suffices" without duplicating
    this function's own blank-check."""
    text = text.strip()
    if not text:
        return 0.0
    _, _, width, _ = _edge_label_layout(
        text, max_width=max_width, max_lines=max_lines, allow_shrink=allow_shrink,
        font_scale=font_scale, min_font=min_font,
    )
    return width


def _edge_label(
    x: float, y: float, text: str, theme: TemplateTheme, *,
    max_width: float = EDGE_LABEL_MAX_WIDTH, max_lines: int = 2, allow_shrink: bool = False,
    font_scale: float = 1.0, min_font: float | None = None,
) -> str:
    """A small pill sitting on an edge, naming the relationship it
    represents. Wraps instead of overflowing its pill - same visual style
    as the single-line version when text is short, just taller when it
    isn't. `max_lines`/`allow_shrink`/`font_scale` are opt-in (see
    `_edge_label_layout`) - every existing caller keeps today's 2-line-
    then-ellipsis behaviour at the nominal font, unchanged."""
    text = text.strip()
    if not text:
        return ""
    # Same calibration _wrap already uses for every node box (confirmed
    # against real browser rendering - see _wrap's own docstring), not an
    # independent estimate: a mismatched ratio here left label pills ~27%
    # narrower than their real text, so the text overflowed the pill and
    # got clipped by whichever node box painted over it afterward (a real,
    # confirmed case: "Charge <-> Queue item" rendered as "harge <-> Queue
    # item" in an exported PDF).
    lines, font_size, width, height = _edge_label_layout(
        text, max_width=max_width, max_lines=max_lines, allow_shrink=allow_shrink,
        font_scale=font_scale, min_font=min_font,
    )
    if not lines:
        return ""
    line_gap = _scaled_font_size(EDGE_LABEL_LINE_GAP) * (font_size / (_scaled_font_size(EDGE_LABEL_FONT_SIZE) * font_scale))
    rect = (
        f'<rect class="diagram-edge-label" x="{x - width / 2:.1f}" y="{y - height / 2:.1f}" '
        f'width="{width:.1f}" height="{height:.1f}" rx="9" fill="{theme.page_background}" '
        f'stroke="{theme.border_color}"/>'
    )
    start_y = y - (len(lines) - 1) * line_gap / 2 + 4
    spans = [
        f'<tspan x="{x:.1f}" dy="{0.0 if i == 0 else line_gap:.1f}">{escape(line)}</tspan>'
        for i, line in enumerate(lines)
    ]
    text_svg = (
        f'<text x="{x:.1f}" y="{start_y:.1f}" font-size="{font_size:.1f}" fill="{theme.muted_color}" '
        f'text-anchor="middle" font-family="{escape(theme.font_family)}">{"".join(spans)}</text>'
    )
    return rect + text_svg


# ---------------------------------------------------------------------------
# layouts
# ---------------------------------------------------------------------------


def _layout_vertical(
    nodes: list[DiagramNode],
    edges: list[DiagramEdge],
    *,
    theme: TemplateTheme,
    connected: bool,
    top: float,
    icon_badge: bool = False,
) -> tuple[list[str], float]:
    """Stacked boxes, numbered. Connected kinds get an arrow + optional edge
    label. `icon_badge` (smart_art only - see render_diagram_svg's own
    dispatch) draws each node's own `node.icon` pictogram, cycling through
    the theme's own palette per node (the same "each item gets its own
    accent colour" look a real icon-badge SmartArt list uses) instead of
    the plain numbered badge every other caller of this function keeps."""
    edge_labels = {(e.source, e.target): e.label for e in edges}
    box_w = CANVAS_WIDTH - 2 * MARGIN
    # Reserve enough vertical room for a wrapped, two-line edge label (up to
    # ~32px tall) plus real clearance above/below it - a tighter gap could
    # let a long transition label crowd the boxes on either side.
    gap = 60.0 if connected else 26.0
    x = MARGIN
    y = top
    elements: list[str] = []
    if connected:
        elements.append(_arrow_marker("diagram-arrow", theme.accent_color))
    palette = _cycling_palette(theme)

    previous_bottom: float | None = None
    for index, node in enumerate(nodes):
        if connected and previous_bottom is not None:
            mid_x = x + box_w / 2
            elements.append(
                f'<line x1="{mid_x:.1f}" y1="{previous_bottom:.1f}" x2="{mid_x:.1f}" '
                f'y2="{y - 4:.1f}" stroke="{theme.accent_color}" stroke-width="2" '
                f'marker-end="url(#diagram-arrow)"/>'
            )
            key = (nodes[index - 1].id, node.id)
            elements.append(_edge_label(mid_x, (previous_bottom + y - 4) / 2, edge_labels.get(key, ""), theme))

        svg, height = _node_block(
            node, x=x, y=y, width=box_w, theme=theme, badge=str(index + 1),
            icon_badge=icon_badge, icon_color=palette[index % len(palette)][1] if icon_badge else None,
        )
        elements.append(svg)
        previous_bottom = y + height
        y = previous_bottom + gap

    total_height = y - gap - top if nodes else 0.0
    return elements, total_height


# --- smart_art: multiple visual styles ------------------------------------
#
# Diagram-variety fix (client-confirmed complaint, course audit): every
# smart_art diagram looked identical - the same single full-width vertical
# column every time (`_layout_vertical` above). `_render_diagram_svg`'s own
# smart_art dispatch now picks between that and the grid below,
# deterministically per diagram (see `_smart_art_style`), so the SAME spec
# always renders the SAME way on every regeneration while DIFFERENT
# diagrams across a course naturally land on different looks.
_ICON_GRID_LABEL_SIZE = 18.0
_ICON_GRID_DETAIL_SIZE = 14.5
_ICON_GRID_GAP = 22.0


def _layout_icon_grid(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """A grid of accent-tinted tiles (icon-or-number badge, bold title,
    wrapped detail) - the real presentation-software "icon list" SmartArt
    look, laid out in columns rather than `_layout_vertical`'s own single
    full-width column - see this kind's own style-rotation comment above.
    For a SET of related items with no inherent order (the same "structure,
    not sequence" reasoning every other unordered kind in this module
    documents) - never draws a connecting line between tiles, same as
    `_layout_vertical`'s own disconnected mode."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    cols = min(2 if count <= 4 else (3 if count <= 9 else 4), count)
    rows = math.ceil(count / cols)
    tile_w = (CANVAS_WIDTH - 2 * MARGIN - (cols - 1) * _ICON_GRID_GAP) / cols
    label_size = _scaled_font_size(_ICON_GRID_LABEL_SIZE)
    detail_size = _scaled_font_size(_ICON_GRID_DETAIL_SIZE)
    inner_w = tile_w - 32.0
    badge_r = _ICON_BADGE_RADIUS

    # Every tile in a row shares the same height - an uneven grid reads as
    # sloppy, the same "uniform row" rule `_layout_honeycomb`'s own cells
    # already follow. max_lines is deliberately unbounded (999, not a real
    # cap) for both label and detail - the box grows to fit the text, the
    # same "never truncate" rule every shape in this module follows.
    tile_lines: list[tuple[list[str], list[str]]] = []
    tile_text_h: list[float] = []
    for node in nodes:
        label_lines = _wrap(node.label, font_size=label_size, width=inner_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=inner_w, max_lines=999)
        tile_lines.append((label_lines, detail_lines))
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        tile_text_h.append(text_h)

    elements: list[str] = []
    y = top
    index = 0
    for _row in range(rows):
        row_count = min(cols, count - index)
        row_h = max(tile_text_h[index : index + row_count], default=0.0) + 2 * badge_r + 46.0
        row_w = row_count * tile_w + (row_count - 1) * _ICON_GRID_GAP
        row_start_x = MARGIN + (CANVAS_WIDTH - 2 * MARGIN - row_w) / 2
        for col in range(row_count):
            node = nodes[index]
            label_lines, detail_lines = tile_lines[index]
            tx = row_start_x + col * (tile_w + _ICON_GRID_GAP)
            fill, stroke = _cycling_color_bold(node, theme, index)
            label_color, detail_color = _readable_text_colors(fill, theme)
            tooltip = node.label.strip()
            if node.detail.strip():
                tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
            parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
            parts.append(
                f'<rect class="diagram-box" x="{tx:.1f}" y="{y:.1f}" width="{tile_w:.1f}" height="{row_h:.1f}" '
                f'rx="14" fill="{fill}" stroke="{stroke}" stroke-width="2" filter="url(#{_SHADOW_FILTER_ID})"/>'
            )
            badge_cx, badge_cy = tx + tile_w / 2, y + 22.0 + badge_r
            # A white halo behind the badge - without it, a same-hue badge
            # on this now-same-hue card would blend straight into it.
            parts.append(f'<circle cx="{badge_cx:.1f}" cy="{badge_cy:.1f}" r="{badge_r + 3.0:.1f}" fill="#ffffff"/>')
            icon_svg = _icon_badge(node, cx=badge_cx, cy=badge_cy, theme=theme, color=stroke)
            if icon_svg:
                parts.append(icon_svg)
            else:
                parts.append(
                    f'<circle cx="{badge_cx:.1f}" cy="{badge_cy:.1f}" r="{badge_r:.1f}" fill="{stroke}" '
                    f'filter="url(#{_SHADOW_FILTER_ID})"/>'
                )
                parts.append(_sheen_overlay_circle(badge_cx, badge_cy, badge_r))
                parts.append(
                    f'<text x="{badge_cx:.1f}" y="{badge_cy + 6.0:.1f}" font-size="17" font-weight="700" '
                    f'fill="#ffffff" text-anchor="middle" font-family="{escape(theme.font_family)}">{index + 1}</text>'
                )
            text_top = badge_cy + badge_r + 14.0
            label_svg, label_h = _text(
                tx + tile_w / 2, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
                color=label_color, font_family=theme.font_family,
            )
            parts.append(label_svg)
            if detail_lines:
                detail_svg, _ = _text(
                    tx + tile_w / 2, text_top + label_h + 6.0 + detail_size * 0.85, detail_lines,
                    font_size=detail_size, weight=400, color=detail_color, font_family=theme.font_family,
                )
                parts.append(detail_svg)
            elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
            index += 1
        y += row_h + _ICON_GRID_GAP

    return elements, (y - _ICON_GRID_GAP - top)


_STEM_ICON_R = 24.0
_STEM_LABEL_SIZE = 16.0
_STEM_DETAIL_SIZE = 13.5
_STEM_GAP = 30.0
_STEM_LEN = 64.0
_STEM_COLS_MAX = 5


def _layout_smart_art_stems(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """A row of icon-topped vertical "stems" rising from a shared baseline,
    each stem's own heading + wrapped detail stacked directly above its
    icon badge, bottom-aligned against it regardless of line count - the
    real presentation-software "icon stems"/lollipop SmartArt look,
    visually distinct from both `_layout_vertical`'s single column and
    `_layout_icon_grid`'s filled tiles (see this kind's own style-rotation
    comment above). For a SET with no inherent order - same "structure, not
    sequence" reasoning every unordered kind in this module documents -
    never draws a connecting line between stems. Wraps to a new row (like a
    printed paragraph), the same convention `_layout_process_step_cards`
    already uses, once more than `_STEM_COLS_MAX` items would otherwise
    squeeze every column too narrow to hold real text.

    Every item gets an invisible `class="diagram-box"` hit-box (the same
    trick `_layout_gauge_chart`'s own `opacity="0"` circle already uses) -
    this style has no visible box of its own (a bare stem + icon, by
    design), but app.services.diagram_render_qa's overflow/overlap checks,
    and the hover tooltip, both key off a real `diagram-box` shape; without
    one here, both would silently skip every stem."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    label_size = _scaled_font_size(_STEM_LABEL_SIZE)
    detail_size = _scaled_font_size(_STEM_DETAIL_SIZE)
    # Diagram-correctness/visual-quality audit: a real, confirmed bug - a
    # column count fixed at `_STEM_COLS_MAX` regardless of content never
    # left room for a longer single WORD (not just a longer label), so an
    # entirely ordinary word ("requirements", "architecture") that merely
    # exceeded `_wrap`'s own mid-word force-break threshold at that width
    # rendered split mid-syllable ("requirement"/"s") - the same category
    # of bug already fixed for `spectrum`/puzzle_pieces/nested_circles in
    # an earlier audit, by growing the box to fit the longest word instead
    # of loosening `_wrap`'s own threshold (confirmed the wrong fix here:
    # it let other kinds' fixed-width boxes genuinely overflow). Fewer,
    # wider columns (down to a floor of 1) until every item's own longest
    # word actually fits closes this the same way, while leaving `_wrap`
    # itself untouched for every other kind that depends on its current
    # behaviour.
    longest_label_word = max((w for n in nodes for w in n.label.split()), key=len, default="")
    longest_detail_word = max((w for n in nodes for w in n.detail.split()), key=len, default="")
    min_inner_w = max(
        len(longest_label_word) * label_size * _BOLD_RATIO,
        len(longest_detail_word) * detail_size * _SANS_RATIO,
    ) + 4.0
    cols = min(count, _STEM_COLS_MAX)
    while cols > 1:
        candidate_col_w = (CANVAS_WIDTH - 2 * MARGIN - (cols - 1) * _STEM_GAP) / cols
        if candidate_col_w - 24.0 >= min_inner_w:
            break
        cols -= 1
    rows = math.ceil(count / cols)
    col_w = (CANVAS_WIDTH - 2 * MARGIN - (cols - 1) * _STEM_GAP) / cols
    inner_w = col_w - 24.0
    icon_r = _STEM_ICON_R

    item_lines: list[tuple[list[str], list[str]]] = []
    item_text_h: list[float] = []
    for node in nodes:
        label_lines = _wrap(node.label, font_size=label_size, width=inner_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=inner_w, max_lines=999)
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        item_lines.append((label_lines, detail_lines))
        item_text_h.append(text_h)

    elements: list[str] = []
    y = top
    index = 0
    for _row in range(rows):
        row_count = min(cols, count - index)
        row_text_h = max(item_text_h[index : index + row_count], default=0.0)
        row_w = row_count * col_w + (row_count - 1) * _STEM_GAP
        row_start_x = MARGIN + (CANVAS_WIDTH - 2 * MARGIN - row_w) / 2
        icon_cy = y + row_text_h + 18.0 + icon_r
        stem_bottom = icon_cy + icon_r + _STEM_LEN
        for col in range(row_count):
            node = nodes[index]
            label_lines, detail_lines = item_lines[index]
            own_text_h = item_text_h[index]
            cx = row_start_x + col * (col_w + _STEM_GAP) + col_w / 2
            fill, stroke = _cycling_color(node, theme, index)
            text_top = icon_cy - icon_r - 14.0 - own_text_h
            tooltip = node.label.strip()
            if node.detail.strip():
                tooltip = f"{tooltip} — {node.detail.strip()}"
            parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
            parts.append(
                f'<rect class="diagram-box" x="{cx - col_w / 2:.1f}" y="{text_top:.1f}" '
                f'width="{col_w:.1f}" height="{stem_bottom - text_top:.1f}" fill="{theme.surface_color}" opacity="0"/>'
            )
            label_svg, label_h = _text(
                cx, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
                color=theme.text_color, font_family=theme.font_family,
            )
            parts.append(label_svg)
            if detail_lines:
                detail_svg, _ = _text(
                    cx, text_top + label_h + 6.0 + detail_size * 0.85, detail_lines, font_size=detail_size,
                    weight=400, color=theme.muted_color, font_family=theme.font_family,
                )
                parts.append(detail_svg)
            # class="diagram-icon" (not a real connector, despite being a
            # <line>): it runs from this SAME item's icon down to this SAME
            # item's own baseline, entirely inside the invisible hit-box
            # rect just above - without this class,
            # app.services.diagram_render_qa's edge-vs-node scan (which
            # treats any bare <line> as a connector) flagged every stem as
            # "crossing" its own item's box, a confirmed false positive.
            parts.append(
                f'<line class="diagram-icon" x1="{cx:.1f}" y1="{icon_cy + icon_r:.1f}" x2="{cx:.1f}" '
                f'y2="{stem_bottom:.1f}" stroke="{stroke}" stroke-width="5" stroke-linecap="round"/>'
            )
            icon_svg = _icon_badge(node, cx=cx, cy=icon_cy, theme=theme, color=stroke)
            if icon_svg:
                parts.append(icon_svg)
            else:
                parts.append(
                    f'<circle cx="{cx:.1f}" cy="{icon_cy:.1f}" r="{icon_r:.1f}" fill="{stroke}" '
                    f'filter="url(#{_SHADOW_FILTER_ID})"/>'
                )
                parts.append(_sheen_overlay_circle(cx, icon_cy, icon_r))
            elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
            index += 1
        y = stem_bottom + _STEM_GAP

    return elements, (y - _STEM_GAP - top)


_CIRCLE_ROW_R = 76.0
_CIRCLE_ROW_LABEL_SIZE = 17.0
_CIRCLE_ROW_DETAIL_SIZE = 15.0
_CIRCLE_ROW_GAP_X = 36.0
_CIRCLE_ROW_COLS_MAX = 3


def _layout_smart_art_circles(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """A row of big solid-colour circles (icon-or-number inside), each
    item's own bold, accent-coloured heading ABOVE its circle and a plain
    wrapped paragraph BELOW it - the real presentation-software "icon
    circles" SmartArt look (heading/circle/paragraph, in that vertical
    order), visually distinct from every other smart_art style this module
    already draws: `_layout_vertical`'s single column, `_layout_icon_grid`'s
    filled tiles, `_layout_smart_art_stems`'s icon-topped lollipops (see
    this kind's own style-rotation comment on `_smart_art_style`). Wraps to
    a new row (same convention `_layout_process_step_cards`/
    `_layout_smart_art_stems` already use) once more than
    `_CIRCLE_ROW_COLS_MAX` items would otherwise squeeze every column too
    narrow for a real heading.

    Every item gets an invisible `class="diagram-box"` hit-box spanning its
    WHOLE column (heading + circle + paragraph) - the same `_layout_smart_
    art_stems` trick (see its own docstring): this style's only real
    visible shape is the circle, far too small on its own to contain the
    heading/paragraph text above and below it, so app.services.diagram_
    render_qa's text-overflow check would flag both as "past the node's
    edge" if it had to measure them against the circle alone."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    cols = min(count, _CIRCLE_ROW_COLS_MAX)
    rows = math.ceil(count / cols)
    col_w = (CANVAS_WIDTH - 2 * MARGIN - (cols - 1) * _CIRCLE_ROW_GAP_X) / cols
    label_size = _scaled_font_size(_CIRCLE_ROW_LABEL_SIZE)
    detail_size = _scaled_font_size(_CIRCLE_ROW_DETAIL_SIZE)
    inner_w = col_w - 20.0
    r = _CIRCLE_ROW_R

    item_lines: list[tuple[list[str], list[str]]] = []
    item_label_h: list[float] = []
    item_detail_h: list[float] = []
    for node in nodes:
        label_lines = _wrap(node.label, font_size=label_size, width=inner_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=inner_w, max_lines=999)
        item_lines.append((label_lines, detail_lines))
        item_label_h.append(len(label_lines) * label_size * LINE_HEIGHT)
        item_detail_h.append(len(detail_lines) * detail_size * LINE_HEIGHT if detail_lines else 0.0)

    elements: list[str] = []
    y = top
    index = 0
    for _row in range(rows):
        row_count = min(cols, count - index)
        row_label_h = max(item_label_h[index : index + row_count], default=0.0)
        row_detail_h = max(item_detail_h[index : index + row_count], default=0.0)
        circle_cy = y + row_label_h + 18.0 + r
        detail_top = circle_cy + r + 18.0
        row_h = (detail_top - y) + row_detail_h
        row_w = row_count * col_w + (row_count - 1) * _CIRCLE_ROW_GAP_X
        row_start_x = MARGIN + (CANVAS_WIDTH - 2 * MARGIN - row_w) / 2
        for col in range(row_count):
            node = nodes[index]
            label_lines, detail_lines = item_lines[index]
            cx = row_start_x + col * (col_w + _CIRCLE_ROW_GAP_X) + col_w / 2
            fill, stroke = _cycling_color(node, theme, index)
            tooltip = node.label.strip()
            if node.detail.strip():
                tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
            parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
            parts.append(
                f'<rect class="diagram-box" x="{cx - col_w / 2:.1f}" y="{y:.1f}" width="{col_w:.1f}" '
                f'height="{row_h:.1f}" fill="{theme.surface_color}" opacity="0"/>'
            )
            label_top = y
            label_svg, _ = _text(
                cx, label_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
                color=stroke, font_family=theme.font_family,
            )
            parts.append(label_svg)
            # White icon/number text is drawn on this circle below - the
            # cycling palette's usual pastel `fill` is far too light for
            # that (confirmed contrast bug, not just cosmetic); its own
            # darker `stroke` becomes the solid circle fill instead, same
            # fix already applied to sankey_flow's own node boxes.
            parts.append(
                f'<circle cx="{cx:.1f}" cy="{circle_cy:.1f}" r="{r:.1f}" fill="{stroke}" '
                f'filter="url(#{_SHADOW_FILTER_ID})"/>'
            )
            parts.append(_sheen_overlay_circle(cx, circle_cy, r))
            icon_svg = _draw_icon(node.icon, cx=cx, cy=circle_cy, r=r * 0.48, color="#ffffff")
            if icon_svg:
                parts.append(icon_svg)
            else:
                parts.append(
                    f'<text x="{cx:.1f}" y="{circle_cy + 9.0:.1f}" font-size="26" font-weight="800" '
                    f'fill="#ffffff" text-anchor="middle" font-family="{escape(theme.font_family)}">{index + 1}</text>'
                )
            if detail_lines:
                detail_svg, _ = _text(
                    cx, detail_top + detail_size * 0.85, detail_lines, font_size=detail_size,
                    weight=400, color=theme.muted_color, font_family=theme.font_family,
                )
                parts.append(detail_svg)
            elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
            index += 1
        y += row_h + _CIRCLE_ROW_GAP_X

    return elements, (y - _CIRCLE_ROW_GAP_X - top)


_CLUSTER_R = 50.0
_CLUSTER_RING_FRACTION = 0.85  # how far each circle's centre sits from the shared mid-point, as a fraction of 2*_CLUSTER_R - below 1.0, every pair of neighbours around the ring overlaps, the "flower of circles" look
_CLUSTER_CAPTION_GAP = 44.0
_CLUSTER_LABEL_SIZE = 17.0
_CLUSTER_DETAIL_SIZE = 15.0
_CLUSTER_MIN_ROW_H = 60.0
_CLUSTER_BADGE_R = 14.0


def _layout_smart_art_cluster(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """A tight "flower" of overlapping numbered circles on the left (every
    circle's own centre an equal distance from one shared mid-point, so
    each pair of neighbours around the ring overlaps - the real
    presentation-software "overlapping circles" SmartArt look), each
    item's own numbered-badge + bold heading + wrapped paragraph lined up
    in a plain vertical list on the right (same leader-line-free "a small
    colour-matched badge marks which circle a row belongs to" convention
    as this kind's own `_layout_layered_rings`, reused here because a
    literal leader line into a tight circle cluster has nowhere clean to
    land) - visually distinct from `_layout_smart_art_circles`'s own
    evenly-spaced, non-overlapping row of circles (see this kind's own
    style-rotation comment on `_smart_art_style`).

    The big circles are deliberately bare decoration (no `diagram-box`
    class - same reasoning `_layout_layered_rings`'s own ring bands
    already document: overlapping by design, not a layout bug). Each
    item's real hit-box is instead its own non-overlapping caption ROW,
    the same technique - this sidesteps the cluster's own unavoidable
    bounding-box overlap entirely, never needing a kind-level
    `_OVERLAP_EXEMPT_KINDS` entry."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    label_size = _scaled_font_size(_CLUSTER_LABEL_SIZE)
    detail_size = _scaled_font_size(_CLUSTER_DETAIL_SIZE)
    r = _CLUSTER_R
    offset = r * 2 * _CLUSTER_RING_FRACTION if count > 1 else 0.0
    raw_points = [_polar(0.0, 0.0, offset, i * 360.0 / count) for i in range(count)]
    min_x = min(p[0] for p in raw_points) - r
    max_x = max(p[0] for p in raw_points) + r
    min_y = min(p[1] for p in raw_points) - r
    max_y = max(p[1] for p in raw_points) + r
    cluster_h = max_y - min_y

    caption_x = MARGIN + (max_x - min_x) + _CLUSTER_CAPTION_GAP
    caption_w = CANVAS_WIDTH - MARGIN - caption_x

    item_lines: list[tuple[list[str], list[str]]] = []
    item_text_h: list[float] = []
    for node in nodes:
        label_lines = _wrap(node.label, font_size=label_size, width=caption_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=caption_w, max_lines=999)
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        item_lines.append((label_lines, detail_lines))
        item_text_h.append(text_h)

    row_h = max(_CLUSTER_MIN_ROW_H, max(item_text_h, default=0.0) + 24.0)
    content_h = max(count * row_h, cluster_h)
    shift_x = MARGIN - min_x
    shift_y = (top + content_h / 2) - (min_y + max_y) / 2
    rows_top = top + (content_h - count * row_h) / 2

    elements: list[str] = []
    for index, node in enumerate(nodes):
        cx, cy = shift_x + raw_points[index][0], shift_y + raw_points[index][1]
        _pastel_fill, fill = _cycling_color(node, theme, index)
        elements.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="{fill}" filter="url(#{_SHADOW_FILTER_ID})"/>')
        icon_svg = _draw_icon(node.icon, cx=cx, cy=cy, r=r * 0.48, color="#ffffff")
        if icon_svg:
            elements.append(icon_svg)
        else:
            elements.append(
                f'<text x="{cx:.1f}" y="{cy + 9.0:.1f}" font-size="26" font-weight="800" '
                f'fill="#ffffff" text-anchor="middle" font-family="{escape(theme.font_family)}">{index + 1}</text>'
            )

    for index, node in enumerate(nodes):
        label_lines, detail_lines = item_lines[index]
        own_text_h = item_text_h[index]
        _pastel_fill, stroke = _cycling_color(node, theme, index)
        row_y = rows_top + index * row_h
        row_cy = row_y + row_h / 2
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}"
        parts = [f"<title>{escape(tooltip)}</title>"]
        parts.append(
            f'<rect class="diagram-box" x="{MARGIN:.1f}" y="{row_y + 1.0:.1f}" width="{CANVAS_WIDTH - 2 * MARGIN:.1f}" '
            f'height="{row_h - 2.0:.1f}" fill="{theme.surface_color}" opacity="0"/>'
        )
        badge_cx = caption_x - _CLUSTER_CAPTION_GAP / 2
        parts.append(f'<circle cx="{badge_cx:.1f}" cy="{row_cy:.1f}" r="{_CLUSTER_BADGE_R:.1f}" fill="{stroke}"/>')
        parts.append(
            f'<text x="{badge_cx:.1f}" y="{row_cy + 5.0:.1f}" font-size="14" font-weight="800" '
            f'fill="#ffffff" text-anchor="middle" font-family="{escape(theme.font_family)}">{index + 1}</text>'
        )

        text_top = row_cy - own_text_h / 2
        label_svg, label_h = _text(
            caption_x, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
            color=stroke, font_family=theme.font_family, anchor="start",
        )
        parts.append(label_svg)
        if detail_lines:
            detail_svg, _ = _text(
                caption_x, text_top + label_h + 6.0 + detail_size * 0.85, detail_lines, font_size=detail_size,
                weight=400, color=theme.muted_color, font_family=theme.font_family, anchor="start",
            )
            parts.append(detail_svg)
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')

    return elements, content_h


_PIPE_RING_OUTER_R = 28.0
_PIPE_RING_INNER_R = 16.0
_PIPE_ICON_R = 15.0
_PIPE_LABEL_SIZE = 17.0
_PIPE_DETAIL_SIZE = 15.0
_PIPE_ROW_GAP = 18.0
_PIPE_MIN_ROW_H = 60.0


def _layout_smart_art_pipes(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """A plain full-width list where each row's badge is a thick coloured
    "ring" (an annulus: a solid circle with a smaller surface-colour circle
    punched out of its centre) with the item's own small icon badge
    overlapping its right edge, heading + paragraph to the right - the
    real presentation-software "pipes"/ring-icon SmartArt list look,
    visually distinct from `_layout_vertical`'s own plain numbered-badge
    rows and `_layout_icon_grid`'s filled tiles (see this kind's own
    style-rotation comment on `_smart_art_style`).

    The ring and its overlapping icon badge are bare decoration (same
    "overlapping-by-design, not a layout bug" reasoning `_layout_smart_art_
    cluster`'s own big circles already document) - each row's real hit-box
    is its own non-overlapping full-width rect instead."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    label_size = _scaled_font_size(_PIPE_LABEL_SIZE)
    detail_size = _scaled_font_size(_PIPE_DETAIL_SIZE)
    badge_w = 2 * _PIPE_RING_OUTER_R + _PIPE_ICON_R
    text_x = MARGIN + badge_w + 24.0
    text_w = CANVAS_WIDTH - MARGIN - text_x
    palette = _cycling_palette(theme)

    elements: list[str] = []
    y = top
    for index, node in enumerate(nodes):
        _pastel_fill, stroke = palette[index % len(palette)]
        label_lines = _wrap(node.label, font_size=label_size, width=text_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=text_w, max_lines=999)
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        row_h = max(_PIPE_MIN_ROW_H, text_h + 8.0, 2 * _PIPE_RING_OUTER_R)
        row_cy = y + row_h / 2

        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}"
        parts = [f"<title>{escape(tooltip)}</title>"]
        parts.append(
            f'<rect class="diagram-box" x="{MARGIN:.1f}" y="{y + 1.0:.1f}" width="{CANVAS_WIDTH - 2 * MARGIN:.1f}" '
            f'height="{row_h - 2.0:.1f}" fill="{theme.surface_color}" opacity="0"/>'
        )
        ring_cx = MARGIN + _PIPE_RING_OUTER_R
        parts.append(f'<circle cx="{ring_cx:.1f}" cy="{row_cy:.1f}" r="{_PIPE_RING_OUTER_R:.1f}" fill="{stroke}"/>')
        parts.append(f'<circle cx="{ring_cx:.1f}" cy="{row_cy:.1f}" r="{_PIPE_RING_INNER_R:.1f}" fill="{theme.surface_color}"/>')
        # Real, confirmed design complaint: the badge used to sit centred
        # ~70% INSIDE the ring (only a sliver poking past its edge), which
        # read as a confusing "bite taken out of the ring" blob rather than
        # two distinct shapes. Centring the badge exactly ON the ring's own
        # boundary (half in, half out) plus a crisp surface-colour stroke
        # around it is the familiar "notification badge on an avatar"
        # convention - reads as two clearly separate, intentional shapes.
        icon_cx = ring_cx + _PIPE_RING_OUTER_R
        icon_svg = _draw_icon(node.icon, cx=icon_cx, cy=row_cy, r=_PIPE_ICON_R * 0.62, color="#ffffff")
        parts.append(
            f'<circle cx="{icon_cx:.1f}" cy="{row_cy:.1f}" r="{_PIPE_ICON_R:.1f}" fill="{stroke}" '
            f'stroke="{theme.surface_color}" stroke-width="3" filter="url(#{_SHADOW_FILTER_ID})"/>'
        )
        if icon_svg:
            parts.append(icon_svg)
        else:
            parts.append(
                f'<text x="{icon_cx:.1f}" y="{row_cy + 5.0:.1f}" font-size="14" font-weight="800" '
                f'fill="#ffffff" text-anchor="middle" font-family="{escape(theme.font_family)}">{index + 1}</text>'
            )

        text_top = row_cy - text_h / 2
        label_svg, label_h = _text(
            text_x, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
            color=stroke, font_family=theme.font_family, anchor="start",
        )
        parts.append(label_svg)
        if detail_lines:
            detail_svg, _ = _text(
                text_x, text_top + label_h + 6.0 + detail_size * 0.85, detail_lines, font_size=detail_size,
                weight=400, color=theme.muted_color, font_family=theme.font_family, anchor="start",
            )
            parts.append(detail_svg)
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        y += row_h + _PIPE_ROW_GAP

    return elements, (y - _PIPE_ROW_GAP - top)


_WHEEL_OUTER_R = 140.0
_WHEEL_INNER_R = 60.0
_WHEEL_ICON_R = 26.0
_WHEEL_CAPTION_GAP = 30.0
_WHEEL_LABEL_SIZE = 17.0
_WHEEL_DETAIL_SIZE = 15.0
_WHEEL_MIN_ROW_H = 64.0


def _layout_smart_art_wheel(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """A donut cut into one equal-width wedge per item (icon centred in its
    own wedge), with heading + paragraph captions in two independent
    vertical stacks either side (left for wedges whose own outer edge
    falls left of centre, right for the rest) joined by a fanned-out
    leader line - the real presentation-software "wheel"/pie-of-icons
    SmartArt look, visually distinct from every other smart_art style
    (see this kind's own style-rotation comment on `_smart_art_style`).

    The wedges are deliberately bare decoration (no `diagram-box` class -
    every wedge SHARES the wheel's own centre point by construction, the
    same reason `_layout_donut_segments`/`_layout_pie_wedge` need a
    kind-level `_OVERLAP_EXEMPT_KINDS` entry; `smart_art` isn't in that
    list, and adding it would blind the overlap check for this kind's 5
    other, genuinely non-overlapping styles). Each item's real hit-box is
    instead its own non-overlapping caption row within its own side's
    stack - the same "no exemption needed" technique `_layout_layered_
    rings`/`_layout_smart_art_cluster` already use."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    label_size = _scaled_font_size(_WHEEL_LABEL_SIZE)
    detail_size = _scaled_font_size(_WHEEL_DETAIL_SIZE)
    cx = CANVAS_WIDTH / 2
    caption_w = max(cx - _WHEEL_OUTER_R - MARGIN - _WHEEL_CAPTION_GAP, 140.0)
    # A small inset below the box's own full width - `_wrap`'s own width
    # estimate and app.services.diagram_render_qa's stricter post-render
    # one agree closely but not exactly, and this style's caption text
    # sits flush against its (QA-visible) box on BOTH sides (start-
    # anchored on the right, end-anchored on the left - see below), unlike
    # most other kinds' boxes, which already carry slack from their own
    # padding/leader-line gap. Confirmed real: without this, a line that
    # wraps right up to `caption_w` reported a few px of overflow. The
    # inset must exceed `BOX_PADDING - _TEXT_OVERFLOW_TOLERANCE` (12px) on
    # the "start"-anchored (right) side's own box-sizing convention - 10px
    # left up to ~2px of real, reproducible overflow on a maximally-tight
    # line (confirmed via a long unbroken word that fills the budget
    # almost exactly); 16px leaves a safety margin past that 12px floor.
    wrap_w = caption_w - 16.0
    palette = _cycling_palette(theme)
    sweep = 360.0 / count

    sides: list[str] = []
    item_ey: list[float] = []
    item_lines: list[tuple[list[str], list[str]]] = []
    item_text_h: list[float] = []
    for index, node in enumerate(nodes):
        mid_angle = index * sweep + sweep / 2
        ex, ey = _polar(0.0, 0.0, _WHEEL_OUTER_R, mid_angle)
        sides.append("right" if ex >= 0 else "left")
        item_ey.append(ey)
        label_lines = _wrap(node.label, font_size=label_size, width=wrap_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=wrap_w, max_lines=999)
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        item_lines.append((label_lines, detail_lines))
        item_text_h.append(text_h)

    row_h = max(_WHEEL_MIN_ROW_H, max(item_text_h, default=0.0) + 24.0)
    left_count = sides.count("left")
    right_count = sides.count("right")
    content_h = max(left_count * row_h, right_count * row_h, 2 * _WHEEL_OUTER_R)
    circle_cy = top + content_h / 2
    rows_top = {
        "left": top + (content_h - left_count * row_h) / 2,
        "right": top + (content_h - right_count * row_h) / 2,
    }
    # Each side's items must stack top-to-bottom in the SAME order their
    # wedges appear top-to-bottom on the circle - NOT in raw clockwise
    # wedge-index order. A side's wedges are rarely already in that order
    # (e.g. 6 equal wedges put indices 3/4/5 on the left running bottom,
    # middle, top), so stacking by index order fans each leader line out
    # to the WRONG row, forcing long diagonal lines that sweep straight
    # through one or more sibling rows' caption text - the real cause of
    # a leader line visibly crossing another item's text. Sorting each
    # side's own indices by their wedge's vertical position (`item_ey`,
    # ascending - smaller/more-negative is higher on the circle) before
    # assigning row numbers means row 0 is always the TOPMOST wedge on
    # that side, so every leader line fans out to its own row without
    # crossing a neighbour's.
    row_index_for: dict[int, int] = {}
    for side in ("left", "right"):
        side_indices = [i for i in range(count) if sides[i] == side]
        side_indices.sort(key=lambda i: item_ey[i])
        for row_index, node_index in enumerate(side_indices):
            row_index_for[node_index] = row_index

    elements: list[str] = []
    for index, node in enumerate(nodes):
        start, end = index * sweep, (index + 1) * sweep
        _pastel_fill, fill = _cycling_color(node, theme, index)
        path = _donut_wedge_path(cx, circle_cy, _WHEEL_INNER_R, _WHEEL_OUTER_R, start, end)
        elements.append(f'<path d="{path}" fill="{fill}" stroke="{theme.surface_color}" stroke-width="2"/>')
        mid_angle = start + sweep / 2
        icon_cx, icon_cy = _polar(cx, circle_cy, (_WHEEL_INNER_R + _WHEEL_OUTER_R) / 2, mid_angle)
        icon_svg = _draw_icon(node.icon, cx=icon_cx, cy=icon_cy, r=_WHEEL_ICON_R * 0.72, color="#ffffff")
        if icon_svg:
            elements.append(icon_svg)
        else:
            elements.append(
                f'<text x="{icon_cx:.1f}" y="{icon_cy + 7.0:.1f}" font-size="20" font-weight="800" '
                f'fill="#ffffff" text-anchor="middle" font-family="{escape(theme.font_family)}">{index + 1}</text>'
            )

        side = sides[index]
        row_index = row_index_for[index]
        row_y = rows_top[side] + row_index * row_h
        row_cy = row_y + row_h / 2
        label_lines, detail_lines = item_lines[index]
        own_text_h = item_text_h[index]
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}"
        parts = [f"<title>{escape(tooltip)}</title>"]
        if side == "left":
            caption_x_end = cx - _WHEEL_OUTER_R - _WHEEL_CAPTION_GAP
            caption_x_start = caption_x_end - caption_w
            anchor = "end"
            text_x = caption_x_end
        else:
            caption_x_start = cx + _WHEEL_OUTER_R + _WHEEL_CAPTION_GAP
            anchor = "start"
            text_x = caption_x_start
        # app.services.diagram_render_qa.text_overflow_issues' own right-
        # edge check subtracts a fixed BOX_PADDING from the hit-box's right
        # edge before comparing - correct for "start"-anchored text (which
        # DOES sit that far in from its box's own right edge, see
        # `_node_block`), but an "end"-anchored caption (this kind's own
        # left-side stack) is drawn flush against the box's right edge by
        # design, with no such margin - without widening the box past the
        # true text edge by that same BOX_PADDING, end-anchored text always
        # reports a false "12px past its right edge", regardless of its
        # real (safely-wrapped) width.
        box_right = caption_x_end + BOX_PADDING if side == "left" else caption_x_start + caption_w
        parts.append(
            f'<rect class="diagram-box" x="{caption_x_start:.1f}" y="{row_y + 1.0:.1f}" width="{box_right - caption_x_start:.1f}" '
            f'height="{row_h - 2.0:.1f}" fill="{theme.surface_color}" opacity="0"/>'
        )
        edge_x, edge_y = _polar(cx, circle_cy, _WHEEL_OUTER_R + 2.0, mid_angle)
        leader_x = caption_x_end if side == "left" else caption_x_start
        parts.append(
            f'<line class="diagram-icon" x1="{edge_x:.1f}" y1="{edge_y:.1f}" x2="{leader_x:.1f}" y2="{row_cy:.1f}" '
            f'stroke="{fill}" stroke-width="1.5"/>'
        )
        text_top = row_cy - own_text_h / 2
        label_svg, label_h = _text(
            text_x, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
            color=fill, font_family=theme.font_family, anchor=anchor,
        )
        parts.append(label_svg)
        if detail_lines:
            detail_svg, _ = _text(
                text_x, text_top + label_h + 6.0 + detail_size * 0.85, detail_lines, font_size=detail_size,
                weight=400, color=theme.muted_color, font_family=theme.font_family, anchor=anchor,
            )
            parts.append(detail_svg)
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')

    return elements, content_h


_PINWHEEL_HUB_R = 64.0
_PINWHEEL_OUTER_R = 128.0
_PINWHEEL_TIP_R = 172.0
_PINWHEEL_TIP_FRACTION = 0.62
_PINWHEEL_CAPTION_GAP = 30.0
_PINWHEEL_LABEL_SIZE = 17.0
_PINWHEEL_DETAIL_SIZE = 15.0
_PINWHEEL_MIN_ROW_H = 64.0
_PINWHEEL_BADGE_R = 20.0
# Real, confirmed bug fix (see the leader-line comment below) - clears a
# full glyph's worth of whitespace between the line's landing point and
# the text's own edge, comfortably more than the 1.5px stroke's own
# half-width could ever visually touch.
_PINWHEEL_LEADER_GAP = 6.0


def _pinwheel_wedge_path(cx: float, cy: float, hub_r: float, outer_r: float, tip_r: float, start_deg: float, end_deg: float) -> str:
    """One pinwheel "blade": a plain radial band from `hub_r` to `outer_r`
    across the wedge's full angular width, PLUS a single pointed tip
    reaching out to `tip_r`, skewed toward the end of the sweep (see
    `_PINWHEEL_TIP_FRACTION`) so it reads as pointing in the rotational
    direction - the real "big chevron/arrow wedge" pinwheel SmartArt look,
    visually distinct from `_layout_smart_art_wheel`'s own flat donut
    wedges. Each wedge's straight start-side radial edge is, by
    construction, the exact same segment as the PREVIOUS wedge's end-side
    radial edge (both run from `_polar(hub_r, start_deg)` to
    `_polar(outer_r, start_deg)` for a shared boundary angle) - adjoining
    blades tile with zero gap and zero overlap, the same reasoning
    `_donut_wedge_path`'s own inner/outer arc pair already relies on."""
    sweep = end_deg - start_deg
    large_arc = 1 if abs(sweep) > 180 else 0
    tip_deg = start_deg + sweep * _PINWHEEL_TIP_FRACTION
    start_outer = _polar(cx, cy, outer_r, start_deg)
    tip = _polar(cx, cy, tip_r, tip_deg)
    end_outer = _polar(cx, cy, outer_r, end_deg)
    end_inner = _polar(cx, cy, hub_r, end_deg)
    start_inner = _polar(cx, cy, hub_r, start_deg)
    return (
        f"M{start_outer[0]:.2f},{start_outer[1]:.2f} "
        f"L{tip[0]:.2f},{tip[1]:.2f} "
        f"L{end_outer[0]:.2f},{end_outer[1]:.2f} "
        f"L{end_inner[0]:.2f},{end_inner[1]:.2f} "
        f"A{hub_r:.2f},{hub_r:.2f} 0 {large_arc} 0 {start_inner[0]:.2f},{start_inner[1]:.2f} Z"
    )


def _layout_smart_art_pinwheel(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """A hub circle ("N STEPS") surrounded by one bold, pointed pinwheel
    "blade" per item (see `_pinwheel_wedge_path`), numbered near its own
    outward tip, with heading + paragraph captions in two independent
    vertical stacks either side (left for blades whose own tip falls left
    of centre, right for the rest) joined by a fanned-out leader line -
    the real presentation-software "pinwheel"/segmented-arrow-circle
    SmartArt look, visually distinct from every other smart_art style (see
    this kind's own style-rotation comment on `_smart_art_style`). Built
    on the exact same proven-safe caption/leader-line architecture
    `_layout_smart_art_wheel` already uses (including sorting each side's
    rows by real vertical position, not raw wedge-index order - see that
    function's own docstring for the leader-line-crossing bug that
    ordering fixes), swapping only the wedge shape and its colour
    treatment (bold/saturated, not pastel) for a genuinely different look.

    The blades are deliberately bare decoration (no `diagram-box` class -
    every blade SHARES the pinwheel's own centre point by construction,
    the same reason `_layout_smart_art_wheel`'s own wedges need this).
    Each item's real hit-box is instead its own non-overlapping caption
    row within its own side's stack."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    label_size = _scaled_font_size(_PINWHEEL_LABEL_SIZE)
    detail_size = _scaled_font_size(_PINWHEEL_DETAIL_SIZE)
    cx = CANVAS_WIDTH / 2
    caption_w = max(cx - _PINWHEEL_TIP_R - MARGIN - _PINWHEEL_CAPTION_GAP, 140.0)
    wrap_w = caption_w - 16.0
    sweep = 360.0 / count

    sides: list[str] = []
    tip_point: list[tuple[float, float]] = []
    item_lines: list[tuple[list[str], list[str]]] = []
    item_text_h: list[float] = []
    for index, node in enumerate(nodes):
        start = index * sweep
        tip_deg = start + sweep * _PINWHEEL_TIP_FRACTION
        tx, ty = _polar(0.0, 0.0, _PINWHEEL_TIP_R, tip_deg)
        tip_point.append((tx, ty))
        sides.append("right" if tx >= 0 else "left")
        label_lines = _wrap(node.label, font_size=label_size, width=wrap_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=wrap_w, max_lines=999)
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        item_lines.append((label_lines, detail_lines))
        item_text_h.append(text_h)

    row_h = max(_PINWHEEL_MIN_ROW_H, max(item_text_h, default=0.0) + 24.0)
    left_count = sides.count("left")
    right_count = sides.count("right")
    content_h = max(left_count * row_h, right_count * row_h, 2 * _PINWHEEL_TIP_R)
    circle_cy = top + content_h / 2
    rows_top = {
        "left": top + (content_h - left_count * row_h) / 2,
        "right": top + (content_h - right_count * row_h) / 2,
    }
    # Same "sort by real vertical position, not raw index" fix `_layout_
    # smart_art_wheel`'s own docstring documents - required here for the
    # identical reason.
    row_index_for: dict[int, int] = {}
    for side in ("left", "right"):
        side_indices = [i for i in range(count) if sides[i] == side]
        side_indices.sort(key=lambda i: tip_point[i][1])
        for row_index, node_index in enumerate(side_indices):
            row_index_for[node_index] = row_index

    elements: list[str] = []
    for index, node in enumerate(nodes):
        start, end = index * sweep, (index + 1) * sweep
        fill, stroke = _cycling_color_bold(node, theme, index)
        path = _pinwheel_wedge_path(cx, circle_cy, _PINWHEEL_HUB_R, _PINWHEEL_OUTER_R, _PINWHEEL_TIP_R, start, end)
        elements.append(f'<path d="{path}" fill="{fill}" stroke="{theme.surface_color}" stroke-width="2"/>')

        tip_deg = start + sweep * _PINWHEEL_TIP_FRACTION
        badge_radius = (_PINWHEEL_OUTER_R + _PINWHEEL_TIP_R) / 2
        badge_cx, badge_cy = _polar(cx, circle_cy, badge_radius, tip_deg)
        icon_svg = _draw_icon(node.icon, cx=badge_cx, cy=badge_cy, r=_PINWHEEL_BADGE_R * 0.72, color="#ffffff")
        if icon_svg:
            elements.append(icon_svg)
        else:
            elements.append(
                f'<text x="{badge_cx:.1f}" y="{badge_cy + 7.0:.1f}" font-size="20" font-weight="800" '
                f'fill="#ffffff" text-anchor="middle" font-family="{escape(theme.font_family)}">{index + 1}</text>'
            )

        side = sides[index]
        row_index = row_index_for[index]
        row_y = rows_top[side] + row_index * row_h
        row_cy = row_y + row_h / 2
        label_lines, detail_lines = item_lines[index]
        own_text_h = item_text_h[index]
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}"
        parts = [f"<title>{escape(tooltip)}</title>"]
        if side == "left":
            caption_x_end = cx - _PINWHEEL_TIP_R - _PINWHEEL_CAPTION_GAP
            caption_x_start = caption_x_end - caption_w
            anchor = "end"
            text_x = caption_x_end
        else:
            caption_x_start = cx + _PINWHEEL_TIP_R + _PINWHEEL_CAPTION_GAP
            anchor = "start"
            text_x = caption_x_start
        # Same right-edge box-widening fix `_layout_smart_art_wheel`'s own
        # docstring explains in full, required for the identical reason
        # (an "end"-anchored caption sits flush against its box's right
        # edge, with no BOX_PADDING margin, unlike "start"-anchored text).
        box_right = caption_x_end + BOX_PADDING if side == "left" else caption_x_start + caption_w
        parts.append(
            f'<rect class="diagram-box" x="{caption_x_start:.1f}" y="{row_y + 1.0:.1f}" width="{box_right - caption_x_start:.1f}" '
            f'height="{row_h - 2.0:.1f}" fill="{theme.surface_color}" opacity="0"/>'
        )
        tip_x, tip_y = tip_point[index]
        edge_x, edge_y = tip_x + cx, tip_y + circle_cy
        # Real, confirmed UI/UX bug: landing the line EXACTLY on the
        # text's own edge (text_x - the same x an "end"-anchored line's
        # last tspan, or a "start"-anchored one's first tspan, is pinned
        # to by construction) leaves no visual gap at all - the stroke's
        # own half-width then sits directly on top of the nearest glyph
        # (the right side's last "t" in "about", the left... sorry, THIS
        # style is right/left-reversed from `_layout_smart_art_wheel`
        # only in which side gets which anchor, not in this bug), reading
        # as the line stabbing into the word rather than pointing at it.
        # Pulling the landing point back toward the wedge (away from the
        # text) by a small, deliberate gap - PLUS a small filled dot right
        # at that point, the same "clear connector anchor" convention real
        # infographic leader lines use - fixes both the overlap and the
        # ambiguous bare line-end look in one change.
        leader_x = (
            caption_x_end + _PINWHEEL_LEADER_GAP if side == "left" else caption_x_start - _PINWHEEL_LEADER_GAP
        )
        parts.append(
            f'<line class="diagram-icon" x1="{edge_x:.1f}" y1="{edge_y:.1f}" x2="{leader_x:.1f}" y2="{row_cy:.1f}" '
            f'stroke="{stroke}" stroke-width="1.5"/>'
        )
        parts.append(f'<circle class="diagram-icon" cx="{leader_x:.1f}" cy="{row_cy:.1f}" r="3" fill="{stroke}"/>')
        text_top = row_cy - own_text_h / 2
        label_svg, label_h = _text(
            text_x, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
            color=stroke, font_family=theme.font_family, anchor=anchor,
        )
        parts.append(label_svg)
        if detail_lines:
            detail_svg, _ = _text(
                text_x, text_top + label_h + 6.0 + detail_size * 0.85, detail_lines, font_size=detail_size,
                weight=400, color=theme.muted_color, font_family=theme.font_family, anchor=anchor,
            )
            parts.append(detail_svg)
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')

    hub_lines = [f"{count}", "STEPS"]
    hub_svg = (
        f'<circle cx="{cx:.1f}" cy="{circle_cy:.1f}" r="{_PINWHEEL_HUB_R:.1f}" fill="{theme.text_color}" '
        f'filter="url(#{_SHADOW_FILTER_ID})"/>'
    )
    hub_text, _ = _text(
        cx, circle_cy - 4.0, hub_lines[:1], font_size=26.0, weight=800,
        color="#ffffff", font_family=theme.font_family,
    )
    hub_sub, _ = _text(
        cx, circle_cy + 22.0, hub_lines[1:], font_size=13.0, weight=700,
        color="#ffffff", font_family=theme.font_family,
    )
    elements.append(hub_svg)
    elements.append(hub_text)
    elements.append(hub_sub)

    return elements, content_h


_ARROW_WHEEL_HUB_R = 100.0
_ARROW_WHEEL_OUTER_R = 425.0  # canvas-constrained: CANVAS_WIDTH/2 - a hair of margin
_ARROW_WHEEL_LABEL_SIZE = 20.0
_ARROW_WHEEL_DETAIL_SIZE = 15.5
_ARROW_WHEEL_ICON_R = 19.0
_ARROW_WHEEL_BADGE_R = 22.0  # white backing circle behind the number
# Fraction of (hub_r -> outer_r) span at which each element sits, outward
# to inward: number near the rim, icon in the middle, text innermost -
# verified numerically (not guessed) against every PAIR of neighbouring
# rows (number-vs-icon, icon-vs-text) using the real box half-extents
# below, plus the text zone's own nearest-CORNER distance to the hub -
# all at the worst-case blade angle and every node count this style
# supports (4-6), not only the blades that happen to point straight up.
# These fractions (and the shrunk `hub_r`) were deliberately re-tuned
# from an earlier, more compact version - a real, confirmed complaint:
# that version's label/detail font had to be read through a tiny text
# zone too short to hold even one full line at a genuinely legible size,
# so `_fit_boxed_text`'s own shrink loop kept forcing it back down
# regardless of the base font size requested. `outer_r` is itself capped
# by `CANVAS_WIDTH` (the wheel is centred on the canvas, so it can only
# grow to `CANVAS_WIDTH / 2` before `validate_rendered_svg` flags it as
# drawn outside the page) - a SMALLER hub, not a bigger canvas, is what
# actually buys the taller text zone a legible font needs here.
_ARROW_WHEEL_NUMBER_FRAC = 0.94
_ARROW_WHEEL_ICON_FRAC = 0.73
_ARROW_WHEEL_TEXT_FRAC = 0.34
# The combined label+detail zone's fixed half-width/half-height. FIXED,
# not content-dependent - real, confirmed bug fixed during development:
# the first two versions of this style sized the text zone from a GUESS
# at how many lines label/detail would wrap to, which (a) silently broke
# the moment real content wrapped to more lines than guessed - exactly
# the generic-model-content case QA can't rule out - and (b) could only
# be checked against the hub/icon clearance by re-guessing that same
# content shape again. A fixed, generously-sized zone paired with
# `_fit_boxed_text`'s own shrink-to-fit guarantee (it *shrinks the font*,
# never grows past the box) means the clearance math only ever has to
# reason about one known box size, true for ANY label/detail length -
# sized to hold two lines of `_ARROW_WHEEL_LABEL_SIZE`/`_DETAIL_SIZE`
# text at (or within a point or two of) its full declared size for
# ordinary content; the shrink loop still only ever engages further as a
# safety net for unusually long text, never as the normal path.
_ARROW_WHEEL_TEXT_HALF_W = 80.0
# Real, confirmed quality bug: 60.0 reserved only a 50px-tall detail box,
# which truncated an entirely ordinary one-sentence detail to "…". Raising
# this is bounded by a DIFFERENT, tighter constraint than how much radial
# room a wedge has, though: this file's own TestSmartArtArrowWheelStyle
# geometry test checks the icon/text (dx, dy) box-overlap directly, and at
# a DIAGONAL wedge angle (worst case: count=4's wedges, each centred at
# exactly 45 deg) the icon and text centres' real x/y separation shrinks to
# only ~0.71x their straight-line radial distance on EACH axis - the global
# minimum over all angles. That diagonal case cannot tolerate this constant
# going above ~70 before it starts to overlap the icon; 69 keeps a small,
# deliberate margin below that ceiling (re-verified by that same test, not
# just computed here). Paired with `label_h`'s own new, smaller fixed
# height below (freeing real room for `detail` instead of over-reserving
# for a label that's always short), this comfortably fits 3 full lines of
# an ordinary one-sentence detail at this kind's own 13.75 floor -
# verified by direct render, not just computed.
_ARROW_WHEEL_TEXT_HALF_H = 69.0


def _layout_smart_art_arrow_wheel(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """A ring of clean, smooth-edged pie-slice wedges (`_donut_wedge_path`
    with `r_inner=hub_r` - the same primitive donut_segments/pie_wedge
    already use) around a hub circle ("N STEPS"), but with each item's
    number, icon AND label/detail text drawn self-contained INSIDE its
    own wedge - no external caption column at all, unlike `pinwheel`/
    `wheel`, so this style's own canvas stays a FIXED width regardless of
    node count. A real, confirmed distinct-design request (a specific
    reference image of a "big numbered pie-wheel with the copy baked into
    each coloured slice" look - a common presentation-software "circular
    process with icons" SmartArt). An earlier version used a pointed
    arrow-"blade" shape (`_pinwheel_wedge_path`) instead of a plain pie
    slice - a real, confirmed complaint: the blade's spiky tip and narrow
    waist made the wheel's own outline look wrong, on top of leaving far
    less usable room near the rim than a slice that simply widens all the
    way out to `outer_r`.

    Every element inside a wedge is anchored along its own RADIAL
    centreline at the wedge's own MID-angle (never a fixed screen-space
    (dx, dy) offset - a wedge can sit at ANY rotation around the ring, so
    an offset meant to read as "icon above the text" only actually points
    away from the hub for the one wedge pointing straight up; at any
    other angle it would walk the icon sideways out of its own wedge into
    a neighbour's). Stacking along the radius instead (number outward,
    then icon, then the combined text zone innermost - see
    `_ARROW_WHEEL_*_FRAC`) keeps every wedge's own trio correctly
    "outward of the hub, inward of the rim" regardless of which way that
    wedge points.

    The text zone's own half-width is capped to a small ABSOLUTE pixel
    value (`_ARROW_WHEEL_TEXT_HALF_W`), not the wedge's own (much wider)
    chord at that radius - a real, confirmed bug: a width that grows with
    the wedge's chord also grows the text box's reach toward the icon
    sitting directly above it along the SAME radial line, so widening the
    wheel to fit bigger text only ever made that collision worse, never
    better. A small, fixed width leaves comfortable clearance against the
    icon at every node count without needing an ever-bigger wheel, while
    still safely inside the wedge's own (far wider) true edges."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    label_size = _scaled_font_size(_ARROW_WHEEL_LABEL_SIZE)
    detail_size = _scaled_font_size(_ARROW_WHEEL_DETAIL_SIZE)
    cx = CANVAS_WIDTH / 2
    cy = top + _ARROW_WHEEL_OUTER_R + 30.0
    sweep = 360.0 / count
    span = _ARROW_WHEEL_OUTER_R - _ARROW_WHEEL_HUB_R
    half_sweep = math.radians(min(sweep, 170.0) / 2)
    text_r = _ARROW_WHEEL_HUB_R + span * _ARROW_WHEEL_TEXT_FRAC
    chord_half_w = text_r * math.sin(half_sweep) * 0.92
    safe_text_w = 2 * min(_ARROW_WHEEL_TEXT_HALF_W, chord_half_w)
    elements: list[str] = []

    for index, node in enumerate(nodes):
        start, end = index * sweep, (index + 1) * sweep
        mid_deg = start + sweep / 2
        fill, stroke = _cycling_color_bold(node, theme, index)
        label_color, detail_color = _readable_text_colors(fill, theme)
        path = _donut_wedge_path(cx, cy, _ARROW_WHEEL_HUB_R, _ARROW_WHEEL_OUTER_R, start, end)
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        title_tag = f"<title>{escape(tooltip)}</title>" if tooltip else ""
        # Bare decoration, no `diagram-box` class - every wedge SHARES the
        # wheel's own centre point by construction (same reason
        # `_layout_smart_art_pinwheel`/`_layout_smart_art_wheel` leave
        # their own wedges unclassed), so the overlap-geometry scan never
        # false-positives on wedges that legitimately meet at the hub.
        # Each item's real hit-box is its own icon/label/detail group
        # below instead.
        parts = [title_tag, f'<path d="{path}" fill="{fill}" stroke="{theme.surface_color}" stroke-width="2"/>']

        number_r = _ARROW_WHEEL_HUB_R + span * _ARROW_WHEEL_NUMBER_FRAC
        icon_r = _ARROW_WHEEL_HUB_R + span * _ARROW_WHEEL_ICON_FRAC
        number_x, number_y = _polar(cx, cy, number_r, mid_deg)
        icon_x, icon_y = _polar(cx, cy, icon_r, mid_deg)
        text_x, text_y = _polar(cx, cy, text_r, mid_deg)

        parts.append(
            f'<circle cx="{number_x:.1f}" cy="{number_y:.1f}" r="{_ARROW_WHEEL_BADGE_R:.1f}" '
            f'fill="{theme.surface_color}"/>'
        )
        parts.append(
            f'<text x="{number_x:.1f}" y="{number_y + 9.0:.1f}" font-size="26" font-weight="800" '
            f'fill="{stroke}" text-anchor="middle" '
            f'font-family="{escape(theme.font_family)}">{index + 1:02d}</text>'
        )
        icon_svg = _draw_icon(node.icon, cx=icon_x, cy=icon_y, r=_ARROW_WHEEL_ICON_R, color=label_color)
        if icon_svg:
            parts.append(icon_svg)

        # Label and detail share ONE fixed-size zone, split into two
        # fixed-height sub-boxes stacked back to back with a small fixed
        # gap - never by guessing either one's real line count. Each
        # sub-box goes through `_fit_boxed_text`, which only ever shrinks
        # its own font to stay inside the height it's given, so the two
        # boxes can never grow into each other or past the zone's own
        # already-verified-safe total half-height, no matter how long the
        # model-generated label/detail text actually is.
        has_detail = bool(node.detail.strip())
        zone_top = text_y - _ARROW_WHEEL_TEXT_HALF_H
        # Real, confirmed quality bug: a flat 64 here reserved far more
        # than a label (always short, 2-6 words per the brief) ever
        # genuinely needs, starving the detail box below it and truncating
        # an entirely ordinary one-sentence detail to "…". Measuring the
        # label's REAL wrapped line count first (same "measure, don't
        # guess" rule `_layout_process_step_cards`'s own `card_text_h`
        # already follows) lets the common one-line label (most labels,
        # being short) give even more of this zone to `detail` than a
        # flat worst-case reservation could - 40 still comfortably fits one
        # line at full size, 50 a 2-line label down to this kind's own
        # 13.75 floor (`_fit_boxed_text` only ever shrinks as far as the
        # label actually needs).
        label_needs_two_lines = (
            has_detail
            and len(_wrap(node.label, font_size=label_size, width=safe_text_w, max_lines=1000, bold=True)) > 1
        )
        label_h = (
            (50.0 if label_needs_two_lines else 40.0) if has_detail else _ARROW_WHEEL_TEXT_HALF_H * 2
        )
        # A higher floor than most boxed-text calls in this module use -
        # real, confirmed complaint: the default 9.5-11px floor let long,
        # ordinary-length detail sentences shrink to a genuinely hard-to-
        # read size before `_fit_boxed_text` ever reached for its own
        # last-resort ellipsis. A readable ~13px line that trails off with
        # "…" reads better than a complete sentence nobody can read - the
        # same trade-off QA's own readability floor already enforces for
        # every OTHER diagram kind's body text. 13.75, not 13.0 - the
        # shrink loop steps down in fixed 0.75px increments and can
        # overshoot `min_size` by just under one full step before it
        # stops, so asking for exactly 13.0 could still land as low as
        # ~12.25px; 13.75 keeps the TRUE rendered floor at >= 13px.
        label_svg = _fit_boxed_text(
            text_x, zone_top + label_h / 2, node.label, width=safe_text_w, height=label_h,
            color=label_color, theme=theme, base_size=label_size, min_size=13.75, weight=700,
        )
        parts.append(label_svg)
        if has_detail:
            detail_top = zone_top + label_h + 6.0
            detail_h = (zone_top + _ARROW_WHEEL_TEXT_HALF_H * 2) - detail_top
            parts.append(
                _fit_boxed_text(
                    text_x, detail_top + detail_h / 2, node.detail, width=safe_text_w, height=detail_h,
                    color=detail_color, theme=theme, base_size=detail_size, min_size=13.75, weight=500,
                )
            )
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')

    hub_lines = [f"{count}", "STEPS"]
    hub_svg = (
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{_ARROW_WHEEL_HUB_R:.1f}" fill="{theme.surface_color}" '
        f'stroke="{theme.border_color}" stroke-width="2" filter="url(#{_SHADOW_FILTER_ID})"/>'
    )
    hub_text, _ = _text(
        cx, cy - 6.0, hub_lines[:1], font_size=32.0, weight=800,
        color=theme.text_color, font_family=theme.font_family,
    )
    hub_sub, _ = _text(
        cx, cy + 24.0, hub_lines[1:], font_size=15.0, weight=700,
        color=theme.muted_color, font_family=theme.font_family,
    )
    elements.append(hub_svg)
    elements.append(hub_text)
    elements.append(hub_sub)

    content_h = 2 * _ARROW_WHEEL_OUTER_R + 60.0
    return elements, content_h


_FAN_WHEEL_HUB_R = 90.0
_FAN_WHEEL_OUTER_R = 370.0  # the wide, full-sweep band's own outer edge - everything beyond this is the pointed tip alone
_FAN_WHEEL_TIP_R = 425.0  # canvas-constrained like `_ARROW_WHEEL_OUTER_R` - CANVAS_WIDTH/2 less a hair of margin
_FAN_WHEEL_TIP_FRACTION = 0.60  # same convention as `_PINWHEEL_TIP_FRACTION`: skews the point toward the sweep's end so it reads as pointing in the rotational direction
_FAN_WHEEL_LABEL_SIZE = 20.0
_FAN_WHEEL_DETAIL_SIZE = 15.5
_FAN_WHEEL_ICON_R = 19.0
_FAN_WHEEL_BADGE_R = 23.0
# `_FAN_WHEEL_TEXT_HALF_W`/`_HALF_H` match `_ARROW_WHEEL_TEXT_HALF_W`/
# `_HALF_H` exactly (both kinds' text zones hold the same label+detail
# shape, so there's no reason for one to be stingier than the other) - only
# the FRACTIONS differ, re-derived for this style's own, SMALLER content
# band (`hub_r` to `outer_r` only; everything beyond `outer_r` is the
# narrow pointed tip, unusable for text - exactly the "spiky tip, narrow
# waist" problem `arrow_wheel`'s own docstring already rejected). Verified
# by direct render + Playwright screenshot at n=4 - the worst case: a 90-
# degree sweep centres the label/icon/hub triple on an exact 45-degree
# diagonal, where a box's CORNER, not its flat edge, is what actually
# comes closest to a neighbouring circle. An earlier, smaller text zone
# (66/54) cleared the hub here but was too cramped to hold even this
# kind's own ordinary one-line "short supporting phrase" detail without
# truncating - these fractions push both zones further from `hub_r`
# instead of shrinking the box arrow_wheel's own content already needs.
_FAN_WHEEL_ICON_FRAC = 0.87
_FAN_WHEEL_TEXT_FRAC = 0.42
_FAN_WHEEL_TEXT_HALF_W = 80.0
_FAN_WHEEL_TEXT_HALF_H = 69.0


def _layout_smart_art_fan_wheel(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """A ring of bold, pointed pinwheel "blade" wedges (`_pinwheel_wedge_
    path` - the exact same curved-chevron shape `pinwheel` already draws),
    but with each item's number, icon AND label/detail baked in SELF-
    CONTAINED inside its own blade - no external caption column or leader
    line at all, unlike `pinwheel`. A real, confirmed distinct-design
    request (a specific reference image of exactly this look: a four-blade
    teal/purple/magenta/blue pinwheel, a number badge riding each blade's
    own pointed tip, an icon inside the blade body, plain white hub reading
    "N STEPS").

    `_layout_smart_art_arrow_wheel`'s own docstring explains why THAT style
    deliberately uses a flat pie slice instead of this pointed blade: a
    previous attempt put the number/icon/text trio inside the blade's own
    narrow pointed tip, where the shrinking width left far too little room.
    This style sidesteps that exact problem instead of repeating it: icon
    and text sit in the WIDE band between `_FAN_WHEEL_HUB_R` and
    `_FAN_WHEEL_OUTER_R`, which spans the wedge's FULL sweep angle (`_
    pinwheel_wedge_path` only narrows to a point OUTSIDE `outer_r`) - so
    that zone gets exactly the same full-width chord room `arrow_wheel`'s
    own text zone does. Only the number badge - a small, fixed-radius
    circle floating on top of the artwork, not text that needs to fit
    inside the blade's own true edges - sits out in the pointed-tip region,
    at the tip's own skewed angle (`_FAN_WHEEL_TIP_FRACTION`), exactly
    where `pinwheel`'s own badge already floats between its `outer_r` and
    `tip_r`."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    label_size = _scaled_font_size(_FAN_WHEEL_LABEL_SIZE)
    detail_size = _scaled_font_size(_FAN_WHEEL_DETAIL_SIZE)
    cx = CANVAS_WIDTH / 2
    cy = top + _FAN_WHEEL_TIP_R + 30.0
    sweep = 360.0 / count
    span = _FAN_WHEEL_OUTER_R - _FAN_WHEEL_HUB_R
    half_sweep = math.radians(min(sweep, 170.0) / 2)
    text_r = _FAN_WHEEL_HUB_R + span * _FAN_WHEEL_TEXT_FRAC
    chord_half_w = text_r * math.sin(half_sweep) * 0.92
    safe_text_w = 2 * min(_FAN_WHEEL_TEXT_HALF_W, chord_half_w)
    elements: list[str] = []

    for index, node in enumerate(nodes):
        start, end = index * sweep, (index + 1) * sweep
        mid_deg = start + sweep / 2
        tip_deg = start + sweep * _FAN_WHEEL_TIP_FRACTION
        fill, stroke = _cycling_color_bold(node, theme, index)
        label_color, detail_color = _readable_text_colors(fill, theme)
        path = _pinwheel_wedge_path(cx, cy, _FAN_WHEEL_HUB_R, _FAN_WHEEL_OUTER_R, _FAN_WHEEL_TIP_R, start, end)
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        title_tag = f"<title>{escape(tooltip)}</title>" if tooltip else ""
        # Bare decoration, no `diagram-box` class - same reasoning as
        # `arrow_wheel`'s own wedges (every blade shares the wheel's own
        # centre point by construction): the real hit-box is the icon/
        # label/detail group below instead.
        parts = [title_tag, f'<path d="{path}" fill="{fill}" stroke="{theme.surface_color}" stroke-width="2"/>']

        badge_r = (_FAN_WHEEL_OUTER_R + _FAN_WHEEL_TIP_R) / 2
        icon_r = _FAN_WHEEL_HUB_R + span * _FAN_WHEEL_ICON_FRAC
        badge_x, badge_y = _polar(cx, cy, badge_r, tip_deg)
        icon_x, icon_y = _polar(cx, cy, icon_r, mid_deg)
        text_x, text_y = _polar(cx, cy, text_r, mid_deg)

        parts.append(
            f'<circle cx="{badge_x:.1f}" cy="{badge_y:.1f}" r="{_FAN_WHEEL_BADGE_R:.1f}" '
            f'fill="{theme.surface_color}"/>'
        )
        parts.append(
            f'<text x="{badge_x:.1f}" y="{badge_y + 9.0:.1f}" font-size="26" font-weight="800" '
            f'fill="{stroke}" text-anchor="middle" '
            f'font-family="{escape(theme.font_family)}">{index + 1:02d}</text>'
        )
        icon_svg = _draw_icon(node.icon, cx=icon_x, cy=icon_y, r=_FAN_WHEEL_ICON_R, color=label_color)
        if icon_svg:
            parts.append(icon_svg)

        has_detail = bool(node.detail.strip())
        zone_top = text_y - _FAN_WHEEL_TEXT_HALF_H
        label_needs_two_lines = (
            has_detail
            and len(_wrap(node.label, font_size=label_size, width=safe_text_w, max_lines=1000, bold=True)) > 1
        )
        label_h = (
            (50.0 if label_needs_two_lines else 40.0) if has_detail else _FAN_WHEEL_TEXT_HALF_H * 2
        )
        label_svg = _fit_boxed_text(
            text_x, zone_top + label_h / 2, node.label, width=safe_text_w, height=label_h,
            color=label_color, theme=theme, base_size=label_size, min_size=13.75, weight=700,
        )
        parts.append(label_svg)
        if has_detail:
            detail_top = zone_top + label_h + 6.0
            detail_h = (zone_top + _FAN_WHEEL_TEXT_HALF_H * 2) - detail_top
            parts.append(
                _fit_boxed_text(
                    text_x, detail_top + detail_h / 2, node.detail, width=safe_text_w, height=detail_h,
                    color=detail_color, theme=theme, base_size=detail_size, min_size=13.75, weight=500,
                )
            )
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')

    hub_lines = [f"{count}", "STEPS"]
    hub_svg = (
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{_FAN_WHEEL_HUB_R:.1f}" fill="{theme.surface_color}" '
        f'stroke="{theme.border_color}" stroke-width="2" filter="url(#{_SHADOW_FILTER_ID})"/>'
    )
    hub_text, _ = _text(
        cx, cy - 6.0, hub_lines[:1], font_size=32.0, weight=800,
        color=theme.text_color, font_family=theme.font_family,
    )
    hub_sub, _ = _text(
        cx, cy + 24.0, hub_lines[1:], font_size=15.0, weight=700,
        color=theme.muted_color, font_family=theme.font_family,
    )
    elements.append(hub_svg)
    elements.append(hub_text)
    elements.append(hub_sub)

    content_h = 2 * _FAN_WHEEL_TIP_R + 60.0
    return elements, content_h


_SEGMENT_WHEEL_HUB_R = 90.0
_SEGMENT_WHEEL_OUTER_R = 425.0
_SEGMENT_WHEEL_LABEL_SIZE = 20.0
_SEGMENT_WHEEL_DETAIL_SIZE = 15.5
_SEGMENT_WHEEL_ICON_R = 21.0
_SEGMENT_WHEEL_ICON_FRAC = 0.82
_SEGMENT_WHEEL_TEXT_FRAC = 0.40
_SEGMENT_WHEEL_TEXT_HALF_W = 86.0
_SEGMENT_WHEEL_TEXT_HALF_H = 72.0


def _layout_smart_art_segment_wheel(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """A real, confirmed distinct-design request (a specific reference
    image of a plain, UNNUMBERED "honeycomb" category wheel: solid-colour
    pie wedges meeting a quiet plain hub, each wedge carrying only an icon
    and its label/detail - no per-item step number anywhere). Reuses
    `arrow_wheel`'s own already-verified wedge/measure-first-text geometry
    (`_donut_wedge_path`, the same "stack along the wedge's own radial
    centreline" placement, the same label/detail two-box `_fit_boxed_text`
    split) almost exactly - the ONE real difference is `arrow_wheel`'s own
    numbered badge circle is gone entirely (this style is for a set of
    CATEGORIES/CAPABILITIES with no inherent order, unlike arrow_wheel's
    numbered STEPS), freeing that radial band for a bigger icon and a
    taller text zone, and the hub stays a plain, unlabelled circle rather
    than carrying a count - the same "wheel"/"pinwheel" use case
    (`_smart_art_eligible_styles` groups all three for exactly that
    reason), just with the label/detail baked INSIDE each wedge instead of
    an external leader-line caption column."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    label_size = _scaled_font_size(_SEGMENT_WHEEL_LABEL_SIZE)
    detail_size = _scaled_font_size(_SEGMENT_WHEEL_DETAIL_SIZE)
    cx = CANVAS_WIDTH / 2
    cy = top + _SEGMENT_WHEEL_OUTER_R + 30.0
    sweep = 360.0 / count
    span = _SEGMENT_WHEEL_OUTER_R - _SEGMENT_WHEEL_HUB_R
    half_sweep = math.radians(min(sweep, 170.0) / 2)
    text_r = _SEGMENT_WHEEL_HUB_R + span * _SEGMENT_WHEEL_TEXT_FRAC
    chord_half_w = text_r * math.sin(half_sweep) * 0.92
    safe_text_w = 2 * min(_SEGMENT_WHEEL_TEXT_HALF_W, chord_half_w)
    elements: list[str] = []

    for index, node in enumerate(nodes):
        start, end = index * sweep, (index + 1) * sweep
        mid_deg = start + sweep / 2
        fill, stroke = _cycling_color_bold(node, theme, index)
        label_color, detail_color = _readable_text_colors(fill, theme)
        path = _donut_wedge_path(cx, cy, _SEGMENT_WHEEL_HUB_R, _SEGMENT_WHEEL_OUTER_R, start, end)
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        title_tag = f"<title>{escape(tooltip)}</title>" if tooltip else ""
        # Bare decoration, no `diagram-box` class - every wedge SHARES the
        # wheel's own centre point by construction (same reason
        # `arrow_wheel`/`pinwheel`/`wheel` leave their own wedges unclassed
        # too), so the overlap-geometry scan never false-positives on
        # wedges that legitimately meet at the hub. Each item's real
        # hit-box is its own icon/label/detail group below instead.
        parts = [title_tag, f'<path d="{path}" fill="{fill}" stroke="{theme.surface_color}" stroke-width="2"/>']

        icon_r = _SEGMENT_WHEEL_HUB_R + span * _SEGMENT_WHEEL_ICON_FRAC
        icon_x, icon_y = _polar(cx, cy, icon_r, mid_deg)
        text_x, text_y = _polar(cx, cy, text_r, mid_deg)

        icon_svg = _draw_icon(node.icon, cx=icon_x, cy=icon_y, r=_SEGMENT_WHEEL_ICON_R, color=label_color)
        if icon_svg:
            parts.append(icon_svg)

        has_detail = bool(node.detail.strip())
        zone_top = text_y - _SEGMENT_WHEEL_TEXT_HALF_H
        label_needs_two_lines = (
            has_detail
            and len(_wrap(node.label, font_size=label_size, width=safe_text_w, max_lines=1000, bold=True)) > 1
        )
        label_h = (
            (50.0 if label_needs_two_lines else 40.0) if has_detail else _SEGMENT_WHEEL_TEXT_HALF_H * 2
        )
        label_svg = _fit_boxed_text(
            text_x, zone_top + label_h / 2, node.label, width=safe_text_w, height=label_h,
            color=label_color, theme=theme, base_size=label_size, min_size=13.75, weight=700,
        )
        parts.append(label_svg)
        if has_detail:
            detail_top = zone_top + label_h + 6.0
            detail_h = (zone_top + _SEGMENT_WHEEL_TEXT_HALF_H * 2) - detail_top
            parts.append(
                _fit_boxed_text(
                    text_x, detail_top + detail_h / 2, node.detail, width=safe_text_w, height=detail_h,
                    color=detail_color, theme=theme, base_size=detail_size, min_size=13.75, weight=500,
                )
            )
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')

    elements.append(
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{_SEGMENT_WHEEL_HUB_R:.1f}" fill="{theme.surface_color}" '
        f'stroke="{theme.border_color}" stroke-width="2" filter="url(#{_SHADOW_FILTER_ID})"/>'
    )

    content_h = 2 * _SEGMENT_WHEEL_OUTER_R + 60.0
    return elements, content_h


_TARGET_BULLSEYE_R = 70.0
_TARGET_RING_STEP = 18.0
_TARGET_CAPTION_GAP = 50.0
_TARGET_PILL_GAP = 16.0
_TARGET_PILL_MIN_H = 64.0
_TARGET_PILL_PAD_X = 20.0
_TARGET_BADGE_R = 16.0
_TARGET_LABEL_SIZE = 17.0
_TARGET_DETAIL_SIZE = 15.0


def _layout_smart_art_target(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """A fixed-size decorative bullseye (concentric rings, its own radius
    independent of item count - unlike `_layout_layered_rings`' own
    per-item ring stack) on the left, with one solid-coloured numbered
    "pill" callout per item stacked in a column on the right, each joined
    to the bullseye by its own fanned leader line - the real
    presentation-software "target audience"/bullseye SmartArt look,
    visually distinct from every other smart_art style (see this kind's
    own style-rotation comment on `_smart_art_style`): `cluster`'s circles
    overlap each other by design, `wheel`'s wedges share one centre, and
    `rings`' ring count IS the data: here the pills never overlap (real
    `_TARGET_PILL_GAP` between them, not just a 1px float-rounding inset)
    and the bullseye itself never changes size, so each pill can simply be
    its own real `diagram-box` hit-box - no overlap-exemption trick
    needed."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    label_size = _scaled_font_size(_TARGET_LABEL_SIZE)
    detail_size = _scaled_font_size(_TARGET_DETAIL_SIZE)
    bullseye_cx = MARGIN + _TARGET_BULLSEYE_R
    pill_x = bullseye_cx + _TARGET_BULLSEYE_R + _TARGET_CAPTION_GAP
    pill_w = CANVAS_WIDTH - MARGIN - pill_x
    text_w = pill_w - 2 * _TARGET_PILL_PAD_X - 2 * _TARGET_BADGE_R - 12.0
    palette = _cycling_palette(theme)

    item_lines: list[tuple[list[str], list[str]]] = []
    item_text_h: list[float] = []
    for node in nodes:
        label_lines = _wrap(node.label, font_size=label_size, width=text_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=text_w, max_lines=999)
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        item_lines.append((label_lines, detail_lines))
        item_text_h.append(text_h)

    pill_heights = [max(_TARGET_PILL_MIN_H, h + 24.0) for h in item_text_h]
    pills_total_h = sum(pill_heights) + (count - 1) * _TARGET_PILL_GAP
    content_h = max(pills_total_h, 2 * _TARGET_BULLSEYE_R)
    bullseye_cy = top + content_h / 2
    pills_top = top + (content_h - pills_total_h) / 2

    elements: list[str] = []
    ring_count = min(3, max(1, int(_TARGET_BULLSEYE_R // _TARGET_RING_STEP)))
    for ring in range(ring_count, 0, -1):
        r = _TARGET_RING_STEP * ring + (_TARGET_BULLSEYE_R - _TARGET_RING_STEP * ring_count)
        fill = theme.accent_color if ring % 2 == 1 else theme.surface_color
        elements.append(
            f'<circle class="diagram-icon" cx="{bullseye_cx:.1f}" cy="{bullseye_cy:.1f}" r="{r:.1f}" '
            f'fill="{fill}" stroke="{theme.border_color}" stroke-width="1.5"/>'
        )
    elements.append(
        f'<circle class="diagram-icon" cx="{bullseye_cx:.1f}" cy="{bullseye_cy:.1f}" r="8" fill="{theme.accent_color}"/>'
    )

    y = pills_top
    for index, node in enumerate(nodes):
        label_lines, detail_lines = item_lines[index]
        own_text_h = item_text_h[index]
        pill_h = pill_heights[index]
        row_cy = y + pill_h / 2
        _pastel_fill, stroke = palette[index % len(palette)]

        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}"
        parts = [f"<title>{escape(tooltip)}</title>"]
        # class="diagram-icon" (not a real connector): see `_layout_
        # layered_disks`'s own identical leader-line comment - this runs
        # from the shared bullseye to THIS item's own pill, inside this
        # item's own hit-box only at its endpoint. Real, confirmed bug:
        # `_polar` expects degrees CLOCKWISE FROM 12 O'CLOCK (its own
        # docstring), but `math.atan2` returns the standard mathematical
        # angle (0deg = due east, 90deg = due south in SVG's y-down
        # space) - two different conventions 90deg apart, so feeding one
        # straight into the other rotated every leader line's exit point
        # a quarter-turn off from the direction it actually needed to
        # point in (confirmed visually: pills on the pill column's lower
        # half had their leader lines exit from the UPPER-left side of
        # the bullseye instead of the side actually facing them, crossing
        # several other items' own lines on the way - the "spaghetti"
        # leader-line complaint). Computing the exit point with the same
        # dx/dy vector directly - no angle convention to get wrong -
        # keeps every line a true, uncrossed radial line from near the
        # bullseye's own edge straight to its own pill, however far
        # above or below centre that pill sits.
        edge_dx, edge_dy = pill_x - bullseye_cx, row_cy - bullseye_cy
        edge_dist = max(math.hypot(edge_dx, edge_dy), 1.0)
        edge_x = bullseye_cx + _TARGET_BULLSEYE_R * edge_dx / edge_dist
        edge_y = bullseye_cy + _TARGET_BULLSEYE_R * edge_dy / edge_dist
        parts.append(
            f'<line class="diagram-icon" x1="{edge_x:.1f}" y1="{edge_y:.1f}" x2="{pill_x:.1f}" y2="{row_cy:.1f}" '
            f'stroke="{stroke}" stroke-width="2"/>'
        )
        parts.append(
            f'<rect class="diagram-box" x="{pill_x:.1f}" y="{y:.1f}" width="{pill_w:.1f}" height="{pill_h:.1f}" '
            f'rx="{pill_h / 2:.1f}" fill="{stroke}" filter="url(#{_SHADOW_FILTER_ID})"/>'
        )
        badge_cx = pill_x + _TARGET_PILL_PAD_X + _TARGET_BADGE_R
        parts.append(f'<circle cx="{badge_cx:.1f}" cy="{row_cy:.1f}" r="{_TARGET_BADGE_R:.1f}" fill="{theme.surface_color}"/>')
        icon_svg = _draw_icon(node.icon, cx=badge_cx, cy=row_cy, r=_TARGET_BADGE_R * 0.62, color=stroke)
        if icon_svg:
            parts.append(icon_svg)
        else:
            parts.append(
                f'<text x="{badge_cx:.1f}" y="{row_cy + 5.0:.1f}" font-size="14" font-weight="800" '
                f'fill="{stroke}" text-anchor="middle" font-family="{escape(theme.font_family)}">{index + 1}</text>'
            )

        text_x = badge_cx + _TARGET_BADGE_R + 12.0
        text_top = row_cy - own_text_h / 2
        label_svg, label_h = _text(
            text_x, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
            color="#ffffff", font_family=theme.font_family, anchor="start",
        )
        parts.append(label_svg)
        if detail_lines:
            detail_svg, _ = _text(
                text_x, text_top + label_h + 6.0 + detail_size * 0.85, detail_lines, font_size=detail_size,
                weight=400, color="#ffffff", font_family=theme.font_family, anchor="start",
            )
            parts.append(detail_svg)
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        y += pill_h + _TARGET_PILL_GAP

    return elements, content_h


def _smart_art_eligible_styles(node_count: int) -> list[str]:
    """Every smart_art style this node count can safely render as - see
    `_smart_art_style`'s own docstring for what each name draws. Split out
    of that function (course-level style-diversity fix - see app.services.
    diagram_style_diversity's own module docstring) so BOTH that function's
    own hash-based pick AND the diversity pass's "what else could this
    diagram have used instead" question read off the exact same list,
    rather than two independently maintained copies of this eligibility
    rule risking drift. Fewer than 4 items always stays ["list"] alone -
    every alt style reads as sparse that sparse. "cluster"'s own
    overlapping-circle "flower", "arrow_wheel"'s, "segment_wheel"'s and
    "fan_wheel"'s own full icon/label/detail trio packed inside each wedge
    all only read cleanly up to 6 items; "pinwheel"'s own shorter external
    caption holds
    up to 8 before its blades thin into slivers (confirmed by direct
    visual inspection) - the same "reads as clutter before it reads as
    broken" judgement call `wavy_journey_path`/`flower_petal`'s own node
    caps already make."""
    if node_count < 4:
        return ["list"]
    styles = ["list", "grid", "stems", "circles", "pipes", "wheel", "target"]
    if node_count <= 6:
        styles.append("cluster")
        styles.append("arrow_wheel")
        styles.append("segment_wheel")
        styles.append("fan_wheel")
    if node_count <= 8:
        styles.append("pinwheel")
    return styles


def _smart_art_style(spec_key: str, *, node_count: int, override: str = "") -> str:
    """"list" (the existing `_layout_vertical` column), "grid" (`_layout_
    icon_grid`), "stems" (`_layout_smart_art_stems`), "circles"
    (`_layout_smart_art_circles`), "pipes" (`_layout_smart_art_pipes`),
    "wheel" (`_layout_smart_art_wheel`), "target" (`_layout_smart_art_
    target`), "cluster" (`_layout_smart_art_cluster`), "pinwheel"
    (`_layout_smart_art_pinwheel`), "arrow_wheel" (`_layout_smart_art_
    arrow_wheel`), "segment_wheel" (`_layout_smart_art_segment_wheel`) or
    "fan_wheel" (`_layout_smart_art_fan_wheel`) for a `smart_art` diagram.
    `override` (course-level
    style-diversity fix - see app.services.diagram_style_diversity's own
    module docstring): when it names one of THIS node count's own eligible
    styles (`_smart_art_eligible_styles`), it wins outright - the course-
    level pass already decided this diagram should use a style OTHER than
    its natural hash-based pick, because an earlier same-kind diagram in
    the same course already used that one. Blank, or naming a style this
    node count can't safely render (stale after an edit changed the node
    count, or simply never set), falls through to the deterministic pick
    below exactly as before: a sha256 digest of the diagram's own title +
    node labels (never Python's randomized `hash()`, which differs between
    process restarts and would make the SAME content's look flicker across
    re-renders), so the SAME spec with no override always renders the SAME
    way."""
    styles = _smart_art_eligible_styles(node_count)
    if override in styles:
        return override
    digest = hashlib.sha256(spec_key.encode("utf-8")).digest()
    return styles[digest[0] % len(styles)]


_PILL_W = 200.0
_PILL_H = 56.0


# A pill's label is a flowchart "title" (Start/End) - same >= 14px
# post-scale floor as LABEL_SIZE (see its own comment for the 0.757
# standard-canvas scale factor this assumes: 14 / 0.757 = 18.5). min_size
# is pinned to the same value (no shrinking) rather than left at
# _fit_boxed_text's own lenient default - Start/End labels are always
# short by convention, so the fixed pill width never actually needs the
# shrink-to-fit escape hatch, and pinning it means one never silently
# fires and drops below the floor.
_PILL_LABEL_SIZE = 19.0


def _draw_pill(node: DiagramNode, *, cx: float, cy: float, theme: TemplateTheme, colors: tuple[str, str]) -> str:
    """A flow_chart start/end node - fully centred text via _fit_boxed_text
    (same shrink-to-fit safety net _draw_diamond/_draw_attribute_oval already
    rely on), never the free-flowing label+detail block _node_block draws -
    a pill is small and its rounded ends leave less safe width near the
    caps, so centring keeps it simple and safe rather than reusing machinery
    built for a much bigger box. `detail` (rare on a genuine Start/End node)
    still reaches the hover tooltip, same convention as every other shape."""
    fill, stroke = colors
    label_color, _detail_color = _readable_text_colors(fill, theme)
    tooltip = node.label.strip()
    if node.detail.strip():
        tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
    parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
    parts.append(
        f'<rect class="diagram-box" x="{cx - _PILL_W / 2:.1f}" y="{cy - _PILL_H / 2:.1f}" '
        f'width="{_PILL_W:.1f}" height="{_PILL_H:.1f}" rx="{_PILL_H / 2:.1f}" '
        f'fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
    )
    parts.append(
        _fit_boxed_text(
            # A real, confirmed bug: `min_size` used to equal `base_size`
            # here, giving _fit_boxed_text's own shrink-to-fit loop zero
            # room to act before falling straight to `_wrap`'s ellipsis
            # truncation - a Start/End label longer than the traditional
            # "Start"/"End" (e.g. a custom brief's own "Pin dependencies"/
            # "Observe and iterate") got silently cut to "Pin…"/"Observe
            # and…" even though the pill had visible room to spare. A
            # real `min_size` below `base_size`, plus enough height for a
            # genuine second line, lets the SAME safety net every other
            # shape already relies on actually engage here too - the
            # pill's own fixed width/height (and therefore every caller's
            # layout math built on `_PILL_W`/`_PILL_H`) is untouched.
            cx, cy, node.label, width=_PILL_W * 0.78, height=_PILL_H * 0.92,
            color=label_color, theme=theme, base_size=_PILL_LABEL_SIZE, min_size=13.5,
        )
    )
    return f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>'


def _flow_degrees(
    nodes: list[DiagramNode], edges: list[DiagramEdge]
) -> tuple[dict[str, int], dict[str, list[DiagramEdge]]]:
    by_id = {n.id for n in nodes if n.id}
    in_degree = {n.id: 0 for n in nodes if n.id}
    out_edges: dict[str, list[DiagramEdge]] = {}
    for edge in edges:
        if edge.source in by_id and edge.target in by_id:
            out_edges.setdefault(edge.source, []).append(edge)
            in_degree[edge.target] = in_degree.get(edge.target, 0) + 1
    return in_degree, out_edges


def _layout_flow_chart(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float,
    gap_scale: float = 1.0,
) -> tuple[list[str], float, float]:
    """flow_chart/process: a single vertical spine with semantic start
    (green pill) / end (red pill) / process (blue box) / decision (purple
    diamond) colouring, auto-detected from each node's own in/out-degree.
    A decision's two branches are never drawn as two equal-weight columns -
    one (whichever leads deeper into the procedure: through another
    decision, or the longer plain chain) stays ON the spine, directly
    below the decision, so every consecutive pair of steps in the
    procedure's own main line connects with a short straight arrow; the
    other (the quicker exit - a dead end, or a branch that loops back to
    an earlier step) is drawn once, in a single column beside the spine,
    fed by a short connector off the decision's own right vertex. This is
    the classic flowchart convention (a decision's primary path continues
    down, its alternate exits to the side) and it is what a real reported
    case needed: "Select assignee" chained through three more steps into a
    SECOND decision before finally reaching an "End" three decisions of
    branching later - forcing it into a side column (the previous
    version's design) left it visibly misaligned with everything below it,
    since only the spine's own column width and position are shared by
    every ordinary hop.

    A side branch's own further edge (to a node not yet drawn - a shared
    "End" fed by more than one branch - or one already drawn earlier - a
    loop back to reassess) is deferred to the final sweep at the bottom of
    this function, which finds it once its target's position is known and
    routes it through its own dedicated margin lane (see `_next_lane_x`) -
    never sharing a vertical run with any other deferred edge, and always
    entering its target from the side (never the top, which is reserved
    for the spine's own incoming arrow).

    Only a decision whose SIDE branch resolves to a simple, single
    "column" outcome (a dead end, or a loop/reconvergence with at least one
    real step of its own) gets this treatment; anything more tangled (a
    missing target, a side branch that itself runs into further branching)
    falls back to drawing just the decision and its two immediate branch
    targets, one on the spine and one beside it, and lets the outer walk's
    own predecessor lookup (`connect_real`) and the final sweep pick up
    whatever comes after - the same "never worse than simple, never crash"
    contract every other fallback in this module already keeps."""
    in_degree, out_edges = _flow_degrees(nodes, edges)
    by_id = {n.id: n for n in nodes if n.id}
    out_degree = {nid: len(es) for nid, es in out_edges.items()}
    in_edges: dict[str, list[DiagramEdge]] = {}
    for edge in edges:
        if edge.source in by_id and edge.target in by_id:
            in_edges.setdefault(edge.target, []).append(edge)

    _START_WORDS = {"start", "begin", "initial"}
    _END_WORDS = {"end", "stop", "finish", "done"}

    def role_of(nid: str) -> str:
        # Decision is structural (2+ outgoing edges is unambiguous - anything
        # with two paths forward IS a decision, whatever it's labelled) and
        # takes priority over any explicit override below: the branch-layout
        # code that follows assumes a 2-out-edge node is drawn as a decision,
        # so letting an override turn that off would silently break it.
        if out_degree.get(nid, 0) >= 2:
            return "decision"
        # Edit Visuals (flowchart editor): an explicit per-node `role`
        # override (set by a person in the editor, e.g. a node literally
        # labelled "Done" that the auto-detection below wouldn't catch)
        # takes the next priority, before falling back to the original
        # structural/label-based auto-detection.
        override = by_id[nid].role.strip().lower()
        if override in ("start", "process", "end"):
            return override
        # Start/end deliberately is NOT structural, unlike an earlier version
        # of this function: a node with no incoming edge isn't necessarily a
        # procedure's "Start" - it's just as often the first of two plain
        # things being related (an eye's "Cornea" pointing to its "Lens"),
        # which still needs its own visible `detail` line, not a pill that
        # can only show a short centred label. Matching the label itself
        # (as the reference flowcharts this mirrors always explicitly do)
        # only fires the pill styling when the content actually calls for it.
        label = by_id[nid].label.strip().lower()
        if label in _START_WORDS:
            return "start"
        if label in _END_WORDS:
            return "end"
        return "process"

    # One shared width for every "process" box (main-spine AND side-column
    # alike), sized to the longest label/detail actually present - not a
    # fixed fraction of the canvas. A real reported case: a side-column
    # box sat directly above a main-spine box with neither its left edge
    # nor its own width matching - visibly misaligned, since the two
    # widths came from two entirely different formulas. Clamped so a short
    # label doesn't produce a cramped, barely-wider-than-text box, and a
    # very long one wraps onto more lines instead of stretching the whole
    # diagram to fit a single outlier.
    _MIN_PROCESS_W = 240.0
    _MAX_PROCESS_W = 420.0

    def _ideal_process_width(node: DiagramNode) -> float:
        label_w = len(node.label.strip()) * LABEL_SIZE * _BOLD_RATIO
        detail_w = len(node.detail.strip()) * DETAIL_SIZE * _SANS_RATIO if node.detail.strip() else 0.0
        return max(label_w, detail_w) + 2 * BOX_PADDING

    # >= 12px effective post-scale (see LABEL_SIZE's own comment for the
    # 0.757 standard-canvas scale factor this assumes: 12 / 0.757 = 15.9).
    # base_size == min_size (passed to _draw_diamond below) so this never
    # shrinks below that floor - the diamond is sized to fit it instead
    # (see _ideal_decision_size), the same "enlarge the shape, don't
    # shrink the text" rule every other size in this module now follows.
    _DIAMOND_LABEL_SIZE = 16.0
    _MIN_DECISION_W = 220.0
    _MAX_DECISION_W = 420.0
    _MIN_DECISION_H = 130.0

    def _ideal_decision_size(node: DiagramNode) -> tuple[float, float]:
        # _draw_diamond gives the label a usable box of (width * 0.5,
        # height * 0.5) - a rhombus is only that wide/tall at its own
        # horizontal/vertical midline - so size the diamond so a 2-line
        # wrap at _DIAMOND_LABEL_SIZE fits inside that half-box without
        # _fit_boxed_text ever needing to shrink or truncate it.
        label = node.label.strip() or "?"
        lines = _wrap(label, font_size=_DIAMOND_LABEL_SIZE, width=260.0, max_lines=2, bold=True) or [label]
        longest = max(len(line) for line in lines)
        line_w = longest * _DIAMOND_LABEL_SIZE * _BOLD_RATIO
        text_h = len(lines) * _DIAMOND_LABEL_SIZE * LINE_HEIGHT
        width = max(_MIN_DECISION_W, min(_MAX_DECISION_W, (line_w + 24.0) / 0.5))
        height = max(_MIN_DECISION_H, (text_h + 24.0) / 0.5)
        return width, height

    process_ids = [nid for nid in by_id if role_of(nid) == "process"]
    process_w = (
        max(_MIN_PROCESS_W, min(_MAX_PROCESS_W, max(_ideal_process_width(by_id[nid]) for nid in process_ids)))
        if process_ids
        else _MIN_PROCESS_W
    )
    decision_sizes: dict[str, tuple[float, float]] = {
        nid: _ideal_decision_size(by_id[nid]) for nid in by_id if role_of(nid) == "decision"
    }
    # The spine's own column must be at least as wide as the widest
    # decision diamond too, or a long question would overflow it.
    if decision_sizes:
        process_w = max(process_w, max(w for w, _h in decision_sizes.values()))

    # gap_scale (see render_diagram_svg_fitting) compacts ONLY this vertical
    # spine gap when a generated diagram needs to fit a specific page slot -
    # box heights, font sizes and horizontal spacing (col_gap, lane gaps)
    # are deliberately untouched, so node text and chart proportions never
    # shrink, only the breathing room between consecutive steps does.
    gap = 50.0 * gap_scale
    col_gap = 40.0
    # The side column holds a decision's quick-exit branch - in practice a
    # short label ("Keep Task", "Escalate issue"), never the longest thing
    # in the diagram. Capped independently, and MUCH narrower than the
    # spine's own `process_w` ceiling - giving it the SAME width as the
    # spine (this function's own earlier design) meant a long spine label
    # doubled the canvas's total width even when nothing in the side
    # column needed anywhere near that much room, which - confirmed real -
    # pushed the effective on-page font size for EVERY node below its own
    # 14px floor even for an ordinary-looking flowchart. A side label
    # longer than this still renders correctly; it simply wraps onto more
    # lines instead of growing the canvas, the same trade-off `process_w`
    # itself makes once IT hits its own ceiling.
    _MAX_SIDE_W = 260.0
    side_w = min(process_w, _MAX_SIDE_W)
    # Grow the canvas (never shrink the boxes back down to fit a fixed
    # width - see the user's own "increase the viewBox if needed so
    # nothing shrinks when scaled") whenever the content-sized columns
    # would need more than the standard canvas provides.
    needed_w = process_w + col_gap + side_w + 2 * MARGIN
    canvas_w = max(CANVAS_WIDTH, needed_w)
    x_center = MARGIN + process_w / 2
    side_left_x = x_center + process_w / 2 + col_gap
    side_cx = side_left_x + side_w / 2
    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    y = top
    visited: set[str] = set()
    # Every drawn node's own (centre-x, top-y, bottom-y, width), updated
    # the instant it's drawn - the authoritative source `connect_real` (and
    # the final sweep below) look a node's real predecessor up in, rather
    # than assuming "whatever was drawn immediately before this" is that
    # predecessor. Width is carried alongside so a long-distance connector
    # can leave/enter at the exact centre of a box's own left/right edge
    # (see `_route_lane`) instead of guessing at one shared column width.
    positions: dict[str, tuple[float, float, float, float]] = {}
    # Every (source, target) pair that has ALREADY had its arrow drawn by
    # any of this function's specialised paths (a spine hop, a decision's
    # side branch, an inner side-chain hop) - the final sweep below uses
    # this to add only the edges nothing else accounted for, never a
    # duplicate line on top of one already drawn.
    drawn_edges: set[tuple[str, str]] = set()

    # Dedicated margin lanes for every long-distance connector (a side
    # branch's own deferred edge, or the rare cross-column fallback
    # connection) - each call to `_next_lane_x` hands out the NEXT unused
    # lane, so two connectors can never share a vertical run (a real
    # reported case: "Keep task -> End" and "Escalate -> Assess request"
    # both routed through the exact same margin line, making the two
    # arrows visually indistinguishable). Anchored to this function's own
    # base canvas width - if more lanes end up used than that width
    # comfortably fits, the canvas is simply widened at the very end (see
    # `final_canvas_w` below); every lane's own x only ever depends on its
    # index, never on the final width, so nothing already drawn needs to move.
    _LANE_GAP = 18.0
    _lane_start_x = canvas_w - MARGIN + 16.0
    _lane_count = [0]
    # Whether any far lane ended up with a label - most never do (a side
    # branch's own DEFERRED merge/loop edge, the only kind that reaches a
    # far lane, rarely carries its own label; a decision's own immediate
    # branch label lives on the short LOCAL connector instead - see
    # `_decision_to_side_connector`). The canvas only needs to reserve
    # real room for a label's own width when one is actually drawn.
    _lane_label_used = [False]

    def _next_lane_x() -> float:
        lane_x = _lane_start_x + _lane_count[0] * _LANE_GAP
        _lane_count[0] += 1
        return lane_x

    # A dedicated x within the gap between the spine and the side column
    # for EACH local elbow's own vertical run - never one shared constant
    # for every one of them (a real, confirmed case: two entirely
    # different local elbows, reaching the same target from different
    # entry sides, both turned at the exact same x, and their vertical
    # runs overlapped for a real stretch even though their entry POINTS
    # differed). Spaced closely (the gap itself is narrow) but never
    # closer than the clearance rule, and never past the side column's
    # own left edge - `min()` below reuses the last lane rather than
    # overflow into it on a rare 4th+ call.
    _LOCAL_LANE_GAP = 10.0
    _local_lane_start_x = x_center + process_w / 2 + 16.0
    _local_lane_max_x = side_left_x - 16.0
    _local_lane_count = [0]

    def _next_local_mid_x() -> float:
        mid_x = _local_lane_start_x + _local_lane_count[0] * _LOCAL_LANE_GAP
        _local_lane_count[0] += 1
        return min(mid_x, _local_lane_max_x)

    # Which side of a given target node each deferred/side connector has
    # already claimed - shared by every long-distance routing helper below
    # so a node fed by more than one such connector (a real, legitimate
    # case: two entirely different decisions' own quick-exit branches both
    # reaching a shared "End", or two edges both reconverging on the same
    # side-column box) always spreads them across DIFFERENT sides, never
    # stacking two arrowheads on the one side both would naturally prefer.
    _entry_sides_used: dict[str, set[str]] = {}

    # How many long-distance connectors have already attached to a given
    # node's right side - whether ARRIVING there (a `_route_lane` entry) or
    # LEAVING from there (a `_route_lane` exit; always the right edge,
    # unlike an entry, which can fall back to the bottom). Both ends share
    # this one counter so a node that is simultaneously the SOURCE of one
    # deferred edge and the TARGET of another - a real, confirmed case: a
    # decision's own quick-exit branch feeds a box that ALSO has its own
    # forward merge edge leaving from the same side - never gets its exit
    # stub and its entry stub attached at the exact same centre-right point,
    # which produced two perfectly collinear, overlapping horizontal runs.
    _right_side_attachment_count: dict[str, int] = {}

    def _claim_right_side_offset(node_id: str) -> float:
        n = _right_side_attachment_count.get(node_id, 0)
        _right_side_attachment_count[node_id] = n + 1
        if n == 0:
            return 0.0
        magnitude = 24.0 * ((n + 1) // 2)
        return magnitude if n % 2 == 1 else -magnitude

    def _claim_entry_side(target_id: str, preference: list[str]) -> str:
        used = _entry_sides_used.setdefault(target_id, set())
        for side in preference:
            if side not in used:
                used.add(side)
                return side
        # Every preferred side already taken (a rare 3+-way convergence) -
        # reuse the last one rather than crash; a visually crowded but
        # still-correct arrow beats a missing one.
        used.add(preference[-1])
        return preference[-1]

    # Every edge label is placed BESIDE its line, never on top of it (a
    # real reported case: a loop-back's label sat centred ON its own
    # line, which then visibly struck through the text). Vertical lines
    # (ordinary spine hops, and the long margin lanes) offset the label to
    # the right, where the rest of that row is empty by construction -
    # nothing else is ever drawn at that height between two adjacent
    # columns/lanes. Short decision-to-side connectors instead place their
    # label just past the decision's own edge and above the line (see
    # `_decision_to_side_connector`) - the gap between the spine and the
    # side column is comfortable vertically but too narrow, for a short
    # branch, to safely offset a label sideways within it.
    _LABEL_OFFSET = 46.0
    # Diagram-correctness audit: several long-distance lanes can each carry
    # their own label at a similar height (a real, confirmed case: multiple
    # loop-back/annotation edges - e.g. "log", "log + corr ID", "cache
    # write; log..." - all converging near the same row) - lanes themselves
    # are only `_LANE_GAP` (18px) apart, far narrower than a label pill, so
    # without this their labels stack directly on top of each other.
    _placed_vertical_labels: list[tuple[float, float, float, float]] = []

    def _place_label_vertical(line_x: float, mid_y: float, label: str) -> None:
        text = label.strip()
        if not text:
            return
        label_w = _edge_label_pill_width(text, max_width=110.0)
        label_h = 28.0
        x, y = line_x + _LABEL_OFFSET, mid_y
        box = (x - label_w / 2, y - label_h / 2, x + label_w / 2, y + label_h / 2)
        guard = 0
        while any(
            box[0] < p[2] and box[2] > p[0] and box[1] < p[3] and box[3] > p[1]
            for p in _placed_vertical_labels
        ) and guard < 20:
            y += label_h + 4.0
            box = (x - label_w / 2, y - label_h / 2, x + label_w / 2, y + label_h / 2)
            guard += 1
        _placed_vertical_labels.append(box)
        elements.append(_edge_label(x, y, text, theme, max_width=110.0))

    def draw_arrow_down(x: float, y_from: float, y_to: float, label: str = "") -> None:
        elements.append(
            f'<line x1="{x:.1f}" y1="{y_from:.1f}" x2="{x:.1f}" y2="{y_to:.1f}" '
            f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
        )
        _place_label_vertical(x, (y_from + y_to) / 2, label)

    # How many long-distance connectors have already been routed into a
    def _route_lane(
        target_id: str,
        source_pos: tuple[float, float, float, float], target_pos: tuple[float, float, float, float], label: str,
        source_id: str,
    ) -> None:
        """A long-distance connector between two boxes that don't share a
        centre-x: out to a fresh dedicated lane from the SOURCE's own
        right edge, down (or up) the lane to the target's row, then in to
        the TARGET's own right (or, for a second connector into the same
        target - see `_claim_entry_side` - bottom) side - never the top,
        which is reserved for that box's own straight-down spine arrow.
        Every node this function ever routes a long-distance connector to
        sits at or right of the main spine (there is no column further
        left than the spine itself in this layout), so routing via the
        right margin is always the shorter, always-clear choice - never a
        raw diagonal, and never sharing a lane with any other connector.

        The final run into the target can still land on a row some OTHER
        already-drawn box happens to share with the target - not reserved
        for the target alone (a real case: a decision's dead-end side box
        ended up on the exact same row as "End", purely because "End" was
        next in the spec's own node order right after that decision, and
        the lane's straight run into End's own centre cut straight
        through that side box sitting between the lane and End on that
        row). When that happens, the run detours below (or above,
        whichever needs less of a detour) whatever blocks it, with one
        extra short hop - still entering the target at the exact centre
        of its own side, the final segment either way."""
        entry_side = _claim_entry_side(target_id, ["right", "bottom"])

        source_cx, source_top, source_bottom, source_w = source_pos
        target_cx, target_top, target_bottom, target_w = target_pos
        lane_x = _next_lane_x()
        # Every exit always leaves from the source's right edge (there is no
        # bottom-exit variant), so it always needs a slot in the same
        # right-side offset pool an entry draws from - see
        # `_claim_right_side_offset`.
        source_cy = (source_top + source_bottom) / 2 + _claim_right_side_offset(source_id)
        target_cy = (target_top + target_bottom) / 2
        exit_x = source_cx + source_w / 2
        entry_x = target_cx + target_w / 2 if entry_side == "right" else target_cx
        entry_y = (target_cy + _claim_right_side_offset(target_id)) if entry_side == "right" else target_bottom

        lo_x, hi_x = (entry_x, lane_x) if entry_x < lane_x else (lane_x, entry_x)
        blockers = [
            pos for pos in positions.values()
            if pos is not source_pos and pos is not target_pos
            and pos[1] < entry_y < pos[2]
            and pos[0] - pos[3] / 2 < hi_x and pos[0] + pos[3] / 2 > lo_x
        ]
        if entry_side == "right":
            if not blockers:
                elements.append(
                    f'<path d="M{exit_x:.1f},{source_cy:.1f} L{lane_x:.1f},{source_cy:.1f} '
                    f'L{lane_x:.1f},{entry_y:.1f} L{entry_x:.1f},{entry_y:.1f}" fill="none" '
                    f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
                )
            else:
                below_y = max(pos[2] for pos in blockers) + 16.0
                above_y = min(pos[1] for pos in blockers) - 16.0
                detour_y = below_y if abs(below_y - entry_y) <= abs(above_y - entry_y) else above_y
                elements.append(
                    f'<path d="M{exit_x:.1f},{source_cy:.1f} L{lane_x:.1f},{source_cy:.1f} '
                    f'L{lane_x:.1f},{detour_y:.1f} L{entry_x:.1f},{detour_y:.1f} '
                    f'L{entry_x:.1f},{entry_y:.1f}" fill="none" '
                    f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
                )
        else:
            # Bottom entry: the lane runs on past the target's own bottom
            # edge, then in - never level with the target's own row, so
            # it never needs a same-row detour the way a right-side entry
            # sometimes does.
            past_y = target_bottom + 24.0
            elements.append(
                f'<path d="M{exit_x:.1f},{source_cy:.1f} L{lane_x:.1f},{source_cy:.1f} '
                f'L{lane_x:.1f},{past_y:.1f} L{entry_x:.1f},{past_y:.1f} '
                f'L{entry_x:.1f},{entry_y:.1f}" fill="none" '
                f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
            )
        if label.strip():
            _lane_label_used[0] = True
        _place_label_vertical(lane_x, (source_cy + target_cy) / 2, label)

    def connect_real(nid: str, target_cx: float, target_y: float) -> None:
        """Draws the arrow into `nid` from whichever of its real SAME-
        COLUMN predecessors (per the spec's own edges) has already been
        drawn - never fabricated, and never dependent on drawing order
        matching spec order. Only handles a same-column predecessor
        (`nid` isn't drawn yet, so only its own top y is known - not
        enough to attach a cross-column connector at the precise centre
        of a real side); any cross-column predecessor, drawn or not, is
        left for the final sweep once `nid` itself has a full position
        (top AND bottom). Draws nothing when no same-column predecessor
        has been drawn yet: an honest gap, not a guess - a real, confirmed
        case: a side branch's own deferred merge edge (e.g. "Close ->
        End") had ALREADY been drawn (its source, the side box, comes
        first in the spec's own edge order) by the time "End" - the
        target, reached separately via the spine's own straight-down
        continuation - was processed here, so this used to seize it and
        draw a top-centre entry for it, indistinguishable from the
        spine's own genuine top-centre arrow into the very same node."""
        for edge in in_edges.get(nid, []):
            source_pos = positions.get(edge.source)
            if source_pos is None:
                continue
            source_cx, _source_top, source_bottom, _source_w = source_pos
            if abs(source_cx - target_cx) < 0.5:
                draw_arrow_down(target_cx, source_bottom, target_y, edge.label)
                drawn_edges.add((edge.source, nid))
                return

    def draw_main_node(nid: str, y: float) -> float:
        """Draws node `nid` centred on the spine at `y`; returns its height."""
        node = by_id[nid]
        role = role_of(nid)
        visited.add(nid)
        if role == "decision":
            dw, dh = decision_sizes[nid]
            elements.append(
                _draw_diamond(
                    node, cx=x_center, cy=y + dh / 2, width=dw, height=dh, theme=theme,
                    colors=_node_colors(node, "decision"), base_size=_DIAMOND_LABEL_SIZE, min_size=_DIAMOND_LABEL_SIZE,
                )
            )
            positions[nid] = (x_center, y, y + dh, dw)
            return dh
        if role in ("start", "end"):
            elements.append(_draw_pill(node, cx=x_center, cy=y + _PILL_H / 2, theme=theme, colors=_node_colors(node, role)))
            positions[nid] = (x_center, y, y + _PILL_H, _PILL_W)
            return _PILL_H
        svg, height = _node_block(
            node, x=x_center - process_w / 2, y=y, width=process_w, theme=theme, colors=_node_colors(node, "process")
        )
        elements.append(svg)
        positions[nid] = (x_center, y, y + height, process_w)
        return height

    def draw_side_chain(
        start_y: float, chain: list[str], kind: str
    ) -> tuple[tuple[float, float, float, float] | None, float]:
        """Draws a side branch's own new boxes, stacked in the single side
        column beside the spine: every id in `chain` for a genuine dead
        end ("end" - there is no merge/loop target, the last id IS a real
        box), or every id but the last for "loop"/"continue" (the last id
        is the target already-drawn-earlier or not-yet-drawn node this
        branch eventually reaches - never a new box here; the final sweep
        finds and connects it once both ends are known). Returns the first
        new box's own (cx, top, bottom, width) - or None when this branch
        has no new box of its own at all - and the bottom y of the last
        one drawn."""
        new_ids = chain if kind == "end" else chain[:-1]
        by_y = start_y
        first_pos: tuple[float, float, float, float] | None = None
        prev_id: str | None = None
        for hop_id in new_ids:
            hop_node = by_id[hop_id]
            hop_role = role_of(hop_id)
            visited.add(hop_id)
            if hop_role in ("start", "end"):
                elements.append(
                    _draw_pill(hop_node, cx=side_cx, cy=by_y + _PILL_H / 2, theme=theme, colors=_node_colors(hop_node, hop_role))
                )
                hop_h, hop_w = _PILL_H, _PILL_W
            else:
                svg, hop_h = _node_block(
                    hop_node, x=side_left_x, y=by_y, width=side_w, theme=theme, colors=_node_colors(hop_node, "process")
                )
                elements.append(svg)
                hop_w = side_w
            positions[hop_id] = (side_cx, by_y, by_y + hop_h, hop_w)
            if first_pos is None:
                first_pos = positions[hop_id]
            if prev_id is not None:
                draw_arrow_down(side_cx, by_y - gap, by_y)
                drawn_edges.add((prev_id, hop_id))
            prev_id = hop_id
            by_y += hop_h + gap
        bottom = by_y - gap if new_ids else start_y
        return first_pos, bottom

    def _decision_to_side_connector(
        target_id: str,
        decision_pos: tuple[float, float, float, float], target_pos: tuple[float, float, float, float], label: str
    ) -> None:
        """The short connector from a decision's own right vertex (or, for
        the rare fallback/final-sweep case, any spine box's own right
        edge) to its side branch's box: normally entering the target's
        own LEFT side - a straight horizontal line when the side box sits
        at the source's own row, or a small right-then-down (or up) elbow
        when it sits a row below/above (both orthogonal, never a raw
        diagonal). A SECOND connector into the same target (see
        `_claim_entry_side`) - a real, legitimate case: two different
        real edges both reconverging on the same side-column box - enters
        from the TOP instead, never stacking a second arrowhead on the
        left side the first one already claimed. The label sits just past
        the source's own edge, above the line - not offset sideways along
        it, since the gap between the spine and the side column is often
        too narrow to fit a label beside a line without it spilling into
        the neighbouring column.

        Every elbow turns in the MIDDLE OF THE GAP between the spine's
        own full column width and the side column - never merely between
        the source's own edge and the target, which can be much narrower
        than the spine's process boxes (a diamond is sized to its own
        question text, not to the widest box on the spine) and so land
        the turn INSIDE a wider spine box drawn below it (a real,
        confirmed case: the turn for "Delegate? -> Keep Task" cut
        straight through "Select Assignee", the spine's own next box,
        because the diamond's right vertex sat well left of that box's
        own right edge)."""
        d_cx, d_top, d_bottom, d_w = decision_pos
        t_cx, t_top, t_bottom, t_w = target_pos
        d_cy = (d_top + d_bottom) / 2
        t_cy = (t_top + t_bottom) / 2
        exit_x = d_cx + d_w / 2
        entry_side = _claim_entry_side(target_id, ["left", "top"])
        if entry_side == "left":
            entry_x = t_cx - t_w / 2
            if abs(d_cy - t_cy) < 0.5:
                elements.append(
                    f'<line x1="{exit_x:.1f}" y1="{d_cy:.1f}" x2="{entry_x:.1f}" y2="{t_cy:.1f}" '
                    f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
                )
            else:
                mid_x = _next_local_mid_x()
                elements.append(
                    f'<path d="M{exit_x:.1f},{d_cy:.1f} L{mid_x:.1f},{d_cy:.1f} '
                    f'L{mid_x:.1f},{t_cy:.1f} L{entry_x:.1f},{t_cy:.1f}" fill="none" '
                    f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
                )
        else:
            mid_x = _next_local_mid_x()
            stub_y = t_top - 20.0
            elements.append(
                f'<path d="M{exit_x:.1f},{d_cy:.1f} L{mid_x:.1f},{d_cy:.1f} '
                f'L{mid_x:.1f},{stub_y:.1f} L{t_cx:.1f},{stub_y:.1f} '
                f'L{t_cx:.1f},{t_top:.1f}" fill="none" '
                f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
            )
        if label.strip():
            elements.append(_edge_label(exit_x + 26.0, d_cy - 22.0, label, theme, max_width=120.0))

    def _route_cross_column(
        target_id: str,
        source_pos: tuple[float, float, float, float], target_pos: tuple[float, float, float, float], label: str,
        source_id: str,
    ) -> None:
        """Dispatches a deferred cross-column edge to whichever routing is
        actually safe for it. Spine -> side stays LOCAL, turning in the
        gap between the two columns exactly like `_decision_to_side_connector`
        (safe at any row, since nothing is ever drawn in that gap) - a real
        confirmed case: two SIBLING branches on the very same row (one on
        the spine, one beside it) sent this out to the far margin lane
        instead, and the straight run out to that lane cut right through
        the sibling side box sitting between the spine and the lane.
        Anything else (most commonly side -> spine, e.g. a side branch's
        own deferred merge/loop edge) genuinely needs the far lane -
        going the short way would cut through every spine box in
        between."""
        if abs(source_pos[0] - x_center) < 0.5 and abs(target_pos[0] - side_cx) < 0.5:
            _decision_to_side_connector(target_id, source_pos, target_pos, label)
        else:
            _route_lane(target_id, source_pos, target_pos, label, source_id)

    _BRANCH_KIND_RANK = {"decision": 3, "continue": 2, "end": 1, "loop": 0}

    def _classify_branch(edge: DiagramEdge, decision_id: str) -> tuple[str, list[str]] | None:
        """Follows a decision branch forward through plain nodes, as far as
        it safely can. Returns ("end", [ids]) if it dead-ends (every id,
        INCLUDING the terminal one, is a new box to draw), ("loop", [ids])
        if it reaches a node ALREADY drawn earlier on the page (a backward
        loop - e.g. "escalate and reassess"), ("continue", [ids]) if it
        reaches a node that something ELSE also points to (in-degree >= 2)
        and that ISN'T drawn yet (a forward reconvergence, e.g. a shared
        "End" fed by more than one branch), or ("decision", [ids]) if it
        runs into ANOTHER decision - a chain of decisions is exactly as
        supported as a single one; that next decision is left for the
        outer walk to give its own full treatment in its own turn, never
        drawn here. For "loop"/"continue"/"decision" the last id is the
        target itself (omitted for "decision", since that decision draws
        itself); every id before it is a new box. None only for a
        genuinely malformed spec (a dangling edge, or a branch long enough
        to revisit one of its own nodes - impossible in a real DAG; the
        bound below exists purely so that can never spin forever)."""
        chain: list[str] = []
        current = edge.target
        for _ in range(len(by_id) + 1):
            if current not in by_id or current in chain:
                return None
            if current in visited:
                return ("loop", chain + [current])
            if role_of(current) == "decision":
                return ("decision", chain)
            if in_degree.get(current, 0) >= 2:
                return ("continue", chain + [current])
            chain.append(current)
            if out_degree.get(current, 0) == 0:
                return ("end", chain)
            next_edges = out_edges.get(current, [])
            if len(next_edges) != 1:
                return None
            current = next_edges[0].target
        return None

    def draw_decision_fallback(nid: str, decision_branches: list[DiagramEdge], y: float) -> float:
        """A decision too tangled for the clean spine/side split (see the
        docstring): draws the diamond and just its two immediate branch
        targets - the first on the spine, the second beside it - then lets
        the outer walk's own predecessor lookup and the final sweep pick
        up whatever comes after either one. Returns the y to resume at."""
        connect_real(nid, x_center, y)
        height = draw_main_node(nid, y)
        decision_pos = positions[nid]
        decision_bottom = y + height
        branch_y = decision_bottom + gap
        bottoms = [branch_y]
        for branch_index, edge in enumerate(decision_branches):
            if edge.target not in by_id or edge.target in visited:
                continue
            target = by_id[edge.target]
            target_role = role_of(edge.target)
            on_spine = branch_index == 0
            col_cx = x_center if on_spine else side_cx
            col_x = (x_center - process_w / 2) if on_spine else side_left_x
            col_w = process_w if on_spine else side_w
            if target_role in ("start", "end"):
                elements.append(
                    _draw_pill(target, cx=col_cx, cy=branch_y + _PILL_H / 2, theme=theme, colors=_node_colors(target, target_role))
                )
                target_h, target_w = _PILL_H, _PILL_W
            else:
                svg, target_h = _node_block(
                    target, x=col_x, y=branch_y, width=col_w, theme=theme, colors=_node_colors(target, "process")
                )
                elements.append(svg)
                target_w = col_w
            positions[edge.target] = (col_cx, branch_y, branch_y + target_h, target_w)
            visited.add(edge.target)
            if on_spine:
                draw_arrow_down(x_center, decision_bottom, branch_y, edge.label)
            else:
                _decision_to_side_connector(edge.target, decision_pos, positions[edge.target], edge.label)
            drawn_edges.add((nid, edge.target))
            bottoms.append(branch_y + target_h)
        return max(bottoms) + gap

    order = [n.id for n in nodes if n.id]
    idx = 0
    while idx < len(order):
        nid = order[idx]
        if nid in visited:
            idx += 1
            continue
        role = role_of(nid)
        if role != "decision":
            connect_real(nid, x_center, y)
            height = draw_main_node(nid, y)
            y = y + height + gap
            idx += 1
            continue

        decision_branches = out_edges.get(nid, [])[:2]
        results = [_classify_branch(e, nid) for e in decision_branches] if len(decision_branches) == 2 else []
        usable = len(decision_branches) == 2 and all(r is not None for r in results)
        usable = usable and all(e.target not in visited for e in decision_branches)
        side_i = 0
        side_new_ids: list[str] = []
        if usable:
            ranked = sorted(range(2), key=lambda i: _BRANCH_KIND_RANK[results[i][0]] * 1000 + len(results[i][1]))
            side_i = ranked[0]
            side_kind, side_chain = results[side_i]
            side_new_ids = side_chain if side_kind == "end" else side_chain[:-1]
            # A side branch that itself runs into further branching, or
            # points DIRECTLY at a merge/loop target with no box of its
            # own to anchor the short decision->side connector to, is more
            # tangled than this layout handles cleanly - fall back.
            if side_kind == "decision" or not side_new_ids:
                usable = False

        if not usable:
            y = draw_decision_fallback(nid, decision_branches, y)
            idx += 1
            continue

        side_edge = decision_branches[side_i]
        side_kind, side_chain = results[side_i]

        connect_real(nid, x_center, y)
        height = draw_main_node(nid, y)
        decision_pos = positions[nid]
        decision_bottom = y + height
        branch_y = decision_bottom + gap

        first_side_pos, _side_bottom = draw_side_chain(branch_y, side_chain, side_kind)
        assert first_side_pos is not None  # guaranteed by the `side_new_ids` guard above
        _decision_to_side_connector(side_edge.target, decision_pos, first_side_pos, side_edge.label)
        drawn_edges.add((nid, side_edge.target))

        # The centre branch is deliberately NOT drawn here: its first hop
        # (and everything after it, including a second decision) is picked
        # up by this same outer walk in the spec's own node order, via
        # `connect_real` finding this decision as its real predecessor -
        # exactly the ordinary plain-node path above, giving it a plain
        # straight-down arrow for free, on the spine's own shared column.
        y = branch_y
        idx += 1

    # Final sweep: any real edge whose source AND target both ended up
    # drawn, but whose arrow no specialised path above accounted for -
    # every side branch's own deferred edge (to a not-yet-drawn merge
    # target, or an already-drawn loop target) lands here, plus the rare
    # decision-fallback leftover. Routed through its own dedicated lane
    # (see `_route_lane`), entering the target from the side, never the
    # top - so a node fed by both the spine and a side branch always shows
    # two arrowheads on two different sides of itself, never the same spot
    # twice (a real reported case: a loop-back and the spine's own
    # incoming arrow both entering at a node's top, indistinguishable).
    for edge in edges:
        if (edge.source, edge.target) in drawn_edges:
            continue
        source_pos = positions.get(edge.source)
        target_pos = positions.get(edge.target)
        if source_pos is None or target_pos is None:
            continue
        source_cx, _source_top, source_bottom, _source_w = source_pos
        target_cx, target_top, _target_bottom, _target_w = target_pos
        if abs(source_cx - target_cx) < 0.5:
            draw_arrow_down(target_cx, source_bottom, target_top, edge.label)
        else:
            _route_cross_column(edge.target, source_pos, target_pos, edge.label, edge.source)
        drawn_edges.add((edge.source, edge.target))

    # Lanes are anchored to this function's OWN base canvas_w (see
    # `_next_lane_x`) - if more ended up used than that width comfortably
    # fits, the canvas (and the caller's viewBox) is simply widened here;
    # every lane's own x only ever depended on its index, never on the
    # final width, so nothing already drawn needs to move.
    if _lane_count[0] > 0:
        rightmost_lane_x = _lane_start_x + (_lane_count[0] - 1) * _LANE_GAP
        padding = 116.0 if _lane_label_used[0] else 16.0
        canvas_w = max(canvas_w, rightmost_lane_x + padding)

    total_height = y - top
    return elements, canvas_w, total_height


def _dfd_badge(hue: str) -> tuple[str, str]:
    """(fill, stroke) for one _DFD_COLORS role - the role's own reference-
    notation hue as the fill, a further-darkened shade as the border, the
    same dark/saturated "badge" convention _cycling_color_bold/_flow_role_
    colors already apply everywhere else (see _DFD_COLORS' own comment for
    the pale convention this replaces)."""
    return hue, _shade(hue, toward_black=0.3)


_DFD_COLORS = {
    # Dark/saturated hue-as-fill "badge" pairs - a real, confirmed
    # complaint: this dict used to be the old pale-fill/dark-stroke
    # convention (e.g. "#fecaca"/"#dc2626"), the exact light-colour look
    # repeatedly flagged across this module. The role's own hue (red/blue/
    # mustard - the standard DFD reference notation this kind follows) is
    # unchanged; only which SHADE of it is the fill moved from pale to
    # rich. `_node_block`/`_circle_node` already call `_readable_text_
    # colors(fill, theme)` for their label colour, so white text follows
    # automatically - no separate label-colour fix needed here.
    "": _dfd_badge("#dc2626"),  # process - red circle (reference notation)
    "entity": _dfd_badge("#1d4ed8"),  # external entity - blue box
    "store": _dfd_badge("#ca8a04"),  # data store - mustard open box
}
# Raised from the original 68.0 (136px diameter) - a real, confirmed
# complaint: a DFD's entity/store boxes already use the FULL available
# `box_w` (CANVAS_WIDTH - 2*MARGIN, ~800px - see _layout_dfd), but a
# process circle only ever grew to fit its OWN label (via
# `_circle_node_size`'s "never truncates, grows past its minimum radius"
# contract - see that call site's own comment), never to use the width
# already available to it - so a diagram stacked mostly or entirely of
# process circles (no entity/store boxes to anchor the eye to the real
# canvas width) read as a narrow column of small circles with a sea of
# wasted margin on both sides, exactly like the concept_experience
# renderer's own ":only-child" narrow-card bug this session already fixed
# for the OTHER diagram pipeline. 130.0 (260px diameter, ~33% of the
# ~800px canvas) is a deliberate, bounded increase - not dynamically sized
# to the full canvas width, which would make a short one-word label's
# circle absurdly large - comfortably legible and proportioned without
# ever risking overlap (DFD nodes stack vertically, never share a row, so
# a wider circle has no horizontal neighbour to collide with).
_DFD_PROCESS_R = 130.0
# Bigger than RING_LABEL_SIZE (15.0, the bare floor every other ring/mesh
# kind shares) - a real, confirmed complaint: DFD's own canvas is always
# the fixed CANVAS_WIDTH (it stacks vertically, never grows wider the way
# network_mesh's shared-ring canvas can), so once the page scales it down
# to CONTENT_WIDTH, 15.0px sits right AT the 11px readability floor
# (15.0 * 666/880 ≈ 11.4px) - technically passing, but genuinely hard to
# read at normal viewing size, not just barely-legible-if-you-squint. DFD
# has no canvas-growth risk the way a shared-ring kind does (raising its
# own label size can never cascade into an oversized canvas the way it
# could for network_mesh - see that kind's own font-shrink loop), so it
# can safely sit well above the floor instead of right on top of it.
# Raised again from 18.0 to 22.0 for the same real complaint as the radius
# increase above: at the page's own CONTENT_WIDTH scale-down (666/880),
# 18.0 rendered at only ≈13.6px - legible but genuinely small at normal
# reading size; 22.0 renders at ≈16.65px, matching the comfortable label
# size this session's other diagram pipeline (concept_experience) already
# uses for its own card labels (15-18px).
_DFD_LABEL_SIZE = 22.0


def _layout_dfd(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    """A data_flow_diagram: the same stacked/connected geometry
    _layout_vertical already has hardened (arrows, wrapped edge labels, no
    overlap) - the only real difference is each node's own shape and colour,
    per `node.shape_role` (see _DFD_COLORS): process (a red circle, the
    default and the standard DFD notation for one), external entity (a blue
    sharp-cornered box) or data store (a yellow open-ended box). Not
    numbered like a process/flow_chart's steps - a DFD's nodes are typed
    elements, not ordered steps. Deliberately linear (each node connects
    only to the next) - a genuine feedback/back-edge would need arrows
    weaving back through the stack, which risks crossing or overlapping the
    boxes between them; a real course topic that needs one can still name it
    in an edge label without drawing the loop, or use two adjacent nodes and
    describe the feedback in the surrounding text instead."""
    edge_labels = {(e.source, e.target): e.label for e in edges}
    label_by_id = {n.id: n.label for n in nodes if n.id}
    box_w = CANVAS_WIDTH - 2 * MARGIN
    gap = 60.0
    x = MARGIN
    y = top
    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    # Diagram-correctness audit: an edge label used to be drawn directly on
    # its own connector - the user explicitly said they don't want text on
    # the arrow at all. Collected here instead and rendered as a plain
    # numbered Key list below the diagram (see _layout_standard_flowchart's
    # identical fix for the same complaint).
    key_entries: list[tuple[str, str, str]] = []

    previous_bottom: float | None = None
    for index, node in enumerate(nodes):
        if previous_bottom is not None:
            mid_x = x + box_w / 2
            elements.append(
                f'<line x1="{mid_x:.1f}" y1="{previous_bottom:.1f}" x2="{mid_x:.1f}" '
                f'y2="{y - 4:.1f}" stroke="{theme.accent_color}" stroke-width="2" '
                f'marker-end="url(#diagram-arrow)"/>'
            )
            key = (nodes[index - 1].id, node.id)
            label = edge_labels.get(key, "").strip()
            if label:
                key_entries.append((
                    "", f"{label_by_id.get(key[0], '')} → {label_by_id.get(key[1], '')}", label,
                ))

        role = node.shape_role.strip().lower()
        colors = _DFD_COLORS.get(role, _DFD_COLORS[""])
        if role in ("entity", "store"):
            svg, height = _node_block(
                node, x=x, y=y, width=box_w, theme=theme,
                box_shape="sharp" if role == "entity" else "store", colors=colors,
            )
            elements.append(svg)
        else:
            # A process circle used to be drawn at a FIXED `_DFD_PROCESS_R`
            # via `_fit_boxed_text`, which shrank the font to its floor and
            # then still had to character-break mid-word and ellipsis-
            # truncate any label longer than two or three short words (a
            # real, confirmed bug on a generated course: "Student
            # submission (minimal, CI-runnable)" rendered as "Student /
            # submissio / n / (minimal,…"). `_circle_node` is the same
            # "never truncates, grows past its minimum radius instead"
            # shape every ring/mesh node already uses - sizing is computed
            # first so `cy` can be placed from the REAL (possibly grown)
            # radius, not the fixed minimum. `_DFD_LABEL_SIZE` (see its own
            # comment on why this kind can safely sit well above the bare
            # RING_LABEL_SIZE floor other ring kinds share), not the old
            # 13.0 `_fit_boxed_text` base_size - a real, confirmed
            # regression that fix itself introduced: labels stopped
            # truncating but came out too small to read.
            sizing = _circle_node_size(node.label, min_radius=_DFD_PROCESS_R, font_size=_DFD_LABEL_SIZE)
            radius = sizing[1]
            cy = y + radius
            fill, stroke = colors
            svg, radius = _circle_node(
                node.label, cx=x + box_w / 2, cy=cy, theme=theme, number="", fill=fill, stroke=stroke,
                min_radius=_DFD_PROCESS_R, font_size=_DFD_LABEL_SIZE, detail=node.detail, sizing=sizing,
            )
            elements.append(svg)
            height = radius * 2
        previous_bottom = y + height
        y = previous_bottom + gap

    total_height = y - gap - top if nodes else 0.0
    if key_entries:
        key_rows, key_h = _key_table_rows(key_entries, top=top + total_height + 24.0, width=box_w, theme=theme)
        elements.extend(key_rows)
        total_height += 24.0 + key_h
    return elements, total_height


def _swimlane_rows(nodes: list[DiagramNode], edges: list[DiagramEdge]) -> dict[str, int]:
    """Each node's row = 1 + the furthest (longest-path) predecessor's own
    row, 0 for a node with none - the standard DAG "layering" rule, so a
    node is always drawn after everything that feeds into it, however many
    hops away. Guarded against a cycle (shouldn't occur in a real swimlane,
    but this must never hang even on a malformed one) by treating a node
    already being resolved as row 0 rather than recursing into it again.
    Once every row is set, nodes sharing both a lane AND a row (parallel
    branches within one lane at the same step) are bumped down one row at a
    time until each lane has at most one node per row - the only thing that
    would otherwise still be able to overlap."""
    by_id = {n.id: n for n in nodes if n.id}
    in_edges: dict[str, list[str]] = {}
    for edge in edges:
        if edge.source in by_id and edge.target in by_id:
            in_edges.setdefault(edge.target, []).append(edge.source)

    rows: dict[str, int] = {}

    def resolve(nid: str, visiting: set[str]) -> int:
        if nid in rows:
            return rows[nid]
        if nid in visiting:
            rows[nid] = 0
            return 0
        visiting.add(nid)
        preds = [p for p in in_edges.get(nid, []) if p in by_id]
        row = 0 if not preds else 1 + max(resolve(p, visiting) for p in preds)
        visiting.discard(nid)
        rows[nid] = row
        return row

    for node in nodes:
        if node.id:
            resolve(node.id, set())

    claimed: set[tuple[str, int]] = set()
    for node in nodes:
        if not node.id:
            continue
        lane = node.lane.strip() or "General"
        row = rows[node.id]
        while (lane, row) in claimed:
            row += 1
        claimed.add((lane, row))
        rows[node.id] = row

    return rows


_LANE_HEADER_H = 52.0
# Diagram-correctness audit follow-up: this call site passed a bare 14.5
# literal instead of one of the module's `_XXX_LABEL_SIZE` constants, so
# the systemic font-size pass above (which raised those constants to clear
# this module's own >=14px post-scale readability target, raw >=18.5 - see
# LABEL_SIZE's docstring) missed it. Same target, same fix.
_LANE_HEADER_LABEL_SIZE = 19.0
_LANE_COLORS = [
    ("#dbeafe", "#1d4ed8"),  # blue
    ("#e2e8f0", "#475569"),  # slate/gray
    ("#fed7aa", "#c2410c"),  # orange
    ("#dcfce7", "#15803d"),  # green
    ("#fbcfe8", "#be185d"),  # pink
]


# How far past (or before) a swimlane's own lane columns the vertical
# "rail" a rerouted edge travels down sits - see `_layout_swimlane`'s own
# comment on the real, confirmed bug this geometry fixes (a skip/back edge
# drawn as a straight line through an intervening row's node and text).
_SWIMLANE_RAIL_RESERVE = 70.0

# The least a swimlane's own body width (`lane_w - 20`, see `_node_block`'s
# own 20px side inset) can be and still wrap a normal one-to-two-sentence
# node detail onto a readable few lines - see `_layout_swimlane`'s own
# comment on the real, confirmed bug (a 5-lane diagram squeezed to ~140px
# lanes) this floor, applied to the diagram's own CANVAS width rather than
# just its lane width, fixes.
_MIN_SWIMLANE_LANE_W = 210.0

# The most this diagram's own canvas can widen to and still clear
# app.services.diagram_render_qa's own readability floor once displayed at
# the page's real content width - see `_layout_swimlane`'s own comment on
# this cap, right where it's applied.
_MAX_SWIMLANE_CANVAS_W = 1100.0


def _segment_crosses_any_box(
    x1: float, y1: float, x2: float, y2: float, boxes: list[tuple[float, float, float, float]], *, inset: float = 2.0
) -> bool:
    """Whether the straight segment (x1,y1)-(x2,y2) passes through the
    interior of any of `boxes` (each (x0,y0,x1,y1)), shrunk by `inset` on
    every side so a segment that merely grazes a box's outer boundary
    (the normal, legitimate case right at its OWN source/target box, which
    callers exclude from `boxes` before calling this) never false-
    -positives. Samples the segment every ~3px, with a 2px inset - a
    FINER step and a SMALLER inset than app.services.diagram_render_qa's
    own `edge_crosses_node` check (4px step, 3px inset: see its
    `_EDGE_SAMPLE_STEP`/`_NODE_INSET`), so this pre-render check is
    strictly more sensitive - a real, confirmed gap at matching
    (6px, 4px) settings let a cross-lane diagonal graze past a box's
    corner between two samples that this check approved, which the
    real, finer post-render check still caught. Deliberately asymmetric:
    a layout this check passes is GUARANTEED to pass that one too; the
    reverse isn't promised, but costs nothing here (a rare, harmless
    extra reroute, never a missed one)."""
    dist = max(math.hypot(x2 - x1, y2 - y1), 1.0)
    steps = max(int(dist / 3.0), 1)
    for i in range(steps + 1):
        t = i / steps
        px, py = x1 + (x2 - x1) * t, y1 + (y2 - y1) * t
        for bx0, by0, bx1, by1 in boxes:
            if bx0 + inset <= px <= bx1 - inset and by0 + inset <= py <= by1 - inset:
                return True
    return False


def _layout_swimlane(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A swimlane: one coloured-header column per distinct `node.lane`
    (lanes appear left to right in the order first seen). Nodes are grouped
    into ROWS - step 0 is whichever node(s) have no incoming edge, step N is
    1 + the furthest predecessor's own step (see `_swimlane_rows`) - so a
    node in one lane lines up with whatever's happening in every other lane
    at that same point in the process, with an empty gap in a lane that
    isn't doing anything that step - the standard swimlane reading. An edge
    between two rows right next to each other (or two nodes in the same
    row) is drawn as a direct box-to-box connector via _shorten_to_box_edge
    (the same mechanism er_diagram/concept_map already use) - safe, because
    nothing else is ever drawn in the gap strip between two consecutive
    rows. A "skip" edge (a decision's quick-exit past the very next step, a
    loop back to an earlier one) is NOT: a real, confirmed bug - a straight
    line from a row-0 node clear to a row-2 node, in the same lane, ran
    directly through the row-1 node's own box AND text sitting right
    between them on that same vertical line (the "arrow on text" defect
    class). Each edge is checked post-layout with `_segment_crosses_any_
    box` (mirroring app.services.diagram_render_qa's own point-sampling
    edge_crosses_node check) and only a genuinely clear one keeps the
    direct line; a crossing one reroutes out of its own row's clear gap
    strip, along a vertical rail past every lane, then back in through the
    target row's own gap strip - never through any row's own node band,
    whatever lane either end is in (see the rail-routing block below)."""
    lanes: list[str] = []
    for node in nodes:
        lane = node.lane.strip() or "General"
        if lane not in lanes:
            lanes.append(lane)
    if not lanes:
        return [], CANVAS_WIDTH, 0.0

    # A real, confirmed bug independent of everything else in this
    # function: this diagram's own width used to always be the fixed,
    # shared `CANVAS_WIDTH` (880px) no matter how many lanes it had, so
    # a 4-5 lane swimlane (one real generated course had 5: Client, DNS,
    # CDN Edge, Origin, Monitoring) squeezed each lane into ~140px, forcing
    # every node's own detail sentence to wrap across many lines - the
    # resulting diagram measured a genuine 880x2372 (height 2.7x its own
    # width). Embedded on a page, the page-fit scaler then had to shrink
    # that already-narrow width even further to make the extreme height
    # fit - exactly the "doesn't fill the page, text is tiny, arrows look
    # bad" complaint. The fix: widen the CANVAS, like `hierarchy`/
    # `concept_map`/`er_diagram` already do for their own content-driven
    # reasons (see their own `canvas_w = max(CANVAS_WIDTH, ...)` lines) -
    # every lane keeps at least `_MIN_SWIMLANE_LANE_W` of real body width,
    # so a many-lane swimlane renders WIDE (its natural, legible shape)
    # instead of TALL. A 2-3 lane swimlane is unaffected (already fits
    # comfortably within CANVAS_WIDTH, so `max(...)` keeps the old width).
    #
    # Capped at `_MAX_SWIMLANE_CANVAS_W`, though: a canvas widened without
    # limit would eventually fail app.services.diagram_render_qa's own
    # `readability_issues` check - a diagram's text is baked into its SVG,
    # so once this is scaled down to the page's real ~666px content width,
    # a canvas much past this cap would shrink the node label (drawn at
    # LABEL_SIZE=19.0 - see `_node_block`) below the 11px readability
    # floor (666 * 19.0 / 11.0 ~= 1150px; this cap leaves real margin
    # under that line). Past this many lanes, lane width shrinks back
    # toward the old per-lane floor just below - a bounded trade-off
    # (reads less spacious, never unreadable), same philosophy as every
    # other width-vs-legibility floor in this module.
    lane_gap = 20.0
    min_total_w = len(lanes) * _MIN_SWIMLANE_LANE_W + (len(lanes) - 1) * lane_gap
    canvas_w = max(CANVAS_WIDTH, min(min_total_w + 2 * MARGIN, _MAX_SWIMLANE_CANVAS_W))

    rows = _swimlane_rows(nodes, edges)
    rows_grouped: dict[int, list[DiagramNode]] = {}
    for node in nodes:
        if node.id:
            rows_grouped.setdefault(rows[node.id], []).append(node)

    def _place(reserve_rail: bool) -> tuple[
        dict[str, float], float, dict[str, tuple[float, float, float, float]], list[str],
        dict[int, tuple[float, float]], float,
    ]:
        # `_SWIMLANE_RAIL_RESERVE` of blank margin is reserved on the right
        # ONLY when at least one edge actually needs the rail (checked
        # below) - an ordinary swimlane with no skip/back edges keeps its
        # lanes at their full, un-shrunk width.
        total_w = canvas_w - 2 * MARGIN - (_SWIMLANE_RAIL_RESERVE if reserve_rail else 0.0)
        lane_w = max((total_w - lane_gap * (len(lanes) - 1)) / len(lanes), 140.0)
        body_top = top + _LANE_HEADER_H + 24.0
        lane_x: dict[str, float] = {}
        x = MARGIN
        for lane in lanes:
            lane_x[lane] = x
            x += lane_w + lane_gap
        positions: dict[str, tuple[float, float, float, float]] = {}
        node_w = lane_w - 20.0
        node_elements: list[str] = []
        row_bounds: dict[int, tuple[float, float]] = {}
        y = body_top
        for row_index in sorted(rows_grouped):
            row_height = 0.0
            row_top = y
            for node in rows_grouped[row_index]:
                lane = node.lane.strip() or "General"
                node_x = lane_x[lane] + 10.0
                svg, height = _node_block(node, x=node_x, y=y, width=node_w, theme=theme)
                node_elements.append(svg)
                positions[node.id] = (node_x + node_w / 2, y + height / 2, node_w, height)
                row_height = max(row_height, height)
            row_bounds[row_index] = (row_top, row_top + row_height)
            # A rerouted edge's own horizontal leg runs through this gap
            # (see `_gap_y` below), at least `_BORDER_CLEARANCE` (12px)
            # from both neighbouring rows' borders - the ordinary 24px gap
            # leaves only an exact 12.0px midpoint, right on (and, after
            # floating-point rounding, sometimes just under) that
            # clearance - a real, confirmed false-positive `edge_collinear_
            # with_node_border` hit. 40px only when a rail is actually in
            # use (reserve_rail) leaves a genuine 16px safe band in the
            # middle - enough room for several simultaneous reroutes
            # through the same gap to stack a few px apart (see `_gap_y`'s
            # own spreading) without any pair reading as on the same line
            # (`shared_edge_segment`, another real, confirmed case: a dense
            # swimlane with several back-edges converging on the same gap
            # all landing on its exact literal midpoint). Every ordinary
            # swimlane's spacing stays exactly as before.
            y += row_height + (40.0 if reserve_rail else 24.0)
        return lane_x, lane_w, positions, node_elements, row_bounds, y

    def _needs_rail(positions: dict[str, tuple[float, float, float, float]]) -> bool:
        boxes_by_id = {
            nid: (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2) for nid, (cx, cy, w, h) in positions.items()
        }
        for edge in edges:
            a, b = positions.get(edge.source), positions.get(edge.target)
            if not a or not b:
                continue
            start, end = _shorten_to_box_edge((a[0], a[1]), (b[0], b[1]), w1=a[2], h1=a[3], w2=b[2], h2=b[3])
            other = [box for nid, box in boxes_by_id.items() if nid not in (edge.source, edge.target)]
            if _segment_crosses_any_box(start[0], start[1], end[0], end[1], other):
                return True
        return False

    lane_x, lane_w, positions, node_elements, row_bounds, y = _place(reserve_rail=False)
    if _needs_rail(positions):
        lane_x, lane_w, positions, node_elements, row_bounds, y = _place(reserve_rail=True)
    boxes_by_id = {
        nid: (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2) for nid, (cx, cy, w, h) in positions.items()
    }

    sorted_rows = sorted(row_bounds)
    row_order = {r: i for i, r in enumerate(sorted_rows)}
    rail_x = canvas_w - MARGIN - _SWIMLANE_RAIL_RESERVE / 2
    placed_rails: list[tuple[float, float, float]] = []
    # A GLOBAL counter, one per rerouted edge (not per node/side): every
    # reroute gets its own offset magnitude+sign combination
    # (30,-30,46,-46,62,...), so no two reroutes' own stub columns ever
    # land at the same absolute x - a real, confirmed `shared_edge_segment`
    # case when two DIFFERENT nodes (a single-lane swimlane means every
    # node shares the same column x) each independently started counting
    # from the same per-node offset and collided. Always starting at 30
    # (never 0) also means a reroute's own stub never lands exactly on an
    # ordinary straight-through edge's own centre-of-box landing point -
    # the `duplicate_arrowhead_side` case this also fixes.
    _reroute_index = 0

    def _reroute_offset(max_offset: float) -> float:
        nonlocal _reroute_index
        n = _reroute_index
        _reroute_index += 1
        # +22 per step (not +16): two same-signed offsets two apart in
        # this sequence (e.g. -30 then -52) must clear app.services.
        # diagram_render_qa's own 20px _DUPLICATE_LANDING_TOLERANCE from
        # EACH OTHER too, since both could legitimately land on the same
        # node's same side (confirmed real case at the old +16 step: two
        # landings only 16px apart on one node's top side).
        magnitude = min(30.0 + 22.0 * (n // 2), max_offset)
        sign = -1.0 if n % 2 == 0 else 1.0
        return sign * magnitude

    # How many reroutes have already been routed through a given physical
    # gap strip - keyed by the EARLIER row's sorted-order index, since a
    # gap between row k and row k+1 is the same physical space whether a
    # caller reaches it via that earlier row's "after" side or the later
    # row's "before" side (both must share one counter, not two, or two
    # calls could each independently pick the same literal midpoint).
    _gap_usage: dict[int, int] = {}

    def _gap_y(row_idx: int, *, prefer_after: bool) -> float:
        k = row_order[row_idx]
        if prefer_after and k + 1 < len(sorted_rows):
            gap_id, lo, hi = k, row_bounds[row_idx][1], row_bounds[sorted_rows[k + 1]][0]
        elif not prefer_after and k - 1 >= 0:
            gap_id, lo, hi = k - 1, row_bounds[sorted_rows[k - 1]][1], row_bounds[row_idx][0]
        elif k + 1 < len(sorted_rows):
            gap_id, lo, hi = k, row_bounds[row_idx][1], row_bounds[sorted_rows[k + 1]][0]
        elif k - 1 >= 0:
            gap_id, lo, hi = k - 1, row_bounds[sorted_rows[k - 1]][1], row_bounds[row_idx][0]
        else:
            return row_bounds[row_idx][1] + 12.0
        # Clearance-safe sub-band: `_BORDER_CLEARANCE` (12px) plus 1px
        # margin from BOTH neighbouring rows' real borders.
        safe_lo, safe_hi = lo + 13.0, hi - 13.0
        if safe_hi <= safe_lo:
            return (lo + hi) / 2
        n = _gap_usage.get(gap_id, 0)
        _gap_usage[gap_id] = n + 1
        center = (safe_lo + safe_hi) / 2
        if n == 0:
            return center
        # Spreads subsequent uses of the SAME gap a few px apart within
        # the safe band - comfortably more than app.services.diagram_
        # render_qa's own 1px `_COLLINEAR_TOLERANCE` for "running along the
        # same line", so no two reroutes through one gap ever register as
        # `shared_edge_segment`, while every one of them still stays
        # within the safe band's own border clearance.
        step = min(4.0 * ((n + 1) // 2), (safe_hi - safe_lo) / 2)
        sign = -1.0 if n % 2 == 1 else 1.0
        return center + sign * step

    edge_elements: list[str] = []
    label_by_id = {n.id: n.label for n in nodes if n.id}
    # Diagram-correctness audit: edge labels used to be drawn directly
    # beside each connector - a real, confirmed complaint (several labels,
    # e.g. two separate "Identity events" edges both converging on the same
    # Audit/Logging node from adjacent lanes, stacked directly on top of
    # each other, and the user explicitly said they don't want text on the
    # arrow at all). Every labelled edge's meaning is collected into
    # `key_entries` instead and rendered as a plain numbered Key list below
    # the diagram (the same `_key_table_rows` component the ring/wheel
    # kinds already use) - never drawn on or beside the connector itself.
    key_entries: list[tuple[str, str, str]] = []
    # A real, confirmed bug independent of the crossing fix above: a
    # reciprocal pair (A->B drawn, then later B->A between the same two
    # adjacent nodes - a request/response or verify/token round-trip, a
    # genuinely common swimlane shape) used to draw as two perfectly
    # overlapping opposite-direction lines along the exact same segment,
    # reading as a single confused double-headed arrow rather than two
    # distinct relationships. A first fix rotated the second direction's
    # own EXIT ANGLE - but two lines sharing both endpoints and diverging
    # only in angle are two chords of the same circle: they still cross
    # each other right in the middle, drawing a narrow bowtie/X rather
    # than two distinct relationships (confirmed visually: a dense
    # swimlane's request/response pairs, e.g. Order Service <-> Payment
    # Service, rendered as a crossed X between the boxes). A second fix
    # shifted the already-computed exit POINT sideways instead - genuinely
    # parallel, no more crossing, but a real, confirmed regression of its
    # own: moving the landing point away from where a straight ray from
    # the box's true centre would naturally exit can walk it around a
    # rectangle's CORNER, so the straight segment INTO that moved point
    # clips back through the box's own interior before ever reaching it
    # (caught by app.services.diagram_render_qa's own, more literal
    # edge_crosses_node check, which trims only a small fixed radius
    # around the edge's literal endpoint - not "whichever box owns this
    # id" the way this function's own internal pre-check does). Keeping
    # BOTH endpoints exactly as `_shorten_to_box_edge` already computed
    # them (known-safe, unchanged from the original single-line case) and
    # only bowing the curve's own MIDDLE to one side - never moving where
    # it actually touches either box - sidesteps both failure modes at
    # once: never crosses the first line (a bow deviates to only one
    # side of the straight chord they share), and never re-enters a box
    # near its own corner (the endpoints themselves never move).
    reciprocal_drawn: set[tuple[str, str]] = set()
    for edge in edges:
        a = positions.get(edge.source)
        b = positions.get(edge.target)
        if not a or not b:
            continue
        pair_key = tuple(sorted((edge.source, edge.target)))
        start, end = _shorten_to_box_edge((a[0], a[1]), (b[0], b[1]), w1=a[2], h1=a[3], w2=b[2], h2=b[3])
        bow_ctrl: tuple[float, float] | None = None
        if pair_key in reciprocal_drawn:
            mx, my = (start[0] + end[0]) / 2, (start[1] + end[1]) / 2
            dx, dy = end[0] - start[0], end[1] - start[1]
            dist = max(math.hypot(dx, dy), 1.0)
            ux, uy = dx / dist, dy / dist
            bow = min(18.0, dist * 0.2)
            bow_ctrl = (mx - uy * bow, my + ux * bow)
        reciprocal_drawn.add(pair_key)
        other = [box for nid, box in boxes_by_id.items() if nid not in (edge.source, edge.target)]
        if bow_ctrl is not None:
            waypoints = [start] + [
                (
                    (1 - t) ** 2 * start[0] + 2 * (1 - t) * t * bow_ctrl[0] + t**2 * end[0],
                    (1 - t) ** 2 * start[1] + 2 * (1 - t) * t * bow_ctrl[1] + t**2 * end[1],
                )
                for t in (0.17, 0.33, 0.5, 0.67, 0.83)
            ] + [end]
            crosses = any(
                _segment_crosses_any_box(p0[0], p0[1], p1[0], p1[1], other)
                for p0, p1 in zip(waypoints, waypoints[1:])
            )
        else:
            crosses = _segment_crosses_any_box(start[0], start[1], end[0], end[1], other)
        if crosses:
            source_row, target_row = rows.get(edge.source, 0), rows.get(edge.target, 0)
            forward = target_row >= source_row
            offset = _reroute_offset(min(a[2], b[2]) / 2 - 15.0)
            sx = a[0] + offset
            sy = a[1] + (a[3] / 2 if forward else -a[3] / 2)
            tx = b[0] + offset
            ty = b[1] + (-b[3] / 2 if forward else b[3] / 2)
            exit_gap = _gap_y(source_row, prefer_after=forward)
            enter_gap = _gap_y(target_row, prefer_after=not forward)
            this_rail_x = rail_x
            y_lo, y_hi = min(exit_gap, enter_gap), max(exit_gap, enter_gap)
            for p_lo, p_hi, p_rail in placed_rails:
                if y_lo < p_hi and p_lo < y_hi:
                    this_rail_x = max(this_rail_x, p_rail + 16.0)
            placed_rails.append((y_lo, y_hi, this_rail_x))
            edge_elements.append(
                f'<path d="M{sx:.1f},{sy:.1f} L{sx:.1f},{exit_gap:.1f} L{this_rail_x:.1f},{exit_gap:.1f} '
                f'L{this_rail_x:.1f},{enter_gap:.1f} L{tx:.1f},{enter_gap:.1f} L{tx:.1f},{ty:.1f}" '
                f'fill="none" stroke="{theme.accent_color}" stroke-width="2" stroke-linejoin="round" '
                f'marker-end="url(#diagram-arrow)"/>'
            )
        elif bow_ctrl is not None:
            edge_elements.append(
                f'<path d="M{start[0]:.1f},{start[1]:.1f} Q{bow_ctrl[0]:.1f},{bow_ctrl[1]:.1f} '
                f'{end[0]:.1f},{end[1]:.1f}" fill="none" stroke="{theme.accent_color}" stroke-width="2" '
                f'marker-end="url(#diagram-arrow)"/>'
            )
        else:
            edge_elements.append(
                f'<line x1="{start[0]:.1f}" y1="{start[1]:.1f}" x2="{end[0]:.1f}" y2="{end[1]:.1f}" '
                f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
            )
        if edge.label.strip():
            key_entries.append((
                "", f"{label_by_id.get(edge.source, '')} → {label_by_id.get(edge.target, '')}",
                edge.label.strip(),
            ))

    max_bottom = y - 24.0 if rows_grouped else (top + _LANE_HEADER_H + 24.0)
    lane_bottom = max_bottom + 16.0

    # Lane backgrounds drawn BEFORE (so they sit visually behind) the
    # header/nodes/edges - a full-height, very light tint of the same
    # lane colour, with a solid divider line between lanes, so a lane's
    # own extent is obvious at a glance no matter how far down the
    # diagram a reader is looking.
    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    for index, lane in enumerate(lanes):
        fill, stroke = _LANE_COLORS[index % len(_LANE_COLORS)]
        lx = lane_x[lane]
        elements.append(
            f'<rect x="{lx:.1f}" y="{top:.1f}" width="{lane_w:.1f}" height="{lane_bottom - top:.1f}" '
            f'fill="{fill}" fill-opacity="0.25" stroke="{stroke}" stroke-opacity="0.5" stroke-width="1"/>'
        )
    for index, lane in enumerate(lanes):
        fill, stroke = _LANE_COLORS[index % len(_LANE_COLORS)]
        lx = lane_x[lane]
        elements.append(
            f'<rect x="{lx:.1f}" y="{top:.1f}" width="{lane_w:.1f}" height="{_LANE_HEADER_H:.1f}" '
            f'rx="8" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )
        elements.append(
            _fit_boxed_text(
                lx + lane_w / 2, top + _LANE_HEADER_H / 2, lane, width=lane_w * 0.85,
                height=_LANE_HEADER_H * 0.65, color=stroke, theme=theme, base_size=_LANE_HEADER_LABEL_SIZE,
            )
        )
    elements.extend(node_elements)
    elements.extend(edge_elements)

    bottom = lane_bottom
    if key_entries:
        key_rows, key_h = _key_table_rows(key_entries, top=bottom + 24.0, width=canvas_w - 2 * MARGIN, theme=theme)
        elements.extend(key_rows)
        bottom += 24.0 + key_h

    return elements, canvas_w, bottom - top


# --- textbook-style ring/wheel (flow_chart/process/cycle, concept_map) ----
# Replaces the old box-and-arrow look for exactly these kinds (see
# render_diagram_svg's own dispatch) with a clean, numbered-circle diagram
# plus a separate Key table for full explanations - no text ever sits on a
# connector line, and a node label never truncates to "…" (see
# _circle_node's own docstring). hierarchy/comparison/er_diagram/
# data_flow_diagram/swimlane/schematic/graph/smart_art are untouched.

# Strips a "Fig. N: " / "Fig. N.M: " caption prefix (see
# app.services.diagram_service._with_figure_caption) before reusing a
# diagram's own title as the ring layout's CENTER circle label - the
# caption itself is already drawn above the canvas; repeating the "Fig. "
# prefix a second time, cramped into a small circle, is just noise.
_FIGURE_PREFIX_RE = re.compile(r"^Fig\.\s*\d+(?:\.\d+)?:\s*")

_WHEEL_SEGMENT_COLORS = [
    ("#bfdbfe", "#1d4ed8"),  # blue
    ("#bbf7d0", "#16a34a"),  # green
    ("#fde68a", "#b45309"),  # amber
    ("#fbcfe8", "#be185d"),  # pink
    ("#ddd6fe", "#6d28d9"),  # purple
    ("#99f6e4", "#0f766e"),  # teal
]

# --- style-aware cycling palette ------------------------------------------
# One shared (fill, stroke) colour cycle for every kind that just needs "a
# different colour per item, no inherent meaning per colour" (a pyramid's
# layers, a matrix's cells, a wheel/mindmap/network's nodes, a chevron/
# staircase/timeline's steps) - as opposed to a kind whose colours carry
# real MEANING (flow_chart's start/process/decision/end, hierarchy's depth,
# balance_comparison's cost/value red-green) which stay their own fixed
# palette regardless of style, unaffected by any of this.
#
# "default" is _WHEEL_SEGMENT_COLORS above, unchanged - every course
# generated before this system existed keeps producing byte-identical
# colours. "vibrant"/"muted" are new, selectable via
# TemplateTheme.diagram_palette. The vibrant strokes are the validated,
# colourblind-safe 8-hue categorical order from this workspace's own
# dataviz skill (references/palette.md) - picked for real, checked hue
# separation, not eyeballed - paired with a lighter tint of each hue as
# the fill, matching this module's existing "pastel fill + saturated
# stroke" convention; "muted" is a softer, lower-saturation professional
# family in the same fill/stroke-pair shape, for formal/corporate content
# that wants less visual energy than the default or vibrant sets.
_CYCLING_PALETTES: dict[str, list[tuple[str, str]]] = {
    "default": _WHEEL_SEGMENT_COLORS,
    "vibrant": [
        ("#cde2fb", "#2a78d6"),  # blue
        ("#fbdbc9", "#eb6834"),  # orange
        ("#c3f0dc", "#1baf7a"),  # aqua
        ("#fbe6b3", "#c98500"),  # yellow (darker stroke step for text contrast)
        ("#fad7e4", "#e87ba4"),  # magenta
        ("#c2e8c2", "#008300"),  # green
        ("#e1dcf8", "#6250d6"),  # violet
        ("#fbd6d6", "#e34948"),  # red
    ],
    "muted": [
        ("#e2e9f0", "#5b7a9d"),  # dusty blue
        ("#e3ece4", "#6b8f71"),  # sage green
        ("#f0e6d8", "#a67c52"),  # warm taupe
        ("#f2e2d8", "#b76e49"),  # terracotta
        ("#e8e4f2", "#7c6f9e"),  # muted lavender
        ("#dcebeb", "#4f7c7c"),  # slate teal
        ("#f2e0e4", "#a65d6e"),  # dusty rose
    ],
    # The reference deck's own navy/orange/gray/gold/blue family (Infographics_
    # template.pptx - confirmed against its own ppt/theme/theme1.xml AND sampled
    # directly off the rendered slides, both agree: 4472C4 blue, ED7D31 orange,
    # A5A5A5 gray, FFC000 gold, 5B9BD5 light blue, with a darker navy 1F3864 for
    # the deck's own header/anchor colour). Darker "stroke" shades are each
    # colour's own standard ~25-35% PowerPoint shade-down of the theme hue, not
    # guessed - same pastel-fill + saturated-stroke pairing convention every
    # other entry here already uses, so contrast/QA stay correct for free.
    "corporate": [
        ("#d6dde6", "#1f3864"),  # navy
        ("#fbe0cc", "#c55a11"),  # orange
        ("#e7e6e6", "#595959"),  # gray
        ("#ffe699", "#bf8f00"),  # gold
        ("#d9e2f3", "#2e5395"),  # blue
        ("#dce6f2", "#2e75b6"),  # light blue
    ],
}


def _cycling_palette(theme: TemplateTheme) -> list[tuple[str, str]]:
    """The (fill, stroke) colour cycle this course's theme selected for
    generically-coloured diagram shapes - see TemplateTheme.diagram_palette
    and _CYCLING_PALETTES' own module docstring. An unset or unrecognised
    value is "default", never an error - this is a cosmetic preference,
    not a required field."""
    return _CYCLING_PALETTES.get(theme.diagram_palette.strip().lower(), _WHEEL_SEGMENT_COLORS)


def _cycling_color(node: DiagramNode, theme: TemplateTheme, index: int) -> tuple[str, str]:
    """(fill, stroke) for a node drawn via the cycling palette above - but
    Edit Visuals (flowchart editor)'s own per-node `color` override always
    wins first, same priority `_node_colors`/`_node_block` already give it
    for box-shaped kinds. Without this, every ring/wheel/cycle-style kind
    (concept_map, pyramid, funnel, radial_mindmap, chevron_process, nested
    shapes, etc. - everywhere `_cycling_palette(theme)[index % ...]` is
    used directly) silently discarded a user's manual colour pick on every
    render, a real, confirmed bug: the colour persisted correctly to the
    spec, but this fixed index-based cycle never looked at it."""
    if _HEX_RE.match(node.color.strip()):
        stroke = node.color.strip()
        return (_tint(stroke), stroke)
    palette = _cycling_palette(theme)
    return palette[index % len(palette)]


def _cycling_color_bold(node: DiagramNode, theme: TemplateTheme, index: int) -> tuple[str, str]:
    """(fill, border) for the rich/dark "badge" treatment every generically-
    coloured kind now shares - the same solid, saturated hue
    `_layout_smart_art_cluster`/`_layout_staircase_cubes` already draw as a
    solid circle/cube fill (this palette's own STROKE half - already a deep,
    validated colour, see _CYCLING_PALETTES), now reused as the box's own
    fill instead of a pale tint, with a further-darkened shade of the same
    hue as its border. Pairs with `_readable_text_colors`, which switches a
    box's label/detail text to white automatically once it sees how dark
    this fill actually is - callers never hand-pick a text colour.

    A manual Edit Visuals per-node `color` override is left exactly as the
    user picked it, never further darkened for the border - every other
    "honour the raw override" path in this module (_node_colors, _node_
    block's own override branch) keeps the user's literal hex intact rather
    than silently re-deriving a different shade of it."""
    _pale, hue = _cycling_color(node, theme, index)
    if _HEX_RE.match(node.color.strip()) and node.color.strip().lower() == hue.lower():
        return hue, hue
    return hue, _shade(hue, toward_black=0.3)


def _circle_node_size(
    label: str, *, min_radius: float, font_size: float
) -> tuple[list[str], float]:
    """The wrapped label lines and the radius a circle needs to hold them -
    split out from `_circle_node` so a caller can learn a node's REAL size
    (label text can grow it past `min_radius` - see `_circle_node`'s own
    docstring) before positions are chosen, e.g. to space nodes around a
    ring far enough apart that two full-sized circles never touch (see
    `_layout_ring_process`'s own neighbour-clearance math, the same
    chord-length approach `_layout_concept_map` already uses for its own
    satellites)."""
    font_size = _scaled_font_size(font_size)
    width_budget = min_radius * 1.55
    # max_lines is deliberately generous (not a small cap like _node_block's
    # low ones, the actual source of the banned "…" cutoff) - wrapped
    # first, UNBOUNDED, so the real line count this label needs is known
    # before the circle is ever sized; a label the writer prompt's own
    # 2-4-word guidance didn't catch (unusually long) widens the wrap
    # budget once and re-wraps, so it grows into a wider, shorter block
    # instead of a tall, narrow column of many short lines - never a
    # truncation, in either pass.
    lines = _wrap(label, font_size=font_size, width=width_budget, max_lines=999, bold=True)
    # Widens and re-wraps once a label needs MORE than 3 lines (4+), not
    # only past 4 lines of the OLD ">4" cap - a real, confirmed visual bug:
    # a label that wrapped into exactly 4 cramped, narrow lines (e.g.
    # "Probes (Ch1 blue, Ch2 red)" at the old `min_radius*1.55` width
    # budget) never lost any text, but read as uncomfortably squeezed.
    # Deliberately NOT lowered to ">2" (tried and reverted): a genuinely
    # common 3-line label (e.g. "Market research and competitive
    # analysis") widened unnecessarily under that threshold, inflating a
    # ring/mesh layout's overall canvas width enough to trip the SEPARATE
    # "text becomes unreadably small once the page scales a too-wide
    # diagram down to its column width" check (diagram_render_qa's
    # text_too_small_after_scaling) - confirmed by three real regression
    # tests (radial_mindmap/network_mesh) failing under ">2" that pass
    # under ">3". 3 clean lines is an acceptable, non-cramped wrap; 4+ is
    # the actual cramped case this threshold exists to catch.
    # A label force-broken mid-word (no hyphen, e.g. "Interpolati" / "on")
    # is ALWAYS wrong, however few lines it produced - a real, confirmed
    # case: a 2-3 word circle label whose one long word ("Interpolation",
    # "differentiation") didn't fit `width_budget` wrapped into exactly 3
    # lines (one a broken word fragment), which sailed straight past the
    # `len(lines) > 3` check above as "not cramped" even though it visibly
    # read as a typo. Checking the LONGEST WORD against this budget's own
    # `chars_per_line` (the same formula `_wrap` uses internally) catches
    # this independently of line count and widens before a break like that
    # can happen, rather than only reacting to how many lines came back.
    chars_per_line = max(int(width_budget / (font_size * _BOLD_RATIO)), 6)
    longest_word = max((len(w) for w in label.split()), default=0)
    too_many_lines = len(lines) > 3
    forced_break = longest_word > chars_per_line
    if too_many_lines or forced_break:
        # The force-break case only needs JUST enough width for its one
        # long word, not the broader `sqrt(len(label))` growth below (tuned
        # for the OTHER case - a label with many short words cramped onto
        # too many lines) - a real, confirmed case: applying that broader
        # formula to a single long word in an otherwise normal 2-3 word
        # label ("Notification Service" on a 6-node network_mesh, where
        # every node shares ONE ring radius sized by the single largest
        # node) over-widened the circle enough to blow the mesh's overall
        # canvas past its own safe-readability width, even though barely
        # more width than the word itself needed would have been enough.
        width_budget = max(width_budget, longest_word * font_size * _BOLD_RATIO + 6.0)
        if too_many_lines:
            width_budget = max(width_budget, (len(label) * font_size * _BOLD_RATIO) ** 0.5 * 9.0)
        lines = _wrap(label, font_size=font_size, width=width_budget, max_lines=999, bold=True)
    text_h = len(lines) * font_size * LINE_HEIGHT
    widest_chars = max((len(line) for line in lines), default=0)
    text_w = widest_chars * font_size * _BOLD_RATIO
    radius = max(min_radius, text_h / 1.15 + 24.0, text_w / 1.55 + 18.0)
    return lines, radius


def _circle_node(
    label: str,
    *,
    cx: float,
    cy: float,
    theme: TemplateTheme,
    number: str,
    fill: str,
    stroke: str,
    min_radius: float = 64.0,
    font_size: float = RING_LABEL_SIZE,
    detail: str = "",
    sizing: tuple[list[str], float] | None = None,
    icon: str = "",
) -> tuple[str, float]:
    """A filled circle with a number badge (or none, for a centre/focal
    node - pass `number=""`) and a short label wrapped inside. Never
    truncates: `_wrap` is called with a generous `max_lines` (unlike
    `_node_block`'s low caps, the actual source of the banned "…" cutoff),
    and the circle's own radius grows past `min_radius` to fit however
    many lines of real label text came back, rather than cutting them -
    the writer prompt already asks for a short (2-4 word) label, so this
    almost never needs to grow in practice, but never silently loses text
    when a label runs long anyway. Returns (svg, the radius actually
    used) so a caller positioning other elements around this node (an
    arrow, a neighbour) works from its real size, not just `min_radius`.

    Wrapped in the same `<g class="diagram-node" tabindex="0" role="group">`
    + `<title>` tooltip + `.diagram-box` inner-element convention every
    other node shape in this module already uses (see `_node_block`) - so
    the existing global hover/focus CSS and keyboard-interactivity actually
    apply to a circle too, not just the old rectangle shapes. `detail`
    (full explanation, also shown unabridged in the Key table below) feeds
    the tooltip even though it's never drawn inside the circle itself.

    `sizing`: a caller that already called `_circle_node_size` itself (to
    plan ring/wheel geometry around this node's REAL size before any
    position was chosen - see `_layout_ring_process`/`_layout_concept_wheel`)
    must pass that exact `(lines, radius)` back in here rather than let
    this call re-derive it from `min_radius`. `_circle_node_size`'s wrap
    width budget scales with `min_radius`, so feeding a GROWN radius back
    in as `min_radius` widens the budget again and can wrap into a
    DIFFERENT, even larger circle than the one geometry was planned
    around - a real, measured bug (a focal/centre label long enough to
    grow past its base radius came out larger when actually drawn than
    the size the surrounding ring had been spaced for, overlapping it).

    `icon`: optional, additive only - a caller that never passes one (every
    existing caller except `_layout_radial_mindmap`) gets byte-for-byte the
    same output as before. When it resolves to a known pictogram
    (`_ICON_DRAWERS`), a small glyph is drawn above the label, sized and
    positioned the same way the `number` badge already is (never both at
    once in practice - no current caller sets both) - the reference
    infographic deck's own recurring "icon inside a labelled circle" look
    (seen across a dozen of its own slide variants), never drawn as a
    second separate badge circle the way `_icon_badge` draws one beside a
    rectangular card, since a circle-within-a-circle reads as cluttered at
    this element's usual size.
    """
    if sizing is not None:
        # `sizing` came from a caller's own `_circle_node_size(..., font_size=
        # font_size)` call, which scales that SAME nominal `font_size`
        # internally - read `_scaled_font_size` here too (applying the scale
        # to the original nominal value a second time, not re-scaling an
        # already-scaled one) so this function's own label-position math
        # (`label_center_y`, `badge_y` below) agrees with the font the
        # `lines`/`radius` were actually computed at. Passing the already-
        # scaled value into `_circle_node_size` below instead would scale it
        # TWICE.
        lines, radius = sizing
        font_size = _scaled_font_size(font_size)
    else:
        lines, radius = _circle_node_size(label, min_radius=min_radius, font_size=font_size)
        font_size = _scaled_font_size(font_size)

    tooltip = label.strip()
    if detail.strip():
        tooltip = f"{tooltip} — {detail.strip()}" if tooltip else detail.strip()
    # Number badge/icon/label all sit ON TOP of this circle's own `fill`,
    # so all three need to react to how dark that fill actually is (see
    # _node_block's identical reasoning) - otherwise a caller that hands in
    # a bold, dark `fill` (see _cycling_color_bold) gets an invisible
    # same-colour number/icon rather than a readable one.
    label_color, _detail_color = _readable_text_colors(fill, theme)
    parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
    parts.append(
        f'<circle class="diagram-box" cx="{cx:.1f}" cy="{cy:.1f}" r="{radius:.1f}" '
        f'fill="{fill}" stroke="{stroke}" stroke-width="2.5"/>'
    )
    label_center_y = cy + font_size * 0.32
    if number:
        label_center_y = cy - font_size * 0.2
        # The badge's gap above the label used to be a fixed `cy -
        # radius*0.46` regardless of how many lines the label actually
        # wrapped onto - a real, confirmed bug: a longer label wrapped
        # onto 3-4 lines pushes its own first line's baseline UP (see
        # `label_top_y` below), while the badge stayed put, so the two
        # crowded together with almost no visible gap. Deriving `badge_y`
        # from the label's own top edge (never above the fixed fraction,
        # only lower when the label needs more room) keeps a constant,
        # real gap regardless of line count.
        label_top_y = label_center_y - (len(lines) - 1) * font_size * LINE_HEIGHT / 2 - font_size * 0.8
        badge_y = min(cy - radius * 0.46, label_top_y - 14.0)
        parts.append(
            f'<text x="{cx:.1f}" y="{badge_y:.1f}" font-size="14" font-weight="800" '
            f'fill="{label_color}" text-anchor="middle" font-family="{escape(theme.font_family)}">'
            f"{escape(number)}</text>"
        )
    resolved_icon = _ICON_DRAWERS.get(icon.strip().lower().replace(" ", "_").replace("-", "_")) if icon else None
    if resolved_icon and not number:
        # Same "derive the gap from the label's own top edge" approach the
        # `number` branch above already uses, not a fixed offset - a label
        # that wraps onto 3 lines pushes its own top edge up just as far
        # here as it does there.
        label_center_y = cy - font_size * 0.35
        label_top_y = label_center_y - (len(lines) - 1) * font_size * LINE_HEIGHT / 2 - font_size * 0.8
        icon_r = min(radius * 0.26, 17.0)
        icon_cy = min(cy - radius * 0.44, label_top_y - icon_r - 10.0)
        parts.append(_draw_icon(icon, cx=cx, cy=icon_cy, r=icon_r, color=label_color))
    label_svg, label_h = _text(
        cx,
        label_center_y - (len(lines) - 1) * font_size * LINE_HEIGHT / 2,
        lines,
        font_size=font_size,
        weight=700,
        color=label_color,
        font_family=theme.font_family,
        anchor="middle",
    )
    parts.append(label_svg)
    group = f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>'
    return group, radius


def _curved_connector(
    x1: float, y1: float, x2: float, y2: float, *, cx: float, cy: float, theme: TemplateTheme,
    hub_radius: float = 0.0,
) -> str:
    """An arrow from one ring/wheel node to the next, bowed gently outward
    from the ring's own centre (cx, cy) - never a straight line (reads as
    flatter, more "textbook" than `_layout_cycle`'s old straight
    connectors) and never carries a label (the "no text on arrows" rule -
    an edge's own `label`, if the model set one, isn't drawn here at all;
    the Key table below is where any such context belongs instead).

    `hub_radius`, when given (`_layout_ring_process`'s only caller that can
    draw a real centre circle - see that function's own `center_sizing`),
    is the actual drawn radius of that centre circle - only used to widen
    the bow in the degenerate antipodal case just below; every other
    caller leaves it at 0.0 and gets byte-for-byte the old behaviour."""
    mx, my = (x1 + x2) / 2, (y1 + y2) / 2
    dx, dy = mx - cx, my - cy
    dist = math.hypot(dx, dy)
    # Scales down for a short chord (nodes placed close together, a dense
    # ring) - a fixed 22px bow could swing the curve's midpoint back
    # toward a tightly-packed neighbour it was never meant to approach;
    # capped at 22px so a normal, spacious ring looks exactly as before.
    chord = math.hypot(x2 - x1, y2 - y1)
    bow = min(22.0, chord * 0.18)
    if dist < 1.0:
        # Real, confirmed bug: two nodes sitting on exactly opposite sides
        # of the ring's own centre (the only reachable case for a 2-node
        # flow_chart/process landing on the "ring" alt style, since its
        # only two nodes are placed 180 degrees apart) make the chord's own
        # midpoint fall right ON the centre, so there is no "away from
        # centre" direction left to bow toward - dx/dy collapsed to ~0, and
        # the old `max(dist, 1.0)` floor let the control point default
        # straight to the centre point itself, drawing the connector
        # directly through the hub circle instead of around it. Bowing
        # perpendicular to the chord instead (either side is equally
        # valid - this one is simply deterministic) keeps the curve a real
        # curve in this degenerate case too.
        chord_safe = max(chord, 1.0)
        dx, dy = -(y2 - y1) / chord_safe, (x2 - x1) / chord_safe
        dist = 1.0
        if hub_radius > 0:
            # A quadratic bezier's own closest approach to the chord's
            # midpoint (exactly where the hub sits here) is HALF the
            # control point's own offset from that midpoint - see the
            # standard (P0 + 2*P1 + P2) / 4 midpoint formula. So clearing
            # a real hub circle of this radius needs roughly double its
            # radius of bow, not the small 22px decorative default above.
            bow = max(bow, 2.0 * (hub_radius + 16.0))
    else:
        dist = max(dist, 1.0)
    ctrl = (mx + dx / dist * bow, my + dy / dist * bow)
    return (
        f'<path d="M{x1:.1f},{y1:.1f} Q{ctrl[0]:.1f},{ctrl[1]:.1f} {x2:.1f},{y2:.1f}" '
        f'fill="none" stroke="{theme.accent_color}" stroke-width="2.5" marker-end="url(#diagram-arrow)"/>'
    )


#  Status-badge keyword classification for a Key table row's condition text
#  (decision_tree's "If {edge.label}: leads to {child}" rows - see
#  _layout_decision_tree's own "no text on arrows, a Key row instead" rule
#  above). Deliberately narrow, whole-word matching only - a label that
#  merely CONTAINS one of these as a substring of a longer word (e.g. a
#  node genuinely named "Disallowed" or "Allowance") must never get
#  mis-classified, so this never does a loose substring check.
_STATUS_BADGE_POSITIVE_WORDS = {"yes", "true", "allow", "allowed", "approved", "pass", "ok"}
_STATUS_BADGE_NEGATIVE_WORDS = {"no", "false", "deny", "denied", "rejected", "fail", "blocked"}


def _status_badge_kind(text: str) -> str:
    """"positive" (green), "negative" (red), or "" (no real status
    semantics - the overwhelming majority of real decision labels, e.g.
    "if cache hit" or a numeric threshold, which must keep today's plain
    numbered-key look, never a guessed colour)."""
    word = text.strip().strip(":").strip().lower()
    if word in _STATUS_BADGE_POSITIVE_WORDS:
        return "positive"
    if word in _STATUS_BADGE_NEGATIVE_WORDS:
        return "negative"
    return ""


# (fill, stroke, text) - only ever used for a Key row whose condition text
# unambiguously named a yes/no-style outcome (see _status_badge_kind above).
_STATUS_BADGE_COLORS = {
    "positive": ("#dcfce7", "#16a34a", "#166534"),
    "negative": ("#fee2e2", "#dc2626", "#991b1b"),
}


def _status_badge_pill(cx_left: float, cy: float, label: str) -> str:
    """A small pill badge (e.g. "YES"/"ALLOW") in place of the Key table's
    plain "1. "/"- " prefix, for a row whose condition is a real yes/no-
    style outcome - the semantic ALLOW/DENY/YES/NO status badge look a
    real textbook decision-flow diagram uses, reusing this module's own
    shadow/sheen polish (see _SHADOW_FILTER_ID) for consistency with every
    other badge/box this file now draws. Returns (svg, width) so the
    caller can reserve exactly the room this pill actually used."""
    fill, stroke, text_color = _STATUS_BADGE_COLORS[_status_badge_kind(label)]
    text = label.strip().upper()
    pill_w = max(44.0, len(text) * 7.2 + 16.0)
    pill_h = 20.0
    x = cx_left
    y = cy - pill_h / 2
    return (
        f'<rect x="{x:.1f}" y="{y:.1f}" width="{pill_w:.1f}" height="{pill_h:.1f}" rx="{pill_h / 2:.1f}" '
        f'fill="{fill}" stroke="{stroke}" stroke-width="1.5" filter="url(#{_SHADOW_FILTER_ID})"/>'
        f'<text x="{x + pill_w / 2:.1f}" y="{cy + 4.0:.1f}" font-size="11" font-weight="700" '
        f'fill="{text_color}" text-anchor="middle">{escape(text)}</text>'
    ), pill_w


def _key_table_rows(
    entries: list[tuple[str, str, str]] | list[tuple[str, str, str, str]],
    *,
    top: float,
    width: float,
    theme: TemplateTheme,
    row_gap_scale: float = 1.0,
) -> tuple[list[str], float]:
    """The full explanation for each ring/wheel node, moved OUT of the
    diagram itself into a plain, textbook-style key below it - one row per
    entry, `(number-or-"" , label, detail)`, or `(number-or-"", label,
    detail, status_kind)` - the optional 4th element, only ever non-empty
    for decision_tree's yes/no-style condition rows (see
    _status_badge_kind), swaps the plain "1. "/"- " text prefix for a real
    coloured status-badge pill; every existing 3-tuple caller is completely
    unaffected. Every line wraps generously (`_wrap`'s own `max_lines` set
    high) rather than ever truncating - the single reason this table
    exists at all is so a node's full explanation has somewhere to go that
    ISN'T a cramped circle. `row_gap_scale` (see _layout_ring_process's own
    docstring) only compacts the whitespace BETWEEN rows - text size and
    content are exactly as legible compacted as not."""
    # Diagram-correctness audit: `detail_font`'s 12.0 rendered at ~9.08px
    # post-scale - genuinely serious here, since this detail text IS the
    # node's full explanation (see this function's own docstring: "the
    # single reason this table exists at all"), not a minor caption.
    # Raised to clear this module's own >=12px detail-line target (raw
    # >=15.9 - see LABEL_SIZE's docstring).
    row_font, detail_font = _scaled_font_size(KEY_TABLE_LABEL_SIZE), _scaled_font_size(16.0)
    elements: list[str] = [
        f'<line x1="{MARGIN:.1f}" y1="{top:.1f}" x2="{MARGIN + width:.1f}" y2="{top:.1f}" '
        f'stroke="{theme.border_color}" stroke-width="1"/>'
    ]
    y = top + 24.0 * row_gap_scale
    for entry in entries:
        number, label, detail = entry[0], entry[1], entry[2]
        condition_text = entry[3] if len(entry) > 3 else ""
        if not label.strip():
            continue
        text_x = MARGIN
        if condition_text and _status_badge_kind(condition_text):
            pill_svg, pill_w = _status_badge_pill(MARGIN, y - row_font * 0.32, condition_text)
            elements.append(pill_svg)
            text_x = MARGIN + pill_w + 10.0
            prefix = ""
        else:
            prefix = f"{number}. " if number else "• "
        label_svg, label_h = _text(
            text_x,
            y,
            [f"{prefix}{label.strip()}"],
            font_size=row_font,
            weight=700,
            color=theme.text_color,
            font_family=theme.font_family,
            anchor="start",
        )
        elements.append(label_svg)
        y += label_h + 3.0 * row_gap_scale
        if detail.strip():
            detail_lines = _wrap(detail, font_size=detail_font, width=width - 20.0, max_lines=999)
            detail_svg, detail_h = _text(
                MARGIN + 16.0,
                y,
                detail_lines,
                font_size=detail_font,
                weight=400,
                color=theme.muted_color,
                font_family=theme.font_family,
                anchor="start",
            )
            elements.append(detail_svg)
            y += detail_h + 4.0 * row_gap_scale
        y += 12.0 * row_gap_scale
        elements.append(
            f'<line x1="{MARGIN:.1f}" y1="{y - 6.0:.1f}" x2="{MARGIN + width:.1f}" y2="{y - 6.0:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="0.75" opacity="0.5"/>'
        )
    return elements, y - top


_RING_START_WORDS = {"start", "begin", "initial"}
_RING_END_WORDS = {"end", "stop", "finish", "done"}


def _ring_role_of(node: DiagramNode, *, is_first: bool, is_last: bool, closes_loop: bool) -> str:
    """Which of _FLOW_ROLE_COLORS' fixed roles a ring node is coloured as -
    reused via _node_colors (same function flow_chart's old box renderer
    used), so a node's own explicit `role`/`color` override (Edit Visuals:
    the flowchart editor) still has a real, visible effect on the new ring
    rendering, exactly as it did before. Structural decision-branch
    detection doesn't apply here any more (a ring has no branches - see
    _layout_ring_process's own docstring), so only an explicit override, a
    literal start/end label, or first/last ring position (for a ring that
    doesn't close) ever produce anything other than "process"."""
    override = node.role.strip().lower()
    if override in ("start", "process", "decision", "end"):
        return override
    label = node.label.strip().lower()
    if label in _RING_START_WORDS:
        return "start"
    if label in _RING_END_WORDS:
        return "end"
    if not closes_loop:
        if is_first:
            return "start"
        if is_last:
            return "end"
    return "process"


def _layout_ring_process(
    nodes: list[DiagramNode],
    edges: list[DiagramEdge],
    *,
    theme: TemplateTheme,
    top: float,
    title: str = "",
    gap_scale: float = 1.0,
) -> tuple[list[str], float, float]:
    """Textbook-style numbered ring for flow_chart/process/cycle: each step
    a numbered circle, joined by curved, unlabelled arrows in order. The
    ring CLOSES (an arrow from the last step back to the first) only when
    the spec's own edges already contain that exact connection - a real,
    repeating cycle - and stays open otherwise, which is what correctly
    draws an ordinary non-cyclic numbered sequence with the SAME layout:
    a textbook draws both of these as a ring of numbered steps, the only
    difference being whether the last arrow closes the loop.

    `gap_scale` (see render_diagram_svg_fitting /
    app.course.document.diagram_compaction) only compacts the Key table's
    own row spacing below the ring - the ring itself (node size, spacing,
    font) is never touched by it, same "whitespace only" contract
    `_key_table_rows` documents."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0

    node_radius = 62.0
    # The ring places every node at the SAME radius, so the one real node
    # size that matters for spacing is the LARGEST one any label actually
    # grows to (_circle_node_size, not just min_radius) - sized up front,
    # before any position is chosen. Same chord-length "keep neighbours
    # from touching" math _layout_concept_map already uses for its own
    # satellites: a real, measured bug at high node counts (14, the
    # documented max for a sequential kind) - the old fixed `count * 42.0`
    # formula didn't account for labels growing nodes past min_radius, so
    # neighbouring circles (and the curved connectors between them)
    # crowded into each other.
    max_node_radius = max(
        (_circle_node_size(node.label, min_radius=node_radius, font_size=RING_LABEL_SIZE)[1] for node in nodes),
        default=node_radius,
    )
    neighbour_clearance_radius = (
        (2 * max_node_radius + 80.0) / (2 * math.sin(math.pi / count)) if count >= 2 else 0.0
    )
    # The ring must also clear the CENTRE title circle, not just its own
    # neighbours - a real, measured bug: a long title (e.g. "Induction
    # problem workflow") grows that centre circle well past its 54.0
    # min_radius (see _circle_node_size), and with no term for it here the
    # ring radius stayed fixed at 165.0, letting every surrounding node
    # overlap the oversized centre. _layout_concept_wheel already does the
    # equivalent for its own focal node; this mirrors that.
    center_sizing = _circle_node_size(title.strip(), min_radius=54.0, font_size=13.5) if title.strip() else ([], 0.0)
    ring_radius = max(165.0, neighbour_clearance_radius, center_sizing[1] + max_node_radius + 40.0)
    cx = ring_radius + max_node_radius + 50.0
    cy = top + ring_radius + max_node_radius + 50.0
    canvas_w = max(CANVAS_WIDTH, 2 * cx)

    has_closing_edge = count > 1 and any(
        edge.source == nodes[-1].id and edge.target == nodes[0].id and nodes[-1].id and nodes[0].id
        for edge in edges
    )

    centers: list[tuple[float, float, float]] = []
    circle_svgs: list[str] = []
    # Flower/pinwheel "petal" shapes (reference infographic template's own
    # overlapping-petal cycle style) drawn BEHIND the circles/arrows below -
    # a soft, pale ellipse running from near the centre out to each node,
    # rotated to point along that node's own radius. Deliberately additive
    # and purely decorative: it never touches a single coordinate the
    # circle/arrow placement below already uses (the real, heavily-tuned
    # neighbour-clearance and label-growth sizing math above this loop), so
    # it carries zero risk to that proven geometry - only ADDS a background
    # layer under it. No `class="diagram-box"` (so it's correctly invisible
    # to the overlap/geometry QA, same reasoning _layout_pyramid's own
    # shadow duplicate uses) and no `class="diagram-icon"` either (it's
    # drawn directly in absolute canvas coordinates, not a local icon-glyph
    # box, so the edge/geometry scan already reads it correctly either way).
    petal_svgs: list[str] = []
    for index, node in enumerate(nodes):
        angle = (2 * math.pi * index / count) - math.pi / 2
        nx = cx + ring_radius * math.cos(angle)
        ny = cy + ring_radius * math.sin(angle)
        petal_fill, _petal_stroke = _cycling_palette(theme)[index % len(_cycling_palette(theme))]
        mid_x, mid_y = (cx + nx) / 2, (cy + ny) / 2
        petal_rx = ring_radius * 0.62
        petal_ry = max(max_node_radius * 0.78, 36.0)
        angle_deg = math.degrees(angle)
        petal_svgs.append(
            f'<ellipse cx="{mid_x:.1f}" cy="{mid_y:.1f}" rx="{petal_rx:.1f}" ry="{petal_ry:.1f}" '
            f'fill="{petal_fill}" opacity="0.7" transform="rotate({angle_deg:.1f} {mid_x:.1f} {mid_y:.1f})"/>'
        )
        role = _ring_role_of(
            node, is_first=index == 0, is_last=index == count - 1, closes_loop=has_closing_edge
        )
        if role == "process":
            # UI/UX + conceptual-correctness fix: every step of a genuine,
            # CLOSED cycle (has_closing_edge=True - Plan->Do->Check->Act->
            # Plan, say) got `_ring_role_of`'s plain "process" role, which
            # `_node_colors` renders as the exact same flat blue for every
            # single node - a real, confirmed flatness bug (the decorative
            # petal BEHIND each circle already cycles through this theme's
            # full palette via `_cycling_palette` above, so a reader saw
            # colourful petals behind monochrome circles). A real cycle has
            # no privileged "start"/"end" step to single out with colour in
            # the first place (unlike an open ring, where start=green/
            # end=red IS meaningful and stays exactly as before) - giving
            # each step its own distinct identity colour from the SAME
            # cycling palette the petals already use is both the more
            # correct read (no step is falsely implied special) and the
            # more visually rich one.
            fill, stroke = _cycling_color_bold(node, theme, index)
        else:
            fill, stroke = _node_colors(node, role)
        svg, used_radius = _circle_node(
            node.label, cx=nx, cy=ny, theme=theme, number=str(index + 1),
            fill=fill, stroke=stroke, min_radius=node_radius, detail=node.detail,
        )
        centers.append((nx, ny, used_radius))
        circle_svgs.append(svg)

    elements = petal_svgs + [_arrow_marker("diagram-arrow", theme.accent_color)]
    arrow_count = count if has_closing_edge else count - 1
    for index in range(max(arrow_count, 0)):
        x1, y1, r1 = centers[index]
        x2, y2, r2 = centers[(index + 1) % count]
        dx, dy = x2 - x1, y2 - y1
        dist = max(math.hypot(dx, dy), 1.0)
        ux, uy = dx / dist, dy / dist
        # A small extra gap (not just the exact node radius) before the
        # curve starts bowing - a real, measured bug: starting exactly ON
        # a (possibly label-grown) node's own boundary let the curve's
        # early bow swing back across that same boundary before it had
        # moved far enough away, clipping the node it had JUST left.
        clearance = 12.0
        elements.append(
            _curved_connector(
                x1 + ux * (r1 + clearance), y1 + uy * (r1 + clearance),
                x2 - ux * (r2 + clearance), y2 - uy * (r2 + clearance),
                cx=cx, cy=cy, theme=theme, hub_radius=center_sizing[1] if title.strip() else 0.0,
            )
        )
    elements.extend(circle_svgs)

    center_label = title.strip()
    if center_label:
        center_svg, _ = _circle_node(
            center_label, cx=cx, cy=cy, theme=theme, number="",
            fill=theme.surface_color, stroke=theme.border_color, min_radius=54.0, font_size=13.5,
            sizing=center_sizing,
        )
        elements.append(center_svg)

    ring_bottom = cy + ring_radius + max_node_radius + 40.0
    key_gap = 30.0 * gap_scale
    key_elements, key_h = _key_table_rows(
        [(str(i + 1), n.label, n.detail) for i, n in enumerate(nodes)],
        top=ring_bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme, row_gap_scale=gap_scale,
    )
    elements.extend(key_elements)
    return elements, canvas_w, (ring_bottom + key_gap + key_h - top)


def _shorten_to_circle_edge(
    p1: tuple[float, float], p2: tuple[float, float], *, r1: float, r2: float
) -> tuple[tuple[float, float], tuple[float, float]]:
    """Circle-radius equivalent of `_shorten_to_box_edge` - pulls a
    connecting line back from two circles' CENTRES to their actual edges,
    along the straight line between them, so an arrow (and any label
    placed on the line/curve) touches the circles instead of crossing into
    them. A bowed satellite-to-satellite curve (see `_layout_concept_wheel`)
    shortens along this same straight chord rather than its own curved
    tangent - the same deliberate simplification `_layout_concept_map`
    already used for its box version, carried over unchanged."""
    dx, dy = p2[0] - p1[0], p2[1] - p1[1]
    dist = max(math.hypot(dx, dy), 1.0)
    ux, uy = dx / dist, dy / dist
    start = (p1[0] + ux * r1, p1[1] + uy * r1)
    end = (p2[0] - ux * r2, p2[1] - uy * r2)
    return start, end


def _layout_concept_wheel(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """Textbook-style concept wheel for concept_map: a focal subject at the
    centre, its parts/properties/components as numbered circles around it
    in a fixed, cycling colour palette.

    Root-cause fix (production course audit - a real course had 5 separate
    concept_map diagrams, several with genuine, specifically-labelled
    causal relationships BETWEEN SATELLITES, e.g. "z --increases--> zeff",
    "zeff --increases--> I1" - rendered as a set of isolated circles with
    NO lines/arrows at all, discarding every edge the spec actually
    carried): an earlier version of this function drew no edges
    whatsoever, reasoning that "these belong to X" is conveyed by
    proximity/colour alone and a relationship line is never needed - true
    ONLY for a pure "parts of X" concept map where every edge is a plain,
    undifferentiated focal-to-satellite membership. It breaks completely
    for a satellite-to-satellite edge (no proximity relationship exists
    between two ring positions at all - the information is simply lost)
    and for any edge whose LABEL carries real, specific meaning ("reduces"
    vs "increases" vs "moderates" - indistinguishable by position alone).
    Edges are drawn again now, reusing the exact same straight-spoke /
    outward-bowed-satellite-curve approach the dead `_layout_concept_map`
    (box-node version, nothing currently calls it) already proved - adapted
    to circles via `_shorten_to_circle_edge` instead of `_shorten_to_box_edge`.
    The wheel's own circular layout, colours and key table are unchanged.

    Three further, layered fixes (production audit of a dense, 5+
    satellite wheel with verbose relationship phrasing on every spoke):

    1. Spoke-label side-bias is now precomputed once, per satellite, with a
       seam correction - a plain index-parity alternation (even/odd) can
       never perfectly alternate around an ODD-length ring (the standard
       graph-theory fact that odd cycles aren't 2-colourable), so there is
       always exactly one ring-adjacent pair that would otherwise default
       to the SAME side. Detected generically (comparing the first and
       last satellite's bias, the only pair every OTHER consecutive pair's
       parity can't already guarantee differs) and corrected by flipping
       one of them - a no-op, provably, for every even count.
    2. `ring_radius` now only grows REACTIVELY, after a FINAL, full
       pairwise + label-vs-node check (not just the incremental per-edge
       check during placement, which only ever compares a new edge's
       candidate against labels placed BEFORE it) confirms a genuine
       remaining collision - never a blanket/predictive formula applied
       before checking whether growth is even needed (the exact thing a
       prior attempt at this regressed: ordinary diagrams' canvases were
       pushed wide enough to trip the text-too-small-after-scaling
       safeguard). The growth amount is derived from the ACTUAL measured
       overlap, not a fixed percentage, and the ENTIRE wheel (positions,
       connectors, labels) is recomputed from the larger radius each time,
       never patched in place - centring/proportions stay correct by
       construction since it's the exact same formula, just working from a
       larger radius.
    3. Edge-label font size is compensated against EACH ATTEMPT's OWN
       canvas_w, computed and applied DURING placement (not tacked on
       afterwards) - a real, confirmed gap: this wheel never had the
       compensating font-size loop `_layout_network_mesh`/`_layout_
       decision_tree` already have for their own canvas growth, and a
       first version that applied the increase only AFTER positions had
       already settled at the nominal font could find nothing left to
       give back for a label pair placed with exactly zero slack,
       forcing a choice between an unreadable font and a freshly
       reintroduced collision. Folding it into placement means the SAME
       final overlap check that decides an attempt is "good enough"
       already reasons about the pill sizes that will actually be drawn.
       Direction confirmed empirically, not assumed: a GROWN canvas needs
       a BIGGER local font to still clear its on-page floor once scaled
       down (not a smaller one). Node-circle text gets the same
       treatment separately, once positions are fully settled, since
       node-circle font doesn't affect label placement geometry - see
       that step's own comment for its per-node safety check.
    """
    if not nodes:
        return [], CANVAS_WIDTH, 0.0
    focal = _focal_node(nodes, edges)
    satellites = [n for n in nodes if n is not focal]
    count = max(len(satellites), 1)

    sat_radius, focal_radius = 60.0, 76.0
    # Each satellite's OWN real sizing is kept (not just the single overall
    # max) - needed below to shorten that satellite's edges to its actual
    # drawn radius, and passed back into `_circle_node` as `sizing` so it's
    # never re-derived a second time (see that function's own docstring on
    # why re-deriving from a different `min_radius` can grow a mismatched,
    # larger circle than the one geometry was planned around).
    sat_sizings = [_circle_node_size(sat.label, min_radius=sat_radius, font_size=RING_LABEL_SIZE) for sat in satellites]
    max_sat_radius = max((s[1] for s in sat_sizings), default=sat_radius)
    focal_sizing = _circle_node_size(focal.label, min_radius=focal_radius, font_size=14.5)
    focal_radius = focal_sizing[1]
    neighbour_clearance_radius = (
        (2 * max_sat_radius + 50.0) / (2 * math.sin(math.pi / count)) if count >= 2 else 0.0
    )
    focal_id = focal.id or "__focal__"
    base_ring_radius = max(190.0, focal_radius + max_sat_radius + 50.0, neighbour_clearance_radius)
    # The focal-to-satellite gap must fit whatever edge LABEL actually gets
    # drawn on that spoke, not a flat buffer - a real, confirmed bug: a flat
    # 50.0px gap let a long label pill visibly overlap INTO both the focal
    # and satellite circles whenever either circle grew past the default
    # radius. Checked and grown ONLY when actually needed, never
    # unconditionally added to the formula above - a real, confirmed
    # regression a first attempt at this fix introduced: forcing every
    # diagram's gap up to fit its worst-case label (even a short, ordinary
    # one like "affects") widened `ring_radius` past what `neighbour_
    # clearance_radius` alone already provided for a diagram with several
    # satellites, uselessly inflating canvas width (and so shrinking
    # on-page font) for a diagram whose real spacing was already generous
    # enough. Only focal<->satellite spokes matter here - a satellite-to-
    # satellite edge bows outward on its own bulge instead (see the
    # edge-drawing loop below), never through this radial gap. Computed
    # once, outside the retry loop below - neither this nor `base_ring_
    # radius` above depend on how much the loop may later grow the ring.
    max_spoke_label_width = max(
        (
            _edge_label_pill_width(
                edge.label, max_width=CONCEPT_MAP_SPOKE_LABEL_MAX_WIDTH,
                max_lines=CONCEPT_MAP_EDGE_LABEL_MAX_LINES, allow_shrink=True,
            )
            for edge in edges
            if focal_id in (edge.source, edge.target)
        ),
        default=0.0,
    )
    spoke_needed_gap = (max_spoke_label_width + 20.0) if max_spoke_label_width > 0 else 0.0
    if spoke_needed_gap > 0:
        # Folded into `base_ring_radius` itself (once, here) rather than
        # re-applied as a `max(...)` floor inside the retry loop below - a
        # real, confirmed bug that floor-inside-the-loop version had: when
        # this gap requirement was the larger of the two, it silently
        # OVERRODE `base_ring_radius + extra_ring_growth` back down to
        # exactly itself every attempt, discarding the growth Fix B had
        # just added and leaving `ring_radius` frozen regardless of how
        # many growth steps ran (confirmed by direct trace: two consecutive
        # attempts reported the identical ring_radius and overlap_depth).
        # Folding it in up front means growth always adds ON TOP of
        # whatever radial clearance the spoke labels themselves need,
        # never gets swallowed by it.
        available_gap = base_ring_radius - focal_radius - max_sat_radius
        if available_gap < spoke_needed_gap:
            base_ring_radius = focal_radius + max_sat_radius + spoke_needed_gap

    # Satellite ids/ordering never change across retry attempts below (only
    # their resulting x/y coordinates do) - computed once.
    sat_ids = [sat.id or f"__sat{index}__" for index, sat in enumerate(satellites)]

    # Fix A: by-construction side-bias for spoke labels, generalised to any
    # count (see this function's own docstring above). Every consecutive
    # pair (i, i+1) for i < count-1 already differs in parity by
    # construction (consecutive integers always do) - the ONLY possible
    # seam, structurally, is the wrap-around pair (first, last), checked
    # explicitly rather than branching on count's own parity: this
    # evaluates to a no-op for every even count, and corrects the one real
    # seam for every odd one, without ever naming "odd"/"even" as a
    # special case.
    sat_side_bias: dict[str, float] = {sid: (1.0 if i % 2 == 0 else -1.0) for i, sid in enumerate(sat_ids)}
    if count >= 2 and sat_side_bias[sat_ids[0]] == sat_side_bias[sat_ids[-1]]:
        sat_side_bias[sat_ids[-1]] *= -1.0

    # --- convergence fan-out for satellite-to-satellite edges -----------
    # Root-cause fix (production course audit): several real course
    # diagrams have 2+ satellite-to-satellite edges converging on (or
    # diverging from) the SAME one node - e.g. "Shells"/"Anomalies" both
    # relating to BOTH "I1" and "EA"; "orbital_4s"/"orbital_3d" both
    # modifying "orbital_baseline". Their natural bisecting angles land
    # close together (both are "pointing roughly toward the same hub"), so
    # the bounded collision-retry below - which only grows ONE edge's own
    # bulge AWAY from labels/curves already placed earlier in this same
    # loop, a greedy, order-dependent pass - was observed leaving a later
    # edge's label sitting almost entirely on top of the shared target's
    # own circle, confirmed by direct render (not caught by `validate_
    # rendered_svg`, which has no "label overlaps a node" check at all
    # until this fix - see `_label_clears_circles` below). Fixed by
    # construction instead of by luck: every satellite-to-satellite edge
    # that shares its "hub" (the more-converged-upon of its two endpoints)
    # with at least one sibling edge gets its bulge angle spread apart
    # from those siblings BEFORE the retry loop runs at all - the retry
    # loop remains a secondary safety net for whatever this fan-out alone
    # doesn't resolve, not the only thing standing between a dense wheel
    # and overlapping labels. Computed once - independent of ring_radius.
    sat_sat_edges = [e for e in edges if focal_id not in (e.source, e.target)]
    hub_degree: dict[str, int] = {}
    for e in sat_sat_edges:
        hub_degree[e.source] = hub_degree.get(e.source, 0) + 1
        hub_degree[e.target] = hub_degree.get(e.target, 0) + 1

    def _hub_of(e: DiagramEdge) -> str:
        # Whichever endpoint is converged-upon by more edges - a tie
        # (equal degree, including the common "neither is shared" case of
        # degree 1 each) favours the target, matching the "several
        # relationships converge on one target" shape this fixes.
        return e.target if hub_degree.get(e.target, 0) >= hub_degree.get(e.source, 0) else e.source

    hub_groups: dict[str, list[DiagramEdge]] = {}
    for e in sat_sat_edges:
        hub_groups.setdefault(_hub_of(e), []).append(e)
    # Each edge's (fan_index, fan_count) within its own hub group - a hub
    # with only one edge touching it gets (0, 1), spreading by exactly
    # zero, so the common, non-converging case renders identically to
    # before this fix.
    fan_slot: dict[int, tuple[int, int]] = {}
    for group in hub_groups.values():
        for i, e in enumerate(group):
            fan_slot[id(e)] = (i, len(group))
    _FAN_ANGLE_STEP = math.radians(34.0)

    # Fix B: ring_radius only ever grows REACTIVELY below, after a FINAL
    # geometry check (after this attempt's placement loop) confirms a
    # genuine remaining collision - see this function's own docstring.
    # Bounded to at most 3 growth steps (4 attempts total) - the same
    # bounded-retry-then-ship-best-effort contract this codebase already
    # uses elsewhere, never an unbounded search.
    #
    # A real, confirmed regression a first version of this growth loop
    # introduced: node circle text (`RING_LABEL_SIZE`/14.5) is already
    # calibrated right at the generic readability floor at the baseline
    # canvas (confirmed: 15.0px at CANVAS_WIDTH scales to ~11.3px, barely
    # above the 11px floor), so growing the canvas by even a modest
    # amount pushes it below that floor - caught by a direct render (an
    # 8-satellite, uniformly-verbose case grew canvas 41% to resolve its
    # label overlap, newly tripping `text_too_small_after_scaling` on the
    # satellite circles). Fixed not by refusing to grow (that made growth
    # unable to fire for almost any realistic case, since the baseline
    # already sits at that boundary for several satellite counts) but by
    # giving node-circle text the SAME post-settle font-scale
    # compensation edge labels already get below (Fix C) - see that
    # step's own comment for why this is safe (satellite/focal circles
    # are governed by a fixed floor radius in the overwhelmingly common
    # case, giving genuine slack to grow the text inside the SAME circle
    # without moving anything) and for the explicit, per-node fallback
    # when it isn't.
    extra_ring_growth = 0.0
    canvas_w = CANVAS_WIDTH
    ring_radius = base_ring_radius
    cx = cy = 0.0
    positions: dict[str, tuple[float, float, float]] = {}
    sat_angles: dict[str, float] = {}
    elements: list[str] = []
    edge_labels: list[str] = []
    placed_label_boxes: list[tuple[float, float, float, float, DiagramEdge]] = []
    # The retry search inside each attempt (both the spoke-offset and the
    # satellite-satellite bulge/angle search) is greedy and order-
    # dependent - growing the ring can shift WHICH pair ends up fighting
    # for the same spot, so overlap is not guaranteed to shrink
    # monotonically attempt over attempt (confirmed by direct trace: a
    # 9-satellite case's worst overlap went from 60px to 84px after a
    # growth step that was supposed to help). The best (lowest-overlap)
    # attempt actually seen is kept and used at the end, never just
    # whichever happened to run last - the same "keep the best result
    # actually tried" contract the font-shrink search above already uses.
    best_overlap = float("inf")
    best_state: tuple | None = None

    # Growth is bounded by two independent caps, whichever is tighter:
    #
    # 1. A generous, simple cap on the ring radius itself (never more
    #    than a 25% increase, 150px max) - a real, confirmed regression a
    #    first version of this growth loop had without it: the
    #    tangential-chord growth formula below amplifies by
    #    `1 / sin(pi / count)`, which grows FASTER than count itself
    #    (more satellites means each one's own angular slice is thinner,
    #    so opening the same extra tangential gap needs a
    #    disproportionately bigger radius) - confirmed by direct render,
    #    9-14 satellites with moderately long uniform labels ballooned
    #    canvas past 1400-2500px chasing full convergence.
    #
    # 2. The canvas width `diagram_render_qa.readability_issues` itself
    #    treats as this kind's hard ceiling - a real, confirmed gap a
    #    version without this cap had: that check judges every concept_map
    #    against a FIXED nominal `RING_LABEL_SIZE`, never the diagram's
    #    own actually-drawn font size, so node-circle font compensation
    #    (further below) can make the real text genuinely bigger without
    #    that check ever seeing it - growing canvas past this exact
    #    boundary always fails it regardless of any in-process
    #    compensation, so growth must never cross it. A small safety
    #    margin keeps this comfortably clear of the exact floating-point
    #    boundary rather than landing right on it.
    #
    # Past whichever cap binds first, the loop stops and ships its best
    # attempt so far - the same honest, bounded-retry contract this
    # function already uses everywhere else - rather than keep trading
    # canvas growth for a convergence or a readability margin that was
    # never going to arrive.
    max_canvas_for_readability_check = (RING_LABEL_SIZE * CONTENT_WIDTH / _MIN_READABLE_PX) - 2.0
    max_ring_radius_for_readability = max(
        0.0, (max_canvas_for_readability_check / 2.0) - max_sat_radius - 50.0
    )
    max_extra_ring_growth = min(
        base_ring_radius * 0.25, 150.0, max(0.0, max_ring_radius_for_readability - base_ring_radius)
    )

    for outer_attempt in range(4):
        ring_radius = base_ring_radius + extra_ring_growth
        cx = ring_radius + max_sat_radius + 50.0
        cy = top + ring_radius + max_sat_radius + 50.0
        canvas_w = max(CANVAS_WIDTH, 2 * cx)
        # Fix C, computed PER ATTEMPT (not after the fact) against THIS
        # attempt's own canvas_w - see this function's own docstring for
        # why the direction is an increase, never a shrink. Folding this
        # into placement itself (rather than scaling the font up only
        # AFTER positions/collision checks already settled at the nominal
        # size) is a real, confirmed fix: a label pair placed with exactly
        # zero slack at the nominal font can have nothing left to give
        # once its own pill grows for the font increase, forcing a choice
        # between an unreadable font and a freshly reintroduced collision.
        # Computing it here means the SAME final overlap check below that
        # decides whether this attempt is good enough already reasons
        # about the pill sizes that will actually be drawn.
        font_scale = max(1.0, (_EDGE_LABEL_FLOOR_PX * canvas_w) / (EDGE_LABEL_FONT_SIZE * CONTENT_WIDTH))
        # The REAL floor for THIS attempt's actual canvas_w - see
        # `_edge_label_layout`'s own docstring on why multiplying the
        # baseline-calibrated `_EDGE_LABEL_MIN_SCALED_FONT` by `font_scale`
        # alone isn't quite this same number.
        edge_min_font = _EDGE_LABEL_FLOOR_PX * canvas_w / CONTENT_WIDTH

        # id -> (x, y, radius) for every node, and each satellite's own ring
        # angle - both needed by the edge-drawing pass below, computed up
        # front (before anything is drawn) exactly as `_layout_concept_map`
        # does for its box version. Recomputed fresh each outer attempt -
        # never patched in place - so a larger ring_radius keeps every
        # satellite correctly centred around the SAME focal point.
        positions = {focal_id: (cx, cy, focal_radius)}
        sat_angles = {}
        for index, sat_id in enumerate(sat_ids):
            angle = (2 * math.pi * index / count) - math.pi / 2
            sx = cx + ring_radius * math.cos(angle)
            sy = cy + ring_radius * math.sin(angle)
            positions[sat_id] = (sx, sy, sat_sizings[index][1])
            sat_angles[sat_id] = angle

        # Relationship lines first, so the node circles sit cleanly on top
        # of their stub ends (same ordering/reasoning as
        # `_layout_concept_map`) - edge LABELS are collected separately and
        # painted last, after every circle, so a label near a circle's edge
        # is never clipped underneath one painted on top of it.
        elements = [_arrow_marker("diagram-arrow", theme.accent_color)]
        edge_labels = []
        placed_label_boxes = []

        def _box_node_overlap_depth(mid: tuple[float, float], half_w: float, half_h: float) -> float:
            """How far this label's pill actually penetrates INTO the
            deepest-overlapping node circle (0.0 if it clears every one) -
            the real distance deficit (`required_gap - actual_distance`),
            not a flat stand-in. A real, confirmed bug this replaced: using
            the label's own half-width/half-height as a rough proxy for
            "some unknown overlap happened" could be many times the real
            penetration, feeding Fix B's growth-sizing formula a wildly
            inflated depth and ballooning the canvas far more than the
            actual geometry ever needed."""
            deepest = 0.0
            for nx, ny, nr in positions.values():
                closest_x = min(max(nx, mid[0] - half_w), mid[0] + half_w)
                closest_y = min(max(ny, mid[1] - half_h), mid[1] + half_h)
                deficit = (nr + 4.0) - math.hypot(nx - closest_x, ny - closest_y)
                if deficit > deepest:
                    deepest = deficit
            return deepest

        def _box_clears_all_nodes(mid: tuple[float, float], half_w: float, half_h: float) -> bool:
            return _box_node_overlap_depth(mid, half_w, half_h) <= 0.0

        def _label_clears_circles(
            mid: tuple[float, float], label: str, max_width: float,
            *, max_lines: int = 2, allow_shrink: bool = False,
        ) -> bool:
            """Does this label's OWN rendered pill - not just the thin
            curve/spoke line it sits on, which `_curve_clears_nodes`
            already checks - clear every node circle in the diagram? A
            real, confirmed gap: a curve sampled at 7 points can clear a
            node circle by its own required 6px margin while the much
            WIDER label pill drawn at that same midpoint (up to 150px
            wide, vs. the curve's few-px stroke) still overlaps that
            circle significantly. Uses the same sizing `_edge_label`
            itself computes (`_edge_label_layout`), so this checks against
            the label's real drawn size, never a guess. Checked against
            EVERY node (focal and every satellite), not only the two this
            edge connects - a label can sit clear of its own curve while
            still landing on an uninvolved third satellite's circle in a
            crowded wheel."""
            text = label.strip()
            if not text:
                return True
            _, _, width, height = _edge_label_layout(
                text, max_width=max_width * font_scale, max_lines=max_lines,
                allow_shrink=allow_shrink, font_scale=font_scale, min_font=edge_min_font,
            )
            return _box_clears_all_nodes(mid, width / 2.0, height / 2.0)

        # Where each already-placed label's pill actually landed - a dense
        # concept map (several satellites all pointing into the same one or
        # two targets - a real, confirmed case: "shells"/"anoms" both
        # relating to BOTH "I1" and "EA") bows more than one satellite-
        # satellite curve through nearly the same lower-middle region,
        # piling their labels on top of each other into illegible
        # overlapping text. Checked below so a genuinely colliding curve's
        # bulge grows until its label clears every label already placed -
        # a non-colliding diagram (the common case) never grows past its
        # normal, original bulge at all. Each placed label's own real
        # (mid_x, mid_y, half_w, half_h, edge) - a real, confirmed bug this
        # replaced: a SINGLE flat half-height (40.0, sized for the old
        # 2-line-max pill) can't represent a pill that may now legitimately
        # wrap to `CONCEPT_MAP_EDGE_LABEL_MAX_LINES` lines - two pill
        # CENTRES only need to be farther apart than the SUM of both
        # pills' OWN real half-extents to avoid overlapping, and that sum
        # is only correct when each pill's real, current-text-driven size
        # is known, not an average/typical guess from when every pill was
        # capped at 2 lines. The edge reference is kept alongside (not just
        # the box) so Fix C's own re-verification below can recompute this
        # exact label's size at a different font scale without a fragile
        # re-zip against `edges`.
        def _label_collides(mid: tuple[float, float], half_w: float, half_h: float) -> bool:
            return any(
                abs(mid[0] - ox) < (half_w + ohw) and abs(mid[1] - oy) < (half_h + ohh)
                for ox, oy, ohw, ohh, _ in placed_label_boxes
            )

        def _curve_clears_nodes(
            p0: tuple[float, float], ctrl: tuple[float, float], p2: tuple[float, float],
            *, skip_ids: tuple[str, str],
        ) -> bool:
            """A bulge big enough to clear every placed LABEL can still
            swing the curve itself straight through an uninvolved node's
            circle in a dense wheel (a real, confirmed case: several
            satellite-to-satellite curves all converging on the same two
            targets - I1/EA - bowed right through each other's target
            circles, 70 separate `edge_crosses_node` findings from this
            module's own render-QA checker on one real diagram). Sampled at
            several points along the ACTUAL drawn quadratic curve (not just
            estimated from its endpoints/midpoint the way the label-
            collision check above is) against every OTHER node's real
            position/radius - the two nodes this edge actually connects
            are deliberately excluded, since the curve legitimately touches
            both of those at its own ends."""
            # Sampled far more densely than the original 7 fixed points - a
            # real, confirmed gap: the final deterministic render-QA check
            # (`edge_crosses_node` in app.services.diagram_render_qa)
            # samples the actual drawn path every ~4px of arc length, fine
            # enough to catch a brief dip into a node between two of this
            # function's old sparse t-values; this in-process check must
            # sample at least that densely too, or it can approve a curve
            # the final QA check still rejects (confirmed: the convergence
            # fan-out fix above moved a curve close enough to a node that
            # exactly this happened).
            for i in range(1, 40):
                t = i / 40.0
                mt = 1.0 - t
                x = mt * mt * p0[0] + 2 * mt * t * ctrl[0] + t * t * p2[0]
                y = mt * mt * p0[1] + 2 * mt * t * ctrl[1] + t * t * p2[1]
                for node_id, (nx, ny, nr) in positions.items():
                    if node_id in skip_ids:
                        continue
                    if math.hypot(x - nx, y - ny) < nr + 6.0:
                        return False
            return True

        for edge in edges:
            p1 = positions.get(edge.source)
            p2 = positions.get(edge.target)
            if not p1 or not p2:
                continue
            start, end = _shorten_to_circle_edge((p1[0], p1[1]), (p2[0], p2[1]), r1=p1[2], r2=p2[2])
            # This edge's OWN label half-extents, computed once up front so
            # every collision check below (against nodes AND against other
            # labels) reasons about the exact same real, text-driven size
            # the pill will actually be drawn at - never a flat, one-size
            # guess.
            is_spoke = focal_id in (edge.source, edge.target)
            label_width_budget = CONCEPT_MAP_SPOKE_LABEL_MAX_WIDTH if is_spoke else CONCEPT_MAP_LABEL_MAX_WIDTH
            _, _, _label_w, _label_h = _edge_label_layout(
                edge.label, max_width=label_width_budget * font_scale,
                max_lines=CONCEPT_MAP_EDGE_LABEL_MAX_LINES, allow_shrink=True,
                font_scale=font_scale, min_font=edge_min_font,
            )
            label_half_w, label_half_h = _label_w / 2.0, _label_h / 2.0
            if is_spoke:
                # A spoke to/from the focal node: straight - these never
                # cross anything else since every satellite sits on the
                # same ring around the one shared centre.
                elements.append(
                    f'<line x1="{start[0]:.1f}" y1="{start[1]:.1f}" x2="{end[0]:.1f}" y2="{end[1]:.1f}" '
                    f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
                )
                # The label sits BESIDE the spoke, not on top of it -
                # offset perpendicular to the spoke's own direction (the
                # same fixed-offset convention other diagram kinds already
                # use for their own edge labels elsewhere in this module),
                # then checked against the SAME collision machinery
                # satellite-to-satellite curves already have below - a
                # real, confirmed gap: spokes previously had no collision
                # retry of any kind, only a curve ever got one, even though
                # a spoke's label can just as easily land on an uninvolved
                # node or another already-placed label in a dense wheel.
                raw_mid = ((start[0] + end[0]) / 2, (start[1] + end[1]) / 2)
                seg_dx, seg_dy = end[0] - start[0], end[1] - start[1]
                seg_len = math.hypot(seg_dx, seg_dy) or 1.0
                perp = (-seg_dy / seg_len, seg_dx / seg_len)
                mid = raw_mid
                sat_id_for_edge = edge.target if edge.source == focal_id else edge.source
                base_side = sat_side_bias.get(sat_id_for_edge, 1.0)
                # Widened from an original 6 attempts once several spokes
                # could all carry the same long label (a real, confirmed
                # case: 6+ satellites all sharing one long relationship
                # phrase, each spoke's perpendicular offset alone not
                # always enough room to avoid a neighbouring spoke's own
                # offset label at a tighter ring-angle spacing) - the
                # growing per-pair offset gives later attempts real
                # alternatives, not just a further nudge along the same
                # two sides.
                # Real, confirmed bug: the base offset was a flat constant,
                # sized only for a short one-line label. A wrapped 2-3 line
                # label's own half-height routinely exceeds that flat
                # offset, so its pill swings right back onto the very
                # spoke it was meant to clear (confirmed in a live course:
                # "refraction at each curved surface causes ray bending"
                # sat directly on its spoke's arrow). Flooring the offset
                # at this label's OWN measured half-height plus a fixed
                # clearance margin guarantees the near edge of the pill
                # never reaches the line, for any label length.
                min_offset = label_half_h + 10.0
                for attempt in range(10):
                    side = base_side if attempt % 2 == 0 else -base_side
                    offset = max(
                        _CONCEPT_MAP_SPOKE_OFFSET_BASE + (attempt // 2) * _CONCEPT_MAP_SPOKE_OFFSET_STEP,
                        min_offset,
                    )
                    mid = (raw_mid[0] + perp[0] * offset * side, raw_mid[1] + perp[1] * offset * side)
                    if not _label_collides(mid, label_half_w, label_half_h) and _label_clears_circles(
                        mid, edge.label, CONCEPT_MAP_SPOKE_LABEL_MAX_WIDTH,
                        max_lines=CONCEPT_MAP_EDGE_LABEL_MAX_LINES, allow_shrink=True,
                    ):
                        break
                # (note: `_label_clears_circles` itself multiplies
                # `max_width` by the closure's own `font_scale`, so the
                # nominal budget is passed here unscaled.)
            else:
                # A relationship between two satellites, not through the
                # focal node - a straight chord would cut across the focal
                # circle and any satellite in between, so it bows outward
                # instead, along the direction that bisects the two
                # satellites' own ring angles (never their averaged
                # position, which collapses toward the centre for near-
                # opposite satellites and gives no usable outward
                # direction).
                theta = _bisecting_angle(sat_angles[edge.source], sat_angles[edge.target])
                fan_i, fan_n = fan_slot.get(id(edge), (0, 1))
                if fan_n > 1:
                    theta += (fan_i - (fan_n - 1) / 2.0) * _FAN_ANGLE_STEP
                base_bulge = ring_radius * 0.55 + 30.0
                # Grows the bulge in bounded steps while EITHER this curve
                # itself clips another node, or its label would collide
                # with one already placed, or its label's own pill
                # overlaps a node circle - most satellite-satellite edges
                # never iterate past the first, original bulge at all.
                # Keeps the LAST attempt even if nothing ever fully clears
                # (an unusual topology genuinely has no clean bulge) rather
                # than looping forever - the same bounded-retry-then-ship-
                # best-effort contract this codebase already uses
                # elsewhere.
                #
                # Also nudges the ANGLE, not only the distance - a real,
                # confirmed gap the convergence fan-out above exposed: a
                # fixed fan-shifted angle can point straight at an
                # uninvolved node regardless of bulge distance, so growing
                # distance alone along that same bad angle never clears it
                # (every attempt kept landing on the identical crossing).
                # Cycles a small set of angle offsets together with the
                # growing distance so a bad fixed angle has real
                # alternatives to try, not just "further away in the same
                # wrong direction".
                # Widened from the original (10 attempts, 5 jitters) once
                # edge labels could legitimately wrap to more lines
                # (`CONCEPT_MAP_EDGE_LABEL_MAX_LINES`) - a taller pill
                # needs more room to find a clearing bulge than a 2-line
                # one did, a real, confirmed regression this exact widening
                # fixed (`test_convergent_satellite_edges_sharing_a_target_
                # render_clean`, previously passing against short 2-word
                # labels, started overlapping a node once its own labels
                # legitimately grew to 3 real lines).
                _ANGLE_JITTERS = (0.0, 10.0, -10.0, 18.0, -18.0, 26.0, -26.0)
                for attempt in range(16):
                    bulge = base_bulge + attempt * 42.0
                    this_theta = theta + math.radians(_ANGLE_JITTERS[attempt % len(_ANGLE_JITTERS)])
                    ctrl = (cx + bulge * math.cos(this_theta), cy + bulge * math.sin(this_theta))
                    mid = (
                        0.25 * start[0] + 0.5 * ctrl[0] + 0.25 * end[0],
                        0.25 * start[1] + 0.5 * ctrl[1] + 0.25 * end[1],
                    )
                    # Diagram-correctness audit: a real, confirmed bug - a
                    # wide bulge/angle jitter can push a satellite-to-
                    # satellite label's own pill PAST the canvas's left/
                    # right edge entirely (a real generated concept_map
                    # produced a label whose own <text> carried a negative
                    # x, clipping most of the word off-canvas). The
                    # collision search already rejects a node/label
                    # collision at this attempt - rejecting an off-canvas
                    # position the exact same way lets a LATER, in-bounds
                    # attempt win instead whenever one exists.
                    in_canvas = (
                        mid[0] - label_half_w >= MARGIN and mid[0] + label_half_w <= canvas_w - MARGIN
                    )
                    if (
                        in_canvas
                        and _curve_clears_nodes(start, ctrl, end, skip_ids=(edge.source, edge.target))
                        and not _label_collides(mid, label_half_w, label_half_h)
                        and _label_clears_circles(
                            mid, edge.label, CONCEPT_MAP_LABEL_MAX_WIDTH,
                            max_lines=CONCEPT_MAP_EDGE_LABEL_MAX_LINES, allow_shrink=True,
                        )
                    ):
                        break
                # Final safety net: even the LAST (best-effort) attempt
                # above must never place the label fully off-canvas - an
                # unusual topology with no clean bulge at all still clamps
                # back onto the canvas rather than clipping the word.
                mid = (
                    min(max(mid[0], MARGIN + label_half_w), canvas_w - MARGIN - label_half_w),
                    mid[1],
                )
                elements.append(
                    f'<path d="M{start[0]:.1f},{start[1]:.1f} Q{ctrl[0]:.1f},{ctrl[1]:.1f} '
                    f'{end[0]:.1f},{end[1]:.1f}" fill="none" stroke="{theme.accent_color}" '
                    f'stroke-width="2" marker-end="url(#diagram-arrow)"/>'
                )
            placed_label_boxes.append((mid[0], mid[1], label_half_w, label_half_h, edge))
            edge_labels.append(
                _edge_label(
                    mid[0], mid[1], edge.label, theme, max_width=label_width_budget * font_scale,
                    max_lines=CONCEPT_MAP_EDGE_LABEL_MAX_LINES, allow_shrink=True,
                    font_scale=font_scale, min_font=edge_min_font,
                )
            )

        # FINAL verification for Fix B: every label pair, and every label
        # against every node - not just the incremental per-edge check
        # above (which only ever compares a new edge's candidate against
        # labels placed BEFORE it in edge order, a real, confirmed gap: two
        # labels placed early in the loop are never re-checked against
        # each other once both are independently "done"). Returns the
        # largest confirmed overlap depth found (0.0 if none) - used both
        # as the stop condition and to size the next growth step from the
        # REAL measured gap, never a guessed percentage.
        overlap_depth = 0.0
        for i in range(len(placed_label_boxes)):
            ox1, oy1, ohw1, ohh1, _ = placed_label_boxes[i]
            overlap_depth = max(overlap_depth, _box_node_overlap_depth((ox1, oy1), ohw1, ohh1))
            for j in range(i + 1, len(placed_label_boxes)):
                ox2, oy2, ohw2, ohh2, _ = placed_label_boxes[j]
                overlap_x = (ohw1 + ohw2) - abs(ox1 - ox2)
                overlap_y = (ohh1 + ohh2) - abs(oy1 - oy2)
                if overlap_x > 0 and overlap_y > 0:
                    overlap_depth = max(overlap_depth, min(overlap_x, overlap_y))

        if overlap_depth < best_overlap:
            best_overlap = overlap_depth
            best_state = (list(elements), list(edge_labels), list(placed_label_boxes), canvas_w, ring_radius, cx, cy, dict(positions))

        if overlap_depth <= 0.0 or outer_attempt == 3 or extra_ring_growth >= max_extra_ring_growth:
            break
        # Reuses the same tangential-chord relationship this function's
        # own earlier investigation derived (a label sits roughly at half
        # the ring radius; two adjacent labels need their ring radius
        # large enough that the chord between them, at the real angular
        # step, clears the measured overlap plus a small safety margin) -
        # grown ONLY because this specific attempt's FINAL check confirmed
        # a real collision, by exactly the amount that collision measured,
        # never a predictive formula applied to every wheel up front.
        margin = 15.0
        growth_increment = (
            (overlap_depth + margin) / math.sin(math.pi / count) if count >= 2 else (overlap_depth + margin)
        )
        extra_ring_growth = min(extra_ring_growth + growth_increment, max_extra_ring_growth)

    if best_state is not None:
        elements, edge_labels, placed_label_boxes, canvas_w, ring_radius, cx, cy, positions = best_state

    # Fix C, node-label half: the SAME canvas growth that just demanded a
    # bigger edge-label font also pushes the focal/satellite circle text
    # below ITS OWN readability floor (confirmed: `RING_LABEL_SIZE`/14.5
    # are already calibrated right at that floor at the baseline canvas -
    # see the outer loop's own comment above). Compensated the same way,
    # per node, and - unlike edge labels, whose pill simply grows with the
    # font - re-verified against the one thing that WOULD make this
    # unsafe here: a bigger font needing a bigger circle than the radius
    # already placed and spaced everything else around. Falls back to
    # the nominal font for that one node (never for the whole diagram)
    # when it doesn't fit, rather than risk a circle visibly outgrowing
    # the space neighbouring geometry was built for.
    focal_font_scale = max(1.0, (_MIN_READABLE_PX * canvas_w) / (14.5 * CONTENT_WIDTH))
    final_focal_sizing, final_focal_font = focal_sizing, 14.5
    if focal_font_scale > 1.0:
        candidate_sizing = _circle_node_size(focal.label, min_radius=focal_radius, font_size=14.5 * focal_font_scale)
        if candidate_sizing[1] <= focal_radius + 0.5:
            final_focal_sizing, final_focal_font = candidate_sizing, 14.5 * focal_font_scale

    sat_font_scale = max(1.0, (_MIN_READABLE_PX * canvas_w) / (RING_LABEL_SIZE * CONTENT_WIDTH))
    final_sat_sizings = list(sat_sizings)
    final_sat_font = RING_LABEL_SIZE
    if sat_font_scale > 1.0:
        final_sat_font = RING_LABEL_SIZE * sat_font_scale
        for index, sat in enumerate(satellites):
            candidate_sizing = _circle_node_size(sat.label, min_radius=sat_radius, font_size=final_sat_font)
            if candidate_sizing[1] > sat_sizings[index][1] + 0.5:
                # This one node's text can't safely grow within its
                # already-placed radius - keep IT at the nominal font
                # (every other satellite that DOES fit still gets the
                # compensation) rather than refuse the whole diagram's
                # worth of improvement over one outlier label.
                final_sat_sizings[index] = sat_sizings[index]
            else:
                final_sat_sizings[index] = candidate_sizing

    if _HEX_RE.match(focal.color.strip()):
        focal_stroke = focal.color.strip()
        focal_fill = _tint(focal_stroke)
    else:
        focal_fill, focal_stroke = theme.accent_soft, theme.accent_color
    focal_svg, _ = _circle_node(
        focal.label, cx=cx, cy=cy, theme=theme, number="",
        fill=focal_fill, stroke=focal_stroke, min_radius=focal_radius, font_size=final_focal_font,
        detail=focal.detail, sizing=final_focal_sizing,
    )
    elements.append(focal_svg)

    for index, sat in enumerate(satellites):
        sx, sy, _ = positions[sat_ids[index]]
        fill, stroke = _cycling_color_bold(sat, theme, index)
        this_sat_font = final_sat_font if final_sat_sizings[index] is not sat_sizings[index] else RING_LABEL_SIZE
        svg, _ = _circle_node(
            sat.label, cx=sx, cy=sy, theme=theme, number=str(index + 1),
            fill=fill, stroke=stroke, min_radius=sat_radius, font_size=this_sat_font, detail=sat.detail,
            sizing=final_sat_sizings[index],
        )
        elements.append(svg)
    elements.extend(edge_labels)

    wheel_bottom = cy + ring_radius + max_sat_radius + 40.0
    key_entries = [("", focal.label, focal.detail)] + [
        (str(i + 1), n.label, n.detail) for i, n in enumerate(satellites)
    ]
    key_elements, key_h = _key_table_rows(
        key_entries, top=wheel_bottom + 30.0, width=canvas_w - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, canvas_w, (wheel_bottom + 30.0 + key_h - top)


# --- textbook-style standard flowchart (flow_chart/process only - cycle
# stays on the ring above, a true repeating process reads better as a ring
# than forced into a straight line that has to loop back to its own top) --
# Conventional notation - oval start/end, rectangle process, diamond
# decision - in a single straight column, the way a textbook/whiteboard
# actually draws a plain procedure. Reuses the already-proven _draw_pill/
# _draw_diamond/_fit_boxed_text shapes (er_diagram, and the old box-based
# flow_chart renderer kept below for backward compatibility) rather than
# inventing new ones - only the LAYOUT (straight column, no side-branch
# columns) and the "no detail text inside a node, no text on an arrow"
# rules are new.

# Public (no leading underscore) like RING_LABEL_SIZE - app.services.
# diagram_render_qa imports this to know the REAL smallest label size this
# kind renders at (the pill's own _PILL_LABEL_SIZE is larger, so this -
# process/decision's shared size - is the worst-case readability floor).
# Diagram-correctness audit: 15.0 only cleared MIN_READABLE_PX, not this
# module's own comfortable-reading target (>=14px post-scale, raw >=18.5 -
# see LABEL_SIZE's docstring, ~line 62-67); this is likely the single most-
# generated diagram kind, so the gap mattered most here. Matches LABEL_SIZE.
STANDARD_FLOWCHART_LABEL_SIZE = 19.0
_MIN_PROCESS_BOX_W = 220.0
_MAX_PROCESS_BOX_W = 380.0
_MIN_PROCESS_BOX_H = 70.0
_MIN_DECISION_BOX_W = 220.0
_MAX_DECISION_BOX_W = 380.0
_MIN_DECISION_BOX_H = 130.0


def _draw_process_box(
    node: DiagramNode, *, cx: float, cy: float, width: float, height: float, theme: TemplateTheme,
    colors: tuple[str, str], base_size: float = STANDARD_FLOWCHART_LABEL_SIZE,
    min_size: float = STANDARD_FLOWCHART_LABEL_SIZE,
) -> str:
    """An ordinary process step - a plain rounded rectangle, label only.
    Never `node.detail` inside the box - a node's full explanation belongs
    in the Key table below (_key_table_rows), the same rule the ring/wheel
    rendering already follows; `detail`, when set, still reaches the hover
    tooltip. `base_size`/`min_size` default to the fixed flowchart label
    size every pre-existing caller already relied on - only
    `_layout_decision_tree`'s own proactive shrink-to-fit (see its own
    comment) passes a smaller, already-computed pair, so every other
    caller is unaffected."""
    tooltip = node.label.strip()
    if node.detail.strip():
        tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
    fill, stroke = colors
    label_color, _detail_color = _readable_text_colors(fill, theme)
    parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
    parts.append(
        f'<rect class="diagram-box" x="{cx - width / 2:.1f}" y="{cy - height / 2:.1f}" '
        f'width="{width:.1f}" height="{height:.1f}" rx="10" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
    )
    parts.append(
        _fit_boxed_text(
            cx, cy, node.label, width=width * 0.85, height=height * 0.7,
            color=label_color, theme=theme,
            base_size=base_size, min_size=min_size,
        )
    )
    return f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>'


def _ideal_process_box_size(node: DiagramNode, *, font_size: float | None = None) -> tuple[float, float]:
    """Sizes the box to its own label - the box grows to fit the text
    (never the other way around), the same "enlarge the shape, don't
    shrink or truncate the text" rule every shape in this module follows;
    `_fit_boxed_text`'s own shrink-to-fit inside `_draw_process_box` is
    only ever a defensive last resort once this already gave it generous
    room. `font_size`, when given, overrides the usual `_scaled_font_size
    (STANDARD_FLOWCHART_LABEL_SIZE)` - only `_layout_decision_tree`'s own
    proactive shrink-to-fit loop passes one, to size a box at the SAME
    smaller font it will actually be drawn at. The wrap-width budget and
    the min/max box width both scale down WITH it (not just the font) -
    a real, confirmed bug in an earlier version of this shrink-to-fit:
    `_wrap`'s own 300px budget was a fixed pixel value, so a long,
    already-wrapping label just packed more characters per line at the
    smaller font and kept the SAME ~390px box width regardless of how far
    the font shrank, making the whole shrink loop a no-op for exactly the
    multi-word labels it most needed to help."""
    label = node.label.strip() or "—"
    requested = font_size if font_size is not None else STANDARD_FLOWCHART_LABEL_SIZE
    box_scale = min(1.0, requested / STANDARD_FLOWCHART_LABEL_SIZE)
    font_size = _scaled_font_size(requested)
    # max_lines deliberately unbounded (999, not a real cap) - a real,
    # confirmed bug: an earlier version capped this at 3, so _wrap ITSELF
    # silently truncated an unusually long label with "…" right here,
    # during SIZING, before _draw_process_box's own _fit_boxed_text ever
    # got a chance to give it room - the box was being sized to an
    # already-mutilated line list. Mirrors _circle_node's own fix for the
    # identical class of bug.
    lines = _wrap(label, font_size=font_size, width=300.0 * box_scale, max_lines=999, bold=True) or [label]
    longest = max(len(line) for line in lines)
    line_w = longest * font_size * _BOLD_RATIO
    text_h = len(lines) * font_size * LINE_HEIGHT
    width = max(_MIN_PROCESS_BOX_W * box_scale, min(_MAX_PROCESS_BOX_W * box_scale, (line_w + 32.0) / 0.85))
    height = max(_MIN_PROCESS_BOX_H * box_scale, (text_h + 24.0) / 0.7)
    return width, height


def _ideal_decision_box_size(node: DiagramNode, *, font_size: float | None = None) -> tuple[float, float]:
    """Mirrors `_layout_flow_chart`'s own (still kept, still used for
    backward compatibility) `_ideal_decision_size` - reimplemented
    standalone here, deliberately not extracted/shared, so this change can
    never put that already-stable function's own behaviour at risk.
    `_draw_diamond`'s own usable text area is (width*0.5, height*0.5) - a
    rhombus is only that wide/tall at its own midline - so the diamond is
    sized well past the label's own raw footprint. max_lines deliberately
    unbounded - see _ideal_process_box_size's own comment on the identical
    truncate-during-sizing bug this avoids. `font_size`, when given,
    overrides the usual `_scaled_font_size(STANDARD_FLOWCHART_LABEL_SIZE)` -
    see _ideal_process_box_size's matching parameter, and its own comment
    on why the wrap budget and min/max width below scale down WITH it
    (not just the font), for why."""
    label = node.label.strip() or "?"
    requested = font_size if font_size is not None else STANDARD_FLOWCHART_LABEL_SIZE
    box_scale = min(1.0, requested / STANDARD_FLOWCHART_LABEL_SIZE)
    font_size = _scaled_font_size(requested)
    wrap_budget = 260.0 * box_scale
    lines = _wrap(label, font_size=font_size, width=wrap_budget, max_lines=999, bold=True) or [label]
    longest = max(len(line) for line in lines)
    line_w = longest * font_size * _BOLD_RATIO
    width = max(_MIN_DECISION_BOX_W * box_scale, min(_MAX_DECISION_BOX_W * box_scale, (line_w + 24.0) / 0.5))
    # A real, confirmed bug (pre-dating this specific function - it was
    # already live in flow_chart's own decision diamonds, just never hit
    # by a long-enough label in that kind's own tests): the wrap above
    # assumes a FIXED 260px budget no matter where `width` actually lands.
    # Once _MAX_DECISION_BOX_W caps it, the diamond's own usable text area
    # (width*0.5, per this function's own docstring) can end up NARROWER
    # than that 260px assumption - under-counting how many lines the
    # label really needs and truncating it at draw time. Re-wrap at the
    # REAL usable width once it's known; height has no cap, so it simply
    # grows to fit however many lines that turns out to need, same "grow,
    # never truncate" rule every shape in this module already follows.
    #
    # The 12.0 subtracted here is _fit_boxed_text's own 2*padding (default
    # padding=6.0) - a real, confirmed bug: `_draw_diamond` hands
    # `_fit_boxed_text` a usable area of (width*0.5, height*0.5), but
    # `_fit_boxed_text` itself then shrinks THAT by another 2*padding
    # before wrapping. Comparing/re-wrapping against the bare `width*0.5`
    # here (without that same 12px) let this function believe a label
    # would fit in fewer lines than `_fit_boxed_text` actually had room
    # for at draw time - sizing the box exactly one line too short and
    # triggering `_fit_boxed_text`'s own last-resort ellipsis truncation
    # even though simply growing the box one line taller (which this
    # function is free to do - height has no cap) would have avoided it
    # entirely. Confirmed via a real decision_tree case: a 65-character
    # root-decision label truncated mid-sentence at EVERY font size this
    # function was asked to size at, always exactly one line short.
    usable_w = max(width * 0.5 - 12.0, 10.0)
    if usable_w < wrap_budget:
        lines = _wrap(label, font_size=font_size, width=usable_w, max_lines=999, bold=True) or [label]
    text_h = len(lines) * font_size * LINE_HEIGHT
    height = max(_MIN_DECISION_BOX_H * box_scale, (text_h + 24.0) / 0.5)
    return width, height


def _flowchart_role(node: DiagramNode, *, out_degree: int) -> str:
    """start/process/decision/end for one step of a standard flowchart -
    an explicit override (Edit Visuals: the flowchart editor) wins first,
    then real structure (2+ outgoing edges IS a decision, by construction,
    same rule _layout_flow_chart's own role_of already uses), then a
    literal start/end label match.

    Deliberately NO first/last-position fallback (unlike the ring's own
    _ring_role_of, or the old _layout_flow_chart's role_of): a real,
    confirmed bug - `_draw_pill`'s oval is a fixed, non-growing size
    (correct for a genuinely short "Start"/"End" label, the only thing a
    real flowchart ever puts there), so misclassifying an ordinary,
    possibly LONG first/last process step as "start"/"end" just because
    of its position forced its label into a shape that can't grow to fit
    it, truncating with "…" - the exact bug this whole rendering change
    exists to remove. A node that isn't explicitly marked start/end
    (override or label) is simply an ordinary process step by default,
    which CAN grow (see _ideal_process_box_size) - the safe default."""
    override = node.role.strip().lower()
    if override in ("start", "process", "decision", "end"):
        return override
    if out_degree >= 2:
        return "decision"
    label = node.label.strip().lower()
    if label in _RING_START_WORDS:
        return "start"
    if label in _RING_END_WORDS:
        return "end"
    return "process"


def _flowchart_side_connector(
    x1: float, y1: float, x2: float, y2: float, *, rail_x: float, theme: TemplateTheme
) -> str:
    """A secondary connector (a decision's alternate branch, a loop back
    to an earlier step) - out the source's own right edge, straight down
    (or up) a vertical "rail" placed far enough right to clear every node
    it passes, then left into the target's own right edge - the standard
    flowchart convention for a skip-ahead/loop-back branch, drawn as
    straight right-angle segments (`stroke-linejoin="round"` only softens
    the two corners, it never curves the segments themselves). Replaces an
    earlier free-floating curved bow: a real, confirmed complaint (with a
    screenshot) that it read as a stray circular arc hanging in empty
    space, not a connector - it started/ended at an arbitrary offset from
    each node's own CENTRE rather than touching its actual edge, so it
    never visibly touched either shape. `x1`/`y1`/`x2`/`y2` here are each
    node's own real edge point, so this one now visibly starts and ends on
    the shapes it connects. Never carries a label, same as every other
    connector this module's textbook-style kinds draw."""
    return (
        f'<path d="M{x1:.1f},{y1:.1f} L{rail_x:.1f},{y1:.1f} L{rail_x:.1f},{y2:.1f} L{x2:.1f},{y2:.1f}" '
        f'fill="none" stroke="{theme.accent_color}" stroke-width="2" stroke-linejoin="round" '
        f'marker-end="url(#diagram-arrow)"/>'
    )



def _layout_standard_flowchart(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float,
    gap_scale: float = 1.0,
) -> tuple[list[str], float, float]:
    """Textbook-style standard flowchart for flow_chart/process (cycle
    stays on the ring - see _layout_ring_process): a single, clean
    vertical column of conventional symbols - oval for start/end,
    rectangle for an ordinary step, diamond for a decision - connected
    top to bottom by arrows.

    Diagram-correctness audit: a decision's own branch meaning ("Yes"/"No")
    used to sit directly ON its outgoing arrow as a small pill - a real,
    confirmed complaint from an actual generated course (several short
    annotation labels - "log", "cache write; log...", "policy filter..." -
    crowded right next to the arrows and each other, reading as clutter
    sitting on top of the lines, not a clean textbook diagram). No edge
    label is ever drawn on or beside a line in this layout any more - every
    one is collected instead into a plain numbered Key list below the
    diagram (same `_key_table_rows` component every ring/wheel kind already
    uses for its own node explanations), so the diagram itself stays pure
    shapes-and-arrows and every relationship's meaning is still fully
    documented, just never crowding the arrows themselves.

    Deliberately a SINGLE straight column (max ~7 steps, per the brief)
    rather than the old _layout_flow_chart's side-branching-column design:
    any edge that doesn't connect two consecutive nodes in the given
    order (a decision's secondary branch, a loop back) is drawn as a
    right-angle connector routed out to the side and back (see
    _flowchart_side_connector) instead of a persistent second column.

    `gap_scale` (see render_diagram_svg_fitting /
    app.course.document.diagram_compaction) only compacts the vertical
    gap between consecutive nodes - node/box sizes and font are never
    touched by it."""
    if not nodes:
        return [], CANVAS_WIDTH, 0.0

    _, out_edges = _flow_degrees(nodes, edges)
    index_by_id = {n.id: i for i, n in enumerate(nodes) if n.id}
    edge_by_pair = {(e.source, e.target): e for e in edges}

    cx = CANVAS_WIDTH / 2
    gap = 50.0 * gap_scale
    y = top
    elements = [_arrow_marker("diagram-arrow", theme.accent_color)]
    positions: list[tuple[float, float, float]] = []  # (cx, top_y, bottom_y)
    widths: list[float] = []  # each node's own drawn width, for side-connector clearance
    label_by_id = {n.id: n.label for n in nodes if n.id}
    # Every labelled edge's meaning, collected here instead of drawn on the
    # diagram itself - see this function's own docstring.
    key_entries: list[tuple[str, str, str]] = []

    for index, node in enumerate(nodes):
        out_degree = len(out_edges.get(node.id, []))
        role = _flowchart_role(node, out_degree=out_degree)
        colors = _node_colors(node, role)
        if role == "decision":
            width, height = _ideal_decision_box_size(node)
            svg = _draw_diamond(
                node, cx=cx, cy=y + height / 2, width=width, height=height, theme=theme, colors=colors,
                base_size=STANDARD_FLOWCHART_LABEL_SIZE, min_size=STANDARD_FLOWCHART_LABEL_SIZE,
            )
        elif role in ("start", "end"):
            width, height = _PILL_W, _PILL_H
            svg = _draw_pill(node, cx=cx, cy=y + height / 2, theme=theme, colors=colors)
        else:
            width, height = _ideal_process_box_size(node)
            svg = _draw_process_box(node, cx=cx, cy=y + height / 2, width=width, height=height, theme=theme, colors=colors)
        elements.append(svg)
        positions.append((cx, y, y + height))
        widths.append(width)
        y += height + gap

    for i in range(len(nodes) - 1):
        # A real, confirmed bug: this used to draw the straight column
        # arrow between every consecutive PAIR OF NODES unconditionally,
        # by list position alone, never checking whether a real edge
        # actually connects them - correct for a genuine pure chain (where
        # the model's own node order always matches its edge order), but a
        # silent false connection for anything else: a real case this
        # fixes, an 8-step deployment chain whose node list continued
        # straight into a branched canary-rollout decision subflow (a
        # decision's OWN branch targets listed after it, not spliced into
        # one single chain order) drew three invented arrows - dead-end
        # "Observe and iterate" straight into the next decision, one dead
        # end straight into an unrelated sibling branch's first box, and
        # "Retain logs..." straight into a completely different branch's
        # own dead end - none of which the spec's own edges ever said was
        # connected. Skipping the pair when no real edge backs it costs
        # nothing: that pair's own REAL incoming/outgoing edges (if any)
        # still reach it below, via the side-connector sweep over every
        # edge whose source/target aren't simply consecutive by index. A
        # spec with NO edges at all (is_usable() never actually requires
        # flow_chart/process to have any) has no connectivity data to go
        # on either way - keep the old "assume list order is the flow"
        # behaviour for that one narrow legacy case, rather than leaving
        # every node to sit disconnected with no arrows whatsoever.
        straight_edge = edge_by_pair.get((nodes[i].id, nodes[i + 1].id))
        if not straight_edge and edges:
            continue
        bottom = positions[i][2]
        top2 = positions[i + 1][1]
        elements.append(
            f'<line x1="{cx:.1f}" y1="{bottom:.1f}" x2="{cx:.1f}" y2="{top2:.1f}" '
            f'stroke="{theme.accent_color}" stroke-width="2.5" marker-end="url(#diagram-arrow)"/>'
        )
        if straight_edge and straight_edge.label.strip():
            key_entries.append((
                "", f"{label_by_id.get(straight_edge.source, '')} → {label_by_id.get(straight_edge.target, '')}",
                straight_edge.label.strip(),
            ))

    # Rails already claimed by an earlier side connector, as (y_lo, y_hi,
    # rail_x) - a second connector whose own y-range overlaps an earlier
    # one's is pushed further out past it (never onto the same rail_x), so
    # two independent side connectors can never run down the exact same
    # vertical line even when they both skip over the same stretch of
    # nodes (a real, confirmed case: a "Route" decision's two branches
    # reconverging on a shared "End" node needs one connector for each
    # branch, and their y-ranges overlap).
    placed_rails: list[tuple[float, float, float]] = []
    # How many side connectors have already attached to a given node's own
    # right edge - whether that node was the SOURCE of one connector (its
    # exit point) or the TARGET of another (its entry point); both ends
    # draw from this one shared counter. Without it, a node that is BOTH a
    # decision's quick-exit source AND a separate loop-back's own target
    # (a real, confirmed case on a generated "latency measurement workflow"
    # flow_chart) had its exit stub and its entry stub both default to the
    # exact same right-edge centre point, so their horizontal runs were
    # perfectly collinear and overlapped rather than two distinct lines.
    _right_edge_attachment_count: dict[int, int] = {}

    def _right_edge_y_offset(node_index: int, base_y: float) -> float:
        n = _right_edge_attachment_count.get(node_index, 0)
        _right_edge_attachment_count[node_index] = n + 1
        if n == 0:
            return base_y
        # >= diagram_render_qa's own _DUPLICATE_LANDING_TOLERANCE (20px), or
        # two landings on the same side still read as one ambiguous arrow.
        magnitude = 24.0 * ((n + 1) // 2)
        return base_y + (magnitude if n % 2 == 1 else -magnitude)

    for edge in edges:
        si, ti = index_by_id.get(edge.source), index_by_id.get(edge.target)
        if si is None or ti is None or ti == si + 1:
            continue  # already drawn as the straight consecutive arrow above
        lo, hi = min(si, ti), max(si, ti)
        # The vertical rail must clear every node's own right edge from
        # source to target INCLUSIVE (the rail starts/ends level with
        # those two nodes too, not just the ones strictly between them) -
        # a wide box anywhere in that range (e.g. a long-labelled process
        # step) would otherwise sit right under the connector, the real
        # bug this clearance math fixes (see _flowchart_side_connector's
        # own docstring for the other real bug this geometry also fixes -
        # the connector visibly touching each node's actual edge now,
        # not a point floating off its centre).
        rail_x = max(positions[i][0] + widths[i] / 2.0 for i in range(lo, hi + 1)) + 40.0
        x1 = positions[si][0] + widths[si] / 2.0
        y1 = _right_edge_y_offset(si, (positions[si][1] + positions[si][2]) / 2)
        x2 = positions[ti][0] + widths[ti] / 2.0
        y2 = _right_edge_y_offset(ti, (positions[ti][1] + positions[ti][2]) / 2)
        y_lo, y_hi = min(y1, y2), max(y1, y2)
        for p_lo, p_hi, p_rail in placed_rails:
            if y_lo < p_hi and p_lo < y_hi:  # overlapping y-ranges
                rail_x = max(rail_x, p_rail + 40.0)
        placed_rails.append((y_lo, y_hi, rail_x))
        elements.append(_flowchart_side_connector(x1, y1, x2, y2, rail_x=rail_x, theme=theme))
        if edge.label.strip():
            key_entries.append((
                "", f"{label_by_id.get(edge.source, '')} → {label_by_id.get(edge.target, '')}",
                edge.label.strip(),
            ))

    bottom = positions[-1][2]
    if key_entries:
        key_rows, key_h = _key_table_rows(key_entries, top=bottom + 24.0, width=CANVAS_WIDTH - 2 * MARGIN, theme=theme)
        elements.extend(key_rows)
        bottom += 24.0 + key_h
    return elements, CANVAS_WIDTH, (bottom - top)


# --- flow_chart/process: multiple visual styles ---------------------------
#
# Diagram-variety fix (client-confirmed complaint, real course audit): every
# flow_chart/process diagram looked identical regardless of content - the
# same single vertical oval/rectangle/diamond column every time
# (`_layout_standard_flowchart` above). That rendering is still the ONLY
# one that can correctly draw a real decision/branch (a node with 2+
# outgoing edges, or an explicit `role="decision"`) - see
# `_flow_chart_style`'s own `allow_standard_only` parameter - but a plain,
# non-branching sequence (the overwhelming majority of real flow_chart/
# process content) can read just as clearly, and far less repetitively, as
# one of the styles below. `_render_diagram_svg`'s own dispatch picks
# between all of them, deterministically per diagram (see
# `_flow_chart_style`), so the SAME spec always renders the SAME way on
# every regeneration while DIFFERENT diagrams across a course naturally
# land on different looks - the actual fix for "every flow chart looks the
# same", without any change to how the model authors a flow_chart/process
# spec (still plain `nodes`/`edges`, exactly as always).
_FLOW_CHART_STYLES = ("standard", "ribbon", "step_cards", "zigzag", "banner", "scurve", "ring", "chain")


def flow_chart_allow_standard_only(nodes: list[DiagramNode], edges: list[DiagramEdge]) -> bool:
    """True exactly when a flow_chart/process diagram's own structure
    REQUIRES the standard oval/rectangle/diamond layout - a genuine
    decision/branch (only "standard" can draw one) or a node count outside
    the alt styles' own safe 2-9 range - never a stylistic choice. A
    module-level function (not nested in `_flow_chart_style`) so `app.
    services.diagram_service`'s course-level style-diversity pass (see
    app.services.diagram_style_diversity's own module docstring) can ask
    this SAME question before deciding whether a diagram is even eligible
    to be diversified - both call sites now agree on exactly which diagrams
    are forced, instead of two independently maintained copies of this rule
    risking drift."""
    _, out_edges = _flow_degrees(nodes, edges)
    has_branch = any(len(v) >= 2 for v in out_edges.values()) or any(
        n.role.strip().lower() == "decision" for n in nodes
    )
    return has_branch or not (2 <= len(nodes) <= 9)


def _flow_chart_style(spec_key: str, *, allow_standard_only: bool, override: str = "") -> str:
    """Which of `_FLOW_CHART_STYLES` a flow_chart/process diagram renders
    as - see this function's own module comment just above.
    `allow_standard_only` (see `flow_chart_allow_standard_only`) always
    wins outright - a genuine decision/branch diagram is never diversified
    away from the one style that can actually draw a branch. Otherwise
    `override` (course-level style-diversity fix - see app.services.
    diagram_style_diversity's own module docstring): when it names one of
    `_FLOW_CHART_STYLES`, it wins - the course-level pass already decided
    this diagram should use a style OTHER than its natural hash-based pick,
    because an earlier same-kind diagram in the same course already used
    that one. Blank, or naming anything else (stale, or simply never set),
    falls through to the deterministic pick below exactly as before: a
    sha256 digest of the diagram's own title + node labels (never Python's
    randomized `hash()`, which differs between process restarts and would
    make the SAME content's look flicker across re-renders), so the SAME
    spec with no override always renders the SAME way."""
    if allow_standard_only:
        return "standard"
    if override in _FLOW_CHART_STYLES:
        return override
    digest = hashlib.sha256(spec_key.encode("utf-8")).digest()
    return _FLOW_CHART_STYLES[digest[0] % len(_FLOW_CHART_STYLES)]


def _process_role(node: DiagramNode) -> str:
    """start/end/process for one step of a non-branching flow_chart/process
    ALT style (ribbon/step_cards/zigzag - never "decision": a spec with any
    real branch always renders via `_layout_standard_flowchart` instead,
    see `_flow_chart_style`'s own `allow_standard_only`). An explicit
    override (Edit Visuals: the flowchart editor) wins first, then a
    literal start/end label match - same convention `_flowchart_role`/
    `_ring_role_of` already use elsewhere in this module. Diagram-
    correctness regression guard: flow_chart's green=start/red=end
    colouring is a fixed, universal convention that must stay fixed
    regardless of the theme's own cycling palette
    (`test_diagram_palette_never_affects_a_semantic_colour_kind`) - calling
    this (and using its result with `_node_colors`, not `_cycling_color`,
    for "start"/"end") is what keeps that true for every alt style too, not
    only the original oval/rectangle/diamond column."""
    override = node.role.strip().lower()
    if override in ("start", "process", "end"):
        return override
    label = node.label.strip().lower()
    if label in _RING_START_WORDS:
        return "start"
    if label in _RING_END_WORDS:
        return "end"
    return "process"


_RIBBON_BADGE_R = 28.0
_RIBBON_NOTCH = 26.0
_RIBBON_GAP = 22.0
_RIBBON_TEXT_PAD = 22.0


def _layout_process_ribbon(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float, gap_scale: float = 1.0,
) -> tuple[list[str], float]:
    """A vertical stack of colour-coded "arrow ribbon" steps: a big,
    overlapping numbered circle beside a flat bar whose right edge comes to
    a point - the real presentation-software "arrow process" SmartArt look,
    each step in its own accent colour from the theme's cycling palette
    (`_cycling_color`) - visually distinct from `_layout_standard_
    flowchart`'s oval/rectangle/diamond column. For a PURE, non-branching
    sequence only (see this kind's own style-rotation comment above) -
    nodes render in LIST ORDER, edges are not consulted, the same
    convention every other ordered "process strip" kind in this module
    (`_layout_chevron_process`/`_layout_timeline`/`_layout_staircase_
    process`) already uses."""
    if not nodes:
        return [], 0.0

    badge_r = _RIBBON_BADGE_R
    bar_x = MARGIN + 2 * badge_r + 14.0
    bar_w = CANVAS_WIDTH - MARGIN - bar_x
    label_size = _scaled_font_size(LABEL_SIZE)
    detail_size = _scaled_font_size(DETAIL_SIZE)
    text_x = bar_x + _RIBBON_TEXT_PAD
    text_w = bar_w - _RIBBON_NOTCH - _RIBBON_TEXT_PAD - 16.0
    gap = _RIBBON_GAP * gap_scale

    elements: list[str] = []
    y = top
    prev_badge_bottom: tuple[float, float] | None = None
    for index, node in enumerate(nodes):
        role = _process_role(node)
        if role in ("start", "end"):
            bar_fill, stroke = _node_colors(node, role)
        else:
            bar_fill, stroke = _cycling_color_bold(node, theme, index)
        label_color, detail_color = _readable_text_colors(bar_fill, theme)
        label_lines = _wrap(node.label, font_size=label_size, width=text_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=text_w, max_lines=999)
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        bar_h = max(2 * badge_r + 8.0, text_h + 2 * _RIBBON_TEXT_PAD)

        bar_y = y
        bar_cy = bar_y + bar_h / 2
        badge_cx, badge_cy = MARGIN + badge_r, bar_cy

        if prev_badge_bottom is not None:
            elements.append(
                f'<line x1="{prev_badge_bottom[0]:.1f}" y1="{prev_badge_bottom[1]:.1f}" '
                f'x2="{badge_cx:.1f}" y2="{badge_cy - badge_r - 4.0:.1f}" '
                f'stroke="{theme.border_color}" stroke-width="2" stroke-dasharray="3 5"/>'
            )

        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        points = (
            f"{bar_x:.1f},{bar_y:.1f} {bar_x + bar_w - _RIBBON_NOTCH:.1f},{bar_y:.1f} "
            f"{bar_x + bar_w:.1f},{bar_cy:.1f} {bar_x + bar_w - _RIBBON_NOTCH:.1f},{bar_y + bar_h:.1f} "
            f"{bar_x:.1f},{bar_y + bar_h:.1f}"
        )
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        parts.append(
            f'<polygon class="diagram-box" points="{points}" fill="{bar_fill}" '
            f'stroke="{stroke}" stroke-width="2" filter="url(#{_SHADOW_FILTER_ID})"/>'
        )
        parts.append(
            f'<circle cx="{badge_cx:.1f}" cy="{badge_cy:.1f}" r="{badge_r:.1f}" fill="{stroke}" '
            f'filter="url(#{_SHADOW_FILTER_ID})"/>'
        )
        parts.append(_sheen_overlay_circle(badge_cx, badge_cy, badge_r))
        parts.append(
            f'<text x="{badge_cx:.1f}" y="{badge_cy + 7.0:.1f}" font-size="22" font-weight="700" '
            f'fill="#ffffff" text-anchor="middle" font-family="{escape(theme.font_family)}">{index + 1}</text>'
        )
        label_svg, label_h = _text(
            text_x, bar_y + _RIBBON_TEXT_PAD + label_size * 0.85, label_lines,
            font_size=label_size, weight=700, color=label_color,
            font_family=theme.font_family, anchor="start",
        )
        parts.append(label_svg)
        if detail_lines:
            detail_svg, _ = _text(
                text_x, bar_y + _RIBBON_TEXT_PAD + label_h + detail_size * 0.85 + 6.0, detail_lines,
                font_size=detail_size, weight=400, color=detail_color,
                font_family=theme.font_family, anchor="start",
            )
            parts.append(detail_svg)
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')

        prev_badge_bottom = (badge_cx, badge_cy + badge_r + 4.0)
        y = bar_y + bar_h + gap

    return elements, (y - gap - top)


_STEP_CARD_W = 190.0
_STEP_CARD_GAP_X = 46.0
_STEP_CARD_GAP_Y = 56.0
_STEP_CARD_ROW_ARROW_GAP = 8.0
_STEP_CARD_LABEL_SIZE = 18.0
_STEP_CARD_DETAIL_SIZE = 14.5
_STEP_CARD_HEADER_H = 78.0
_STEP_CARD_ICON_R = 24.0
_STEP_CARD_NUM_R = 13.0
_STEP_CARD_CORNER_R = 14.0
_STEP_CARD_DOT_R = 3.2
_STEP_CARD_DOT_GAP = 9.0


def _step_card_dot_diamond(mx: float, my: float, color: str) -> str:
    """The small 4-dot diamond connector between two adjacent step cards -
    the real presentation-software "dotted divider" look, visually
    distinct from this module's usual line+arrowhead connector (reference
    infographic template's own step-card style uses this instead of an
    arrow, since the cards' own left-to-right ORDER already reads as the
    sequence - see `_layout_process_step_cards`'s own docstring). Purely
    decorative: a single `class="diagram-icon"` group, excluded from
    geometry QA the same way every other decorative connector in this
    module already is (see `_layout_process_banner`'s own background
    arrow for the full reasoning)."""
    gap = _STEP_CARD_DOT_GAP
    r = _STEP_CARD_DOT_R
    points = [(mx, my - gap), (mx + gap, my), (mx, my + gap), (mx - gap, my)]
    dots = "".join(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="{r:.1f}" fill="{color}"/>' for px, py in points)
    return f'<g class="diagram-icon">{dots}</g>'


def _layout_process_step_cards(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float, gap_scale: float = 1.0,
) -> tuple[list[str], float]:
    """A row of cards, each a solid-coloured rounded-top header (icon in a
    white circle, a small number pill in the header's own top-right
    corner) over a plain light body (bold title, wrapped detail) -
    connected left-to-right by a small 4-dot diamond (see
    `_step_card_dot_diamond`), wrapping to a new row (like a printed
    paragraph, still joined by the usual rail+arrow there - a dot diamond
    reads as "next card over", not "next row down") once the strip would
    otherwise run off the page. The real presentation-software "step
    cards"/"SmartArt process" look - visually distinct from both `_layout_
    standard_flowchart`'s vertical column and `_layout_process_ribbon`'s
    arrow bars (see this kind's own style-rotation comment above). For a
    PURE, non-branching sequence only - nodes render in LIST ORDER, edges
    are not consulted, same convention every other ordered "process strip"
    kind in this module already uses."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    label_size = _scaled_font_size(_STEP_CARD_LABEL_SIZE)
    detail_size = _scaled_font_size(_STEP_CARD_DETAIL_SIZE)
    card_w = _STEP_CARD_W
    inner_w = card_w - 32.0
    gap_x, gap_y = _STEP_CARD_GAP_X, _STEP_CARD_GAP_Y * gap_scale
    per_row = max(1, min(count, int((CANVAS_WIDTH - 2 * MARGIN + gap_x) // (card_w + gap_x))))
    rows = math.ceil(count / per_row)
    header_h = _STEP_CARD_HEADER_H

    # Every card on one row shares the same height - an uneven row (one
    # short card, one tall) reads as sloppy, the same "uniform row" rule
    # `_layout_chevron_process`'s own fixed-width chevrons already follow
    # for width. max_lines is deliberately unbounded (999) for the same
    # "grow, never truncate" reason every shape in this module follows.
    card_lines: list[tuple[list[str], list[str]]] = []
    card_text_h: list[float] = []
    for node in nodes:
        label_lines = _wrap(node.label, font_size=label_size, width=inner_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=inner_w, max_lines=999)
        card_lines.append((label_lines, detail_lines))
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 8.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        card_text_h.append(text_h)

    elements = [_arrow_marker("diagram-arrow", theme.accent_color)]
    node_elements: list[str] = []
    centers: list[tuple[float, float, float, float]] = []  # (cx, cy, half_w, half_h)
    header_cys: list[float] = []
    y = top
    index = 0
    for _row in range(rows):
        row_count = min(per_row, count - index)
        row_w = row_count * card_w + (row_count - 1) * gap_x
        row_start_x = MARGIN + (CANVAS_WIDTH - 2 * MARGIN - row_w) / 2
        body_h = max(card_text_h[index : index + row_count], default=0.0) + 30.0
        card_h = header_h + body_h
        card_top = y
        for col in range(row_count):
            node = nodes[index]
            label_lines, detail_lines = card_lines[index]
            cx = row_start_x + col * (card_w + gap_x) + card_w / 2
            card_left = cx - card_w / 2
            role = _process_role(node)
            if role in ("start", "end"):
                header_fill, stroke = _node_colors(node, role)
            else:
                header_fill, stroke = _cycling_color_bold(node, theme, index)
            label_color, detail_color = _readable_text_colors(header_fill, theme)
            tooltip = node.label.strip()
            if node.detail.strip():
                tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
            parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
            parts.append(
                f'<rect class="diagram-box" x="{card_left:.1f}" y="{card_top:.1f}" width="{card_w:.1f}" '
                f'height="{card_h:.1f}" rx="{_STEP_CARD_CORNER_R:.1f}" fill="{theme.surface_color}" '
                f'stroke="{theme.border_color}" stroke-width="2" filter="url(#{_SHADOW_FILTER_ID})"/>'
            )
            header_path = _rounded_top_rect_path(card_left, card_top, card_w, header_h, _STEP_CARD_CORNER_R)
            # Same `class="diagram-icon"` reasoning `_layout_process_chain`'s
            # own header band already documents - a plain `<path>` with no
            # icon-exempt class is misread by diagram_render_qa's edge
            # scanner as an edge tracing along the card's own top border.
            parts.append(f'<path class="diagram-icon" d="{header_path}" fill="{header_fill}"/>')
            header_cy = card_top + header_h / 2
            icon_cx = card_left + card_w * 0.38
            # Real, confirmed quality bug: this drew an empty white circle
            # with nothing inside it on EVERY card, since the writer prompt
            # never told the model `icon` applied to flow_chart at all - a
            # permanent, pointless decorative hole in every step_cards
            # diagram ever generated. DIAGRAM_SYSTEM now does tell it to set
            # `icon` for flow_chart (see DiagramNode.icon's own field
            # comment), so only draw the circle+icon together when one is
            # actually present - an untitled blank circle looks unfinished,
            # while simply not drawing it is a normal, clean header.
            icon_svg = _draw_icon(node.icon, cx=icon_cx, cy=header_cy, r=_STEP_CARD_ICON_R * 0.62, color=stroke)
            if icon_svg:
                parts.append(f'<circle cx="{icon_cx:.1f}" cy="{header_cy:.1f}" r="{_STEP_CARD_ICON_R:.1f}" fill="{theme.surface_color}"/>')
                parts.append(icon_svg)
            # No digit fallback here even when there's no real icon (unlike
            # `_icon_badge`'s own merged icon/number circle) - this style
            # already shows the step number in its own dedicated corner
            # badge below, so repeating it here would show the same digit
            # TWICE on one card - confirmed via a real render before this
            # fix.
            num_cx = card_left + card_w - _STEP_CARD_NUM_R - 10.0
            num_cy = card_top + _STEP_CARD_NUM_R + 10.0
            parts.append(f'<circle cx="{num_cx:.1f}" cy="{num_cy:.1f}" r="{_STEP_CARD_NUM_R:.1f}" fill="{theme.surface_color}"/>')
            parts.append(
                f'<text x="{num_cx:.1f}" y="{num_cy + 4.5:.1f}" font-size="13" font-weight="800" '
                f'fill="{stroke}" text-anchor="middle" font-family="{escape(theme.font_family)}">{index + 1}</text>'
            )
            text_top = card_top + header_h + 16.0
            label_svg, label_h = _text(
                cx, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
                color=theme.text_color, font_family=theme.font_family,
            )
            parts.append(label_svg)
            if detail_lines:
                detail_svg, _ = _text(
                    cx, text_top + label_h + 6.0 + detail_size * 0.85, detail_lines,
                    font_size=detail_size, weight=400, color=theme.muted_color, font_family=theme.font_family,
                )
                parts.append(detail_svg)
            node_elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
            centers.append((cx, card_top + card_h / 2, card_w / 2, card_h / 2))
            header_cys.append(header_cy)
            index += 1
        y = card_top + card_h + gap_y

    connector_elements: list[str] = []
    index = 0
    for _row in range(rows):
        row_count = min(per_row, count - index)
        for col in range(row_count - 1):
            x1, _cy1, hw1, _ = centers[index + col]
            x2, _cy2, hw2, _ = centers[index + col + 1]
            mid_x = (x1 + hw1 + x2 - hw2) / 2
            mid_y = header_cys[index + col]
            connector_elements.append(_step_card_dot_diamond(mid_x, mid_y, theme.muted_color))
        if row_count > 0 and index + row_count < count:
            last_x, last_cy, last_hw, last_hh = centers[index + row_count - 1]
            next_x, next_cy, next_hw, next_hh = centers[index + row_count]
            rail_y = last_cy + last_hh + gap_y / 2
            # Root-cause fix (real, confirmed course render, a "Convert user
            # journey -> SLO & capacity plan" flow_chart): the rail's final
            # vertical segment used to run all the way to `next_cy -
            # next_hh`, the next card's own top edge, with `marker-end`
            # landing the arrowhead triangle exactly there - visually
            # confirmed as the tip piercing into/merging with the card's
            # coloured header band instead of pointing cleanly at it from
            # above. `_STEP_CARD_ROW_ARROW_GAP` pulls the tip back a few px
            # short of the edge, the same "arrow touches the box, doesn't
            # cross into it" clearance every other box-targeting connector
            # in this module already gets via `_shorten_to_box_edge`.
            arrow_tip_y = next_cy - next_hh - _STEP_CARD_ROW_ARROW_GAP
            connector_elements.append(
                f'<path d="M{last_x:.1f},{last_cy + last_hh:.1f} L{last_x:.1f},{rail_y:.1f} '
                f'L{next_x:.1f},{rail_y:.1f} L{next_x:.1f},{arrow_tip_y:.1f}" '
                f'fill="none" stroke="{theme.accent_color}" stroke-width="2.5" stroke-linejoin="round" '
                f'marker-end="url(#diagram-arrow)"/>'
            )
        index += row_count

    elements.extend(connector_elements)
    elements.extend(node_elements)
    return elements, (y - gap_y - top)


_ZIGZAG_CARD_W = 300.0
_ZIGZAG_GAP = 46.0
_ZIGZAG_MARKER_R = 22.0
_ZIGZAG_LABEL_SIZE = 18.0
_ZIGZAG_DETAIL_SIZE = 14.5
_ZIGZAG_STEM = 46.0


def _layout_process_zigzag(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float, gap_scale: float = 1.0,
) -> tuple[list[str], float]:
    """A serpentine "milestone" flow: steps alternate left/right of a single
    central spine, each anchored to a numbered circle marker on the spine
    by a short connector - the classic presentation-software "vertical
    bending process" SmartArt look, visually distinct from both the single
    straight oval/rectangle/diamond column and the ribbon/card styles (see
    this kind's own style-rotation comment above). For a PURE, non-
    branching sequence only - nodes render in LIST ORDER, edges are not
    consulted, same convention every other ordered "process strip" kind in
    this module already uses."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    cx = CANVAS_WIDTH / 2
    card_w = _ZIGZAG_CARD_W
    label_size = _scaled_font_size(_ZIGZAG_LABEL_SIZE)
    detail_size = _scaled_font_size(_ZIGZAG_DETAIL_SIZE)
    inner_w = card_w - 36.0
    marker_r = _ZIGZAG_MARKER_R
    stem = _ZIGZAG_STEM
    gap = _ZIGZAG_GAP * gap_scale

    node_elements: list[str] = []
    marker_centers: list[tuple[float, float]] = []
    y = top + marker_r
    for index, node in enumerate(nodes):
        side = -1 if index % 2 == 0 else 1
        role = _process_role(node)
        if role in ("start", "end"):
            card_fill, stroke = _node_colors(node, role)
        else:
            card_fill, stroke = _cycling_color_bold(node, theme, index)
        label_color, detail_color = _readable_text_colors(card_fill, theme)
        label_lines = _wrap(node.label, font_size=label_size, width=inner_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=inner_w, max_lines=999)
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 8.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        card_h = max(2 * marker_r, text_h + 32.0)

        marker_cy = y + card_h / 2
        marker_centers.append((cx, marker_cy))
        card_x = cx + marker_r + stem if side > 0 else cx - marker_r - stem - card_w
        card_cx = card_x + card_w / 2

        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        stem_x1 = cx + side * marker_r
        stem_x2 = card_x if side > 0 else card_x + card_w
        parts.append(
            f'<line x1="{stem_x1:.1f}" y1="{marker_cy:.1f}" x2="{stem_x2:.1f}" y2="{marker_cy:.1f}" '
            f'stroke="{stroke}" stroke-width="2.5"/>'
        )
        parts.append(
            f'<rect class="diagram-box" x="{card_x:.1f}" y="{y:.1f}" width="{card_w:.1f}" height="{card_h:.1f}" '
            f'rx="12" fill="{card_fill}" stroke="{stroke}" stroke-width="2" filter="url(#{_SHADOW_FILTER_ID})"/>'
        )
        text_top = y + (card_h - text_h) / 2
        label_svg, label_h = _text(
            card_cx, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
            color=label_color, font_family=theme.font_family,
        )
        parts.append(label_svg)
        if detail_lines:
            detail_svg, _ = _text(
                card_cx, text_top + label_h + 8.0 + detail_size * 0.85, detail_lines,
                font_size=detail_size, weight=400, color=detail_color, font_family=theme.font_family,
            )
            parts.append(detail_svg)
        parts.append(
            f'<circle cx="{cx:.1f}" cy="{marker_cy:.1f}" r="{marker_r:.1f}" fill="{stroke}" '
            f'filter="url(#{_SHADOW_FILTER_ID})"/>'
        )
        parts.append(_sheen_overlay_circle(cx, marker_cy, marker_r))
        parts.append(
            f'<text x="{cx:.1f}" y="{marker_cy + 6.0:.1f}" font-size="17" font-weight="700" '
            f'fill="#ffffff" text-anchor="middle" font-family="{escape(theme.font_family)}">{index + 1}</text>'
        )
        node_elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        y += card_h + gap

    bottom_y = y - gap
    connector_elements = [
        f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="{theme.border_color}" '
        f'stroke-width="2.5" marker-end="url(#diagram-arrow)"/>'
        for (x1, y1), (x2, y2) in zip(marker_centers, marker_centers[1:])
    ]
    elements = [_arrow_marker("diagram-arrow", theme.accent_color), *connector_elements, *node_elements]
    return elements, (bottom_y - top)


_BANNER_LABEL_SIZE = 16.0
_BANNER_DETAIL_SIZE = 14.0
_BANNER_GAP = 16.0
_BANNER_PAD = 20.0
_BANNER_ICON_ZONE = 90.0
_BANNER_ICON_R = 26.0
_BANNER_ARROW_NOTCH = 28.0


def _layout_process_banner(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float, gap_scale: float = 1.0,
) -> tuple[list[str], float]:
    """A stack of numbered banner rows laid over a single large arrow
    silhouette pointing down the page's right edge, each row's own icon
    badge riding the arrow itself - the real presentation-software "big
    arrow process" SmartArt look, visually distinct from every other
    flow_chart/process style (see this kind's own style-rotation comment
    above `_layout_process_ribbon`). For a PURE, non-branching sequence
    only - nodes render in LIST ORDER, edges are not consulted, same
    convention every other ordered "process strip" kind in this module
    already uses.

    The arrow is drawn once, behind every row, as a single
    `class="diagram-icon"` polygon - NOT one of this kind's real
    `diagram-box` node shapes - purely decorative background art every row
    legitimately sits on top of, the same reasoning `_layout_bridge_
    process`'s own arched band and `_layout_gantt_chart`'s own gridlines
    already document. Marking it `diagram-icon` (rather than adding yet
    another kind-name to app.services.diagram_render_qa's per-kind
    exemption tuples) is enough on its own: that class is excluded from
    every one of this module's absolute-coordinate geometry scans
    (overlap, edge-crossing, out-of-canvas) regardless of whether the
    shape's own coordinates are local or absolute - see `_iter_excluding_
    icons`'s own docstring."""
    if not nodes:
        return [], 0.0

    label_size = _scaled_font_size(_BANNER_LABEL_SIZE)
    detail_size = _scaled_font_size(_BANNER_DETAIL_SIZE)
    band_w = CANVAS_WIDTH - 2 * MARGIN - _BANNER_ICON_ZONE
    text_w = band_w - 2 * _BANNER_PAD
    gap = _BANNER_GAP * gap_scale

    # Measure every row's own height before placing any of them - the same
    # "measure, then place" order every other variable-height stack in this
    # module (ribbon, step_cards, zigzag, gauge_chart) already follows.
    rows: list[tuple[list[str], list[str], float]] = []
    for index, node in enumerate(nodes):
        heading = f"{index + 1:02d}  {node.label.strip() or '—'}"
        label_lines = _wrap(heading, font_size=label_size, width=text_w, max_lines=999, bold=True)
        detail_lines = _wrap(node.detail, font_size=detail_size, width=text_w, max_lines=999)
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        band_h = max(2 * _BANNER_ICON_R + 16.0, text_h + 2 * _BANNER_PAD)
        rows.append((label_lines, detail_lines, band_h))

    total_h = sum(h for _, _, h in rows) + gap * (len(rows) - 1)
    bottom = top + total_h

    arrow_left = MARGIN + band_w * 0.55
    arrow_tip_x = CANVAS_WIDTH - MARGIN
    arrow_mid_y = (top + bottom) / 2
    arrow_points = (
        f"{arrow_left:.1f},{top:.1f} {arrow_tip_x - _BANNER_ARROW_NOTCH:.1f},{top:.1f} "
        f"{arrow_tip_x:.1f},{arrow_mid_y:.1f} {arrow_tip_x - _BANNER_ARROW_NOTCH:.1f},{bottom:.1f} "
        f"{arrow_left:.1f},{bottom:.1f}"
    )
    elements: list[str] = [
        f'<polygon class="diagram-icon" points="{arrow_points}" fill="{theme.text_color}" opacity="0.92"/>'
    ]

    y = top
    for index, node in enumerate(nodes):
        label_lines, detail_lines, band_h = rows[index]
        role = _process_role(node)
        if role in ("start", "end"):
            band_fill, stroke = _node_colors(node, role)
        else:
            band_fill, stroke = _cycling_color_bold(node, theme, index)
        label_color, detail_color = _readable_text_colors(band_fill, theme)
        band_cy = y + band_h / 2
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        parts.append(
            f'<rect class="diagram-box" x="{MARGIN:.1f}" y="{y:.1f}" width="{band_w:.1f}" height="{band_h:.1f}" '
            f'rx="10" fill="{band_fill}" stroke="{stroke}" stroke-width="2"/>'
        )
        label_svg, label_h = _text(
            MARGIN + _BANNER_PAD, y + _BANNER_PAD + label_size * 0.85, label_lines, font_size=label_size,
            weight=700, color=label_color, font_family=theme.font_family, anchor="start",
        )
        parts.append(label_svg)
        if detail_lines:
            detail_svg, _ = _text(
                MARGIN + _BANNER_PAD, y + _BANNER_PAD + label_h + detail_size * 0.85 + 6.0, detail_lines,
                font_size=detail_size, weight=400, color=detail_color, font_family=theme.font_family,
                anchor="start",
            )
            parts.append(detail_svg)
        icon_cx = MARGIN + band_w + _BANNER_ICON_ZONE / 2
        icon_svg = _icon_badge(node, cx=icon_cx, cy=band_cy, theme=theme, color=stroke)
        if icon_svg:
            parts.append(icon_svg)
        else:
            parts.append(
                f'<circle cx="{icon_cx:.1f}" cy="{band_cy:.1f}" r="{_BANNER_ICON_R:.1f}" fill="{stroke}" '
                f'filter="url(#{_SHADOW_FILTER_ID})"/>'
            )
            parts.append(_sheen_overlay_circle(icon_cx, band_cy, _BANNER_ICON_R))
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        y += band_h + gap

    return elements, (y - gap - top)


_SCURVE_LABEL_SIZE = 17.0
_SCURVE_DETAIL_SIZE = 15.0
_SCURVE_PAD_X = 26.0
_SCURVE_ICON_R = 20.0
_SCURVE_CONNECTOR_H = 60.0
_SCURVE_ARROW_HALF_W = 36.0
_SCURVE_NUMBER_SIZE = 34.0
_SCURVE_CORNER_R = 20.0


def _layout_process_scurve(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float, gap_scale: float = 1.0,
) -> tuple[list[str], float]:
    """A vertical stack of full-width rounded-rectangle cards - a small
    icon badge top-left, a large bold step number in the card's own
    bottom-right corner - each joined to the next by one big, solid
    downward chevron - the real presentation-software "vertical process"
    SmartArt look (a bold connector arrow BETWEEN steps, unlike `_layout_
    process_banner`'s own single background arrow every row rides on top
    of, or `_layout_process_zigzag`'s own steps beside a spine) - visually
    distinct from every other flow_chart/process alt style (see this
    kind's own style-rotation comment above `_layout_process_ribbon`). For
    a PURE, non-branching sequence only - nodes render in LIST ORDER,
    edges are not consulted, same convention every other ordered "process
    strip" kind in this module already uses.

    Each connector is drawn as a single `class="diagram-icon"` polygon -
    purely decorative, exactly like `_layout_process_banner`'s own
    background arrow (see that function's docstring for why `diagram-icon`
    is the correct, already-exempt class rather than a new per-kind QA
    exemption) - so it can safely sit in the gap between two real
    `diagram-box` cards without ever being flagged as a stray shape."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    label_size = _scaled_font_size(_SCURVE_LABEL_SIZE)
    detail_size = _scaled_font_size(_SCURVE_DETAIL_SIZE)
    number_size = _scaled_font_size(_SCURVE_NUMBER_SIZE)
    card_x = MARGIN
    card_w = CANVAS_WIDTH - 2 * MARGIN
    # A fixed 2-digit budget (not the actual digit count) so the text
    # column's own width never shifts between e.g. step 9 and step 10.
    number_zone_w = number_size * 2 * _BOLD_RATIO + 24.0
    text_w = card_w - 2 * _SCURVE_PAD_X - 2 * _SCURVE_ICON_R - 16.0 - number_zone_w
    connector_h = max(44.0, _SCURVE_CONNECTOR_H * gap_scale)
    palette = _cycling_palette(theme)

    # Measure every card's own height before placing any of them - the
    # same "measure, then place" order every other variable-height stack
    # in this module (ribbon, step_cards, zigzag, banner) already follows.
    cards: list[tuple[list[str], list[str], float]] = []
    for node in nodes:
        label_lines = _wrap(node.label, font_size=label_size, width=text_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=text_w, max_lines=999)
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        # The card must be tall enough for BOTH the text block (starting
        # at the top, below the icon's own row) and the big corner number
        # sitting below it - never let the number's own reserved strip
        # overlap the text, regardless of which one is taller.
        card_h = max(
            2 * _SCURVE_PAD_X + 2 * _SCURVE_ICON_R,
            2 * _SCURVE_PAD_X + text_h + number_size + 20.0,
        )
        cards.append((label_lines, detail_lines, card_h))

    elements: list[str] = []
    y = top
    for index, node in enumerate(nodes):
        label_lines, detail_lines, card_h = cards[index]
        role = _process_role(node)
        if role in ("start", "end"):
            fill, stroke = _node_colors(node, role)
            fill = stroke
        else:
            fill, stroke = _cycling_color_bold(node, theme, index)
        label_color, detail_color = _readable_text_colors(fill, theme)

        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        parts.append(
            f'<rect class="diagram-box" x="{card_x:.1f}" y="{y:.1f}" width="{card_w:.1f}" height="{card_h:.1f}" '
            f'rx="{_SCURVE_CORNER_R:.1f}" fill="{fill}" stroke="{stroke}" stroke-width="2.5" '
            f'filter="url(#{_SHADOW_FILTER_ID})"/>'
        )
        icon_cx = card_x + _SCURVE_PAD_X + _SCURVE_ICON_R
        icon_cy = y + _SCURVE_PAD_X + _SCURVE_ICON_R
        # Real, confirmed quality bug (same fix as `_layout_process_step_
        # cards` above): only draw the circle+icon together when one is
        # actually present, not an empty decorative circle on every card.
        icon_svg = _draw_icon(node.icon, cx=icon_cx, cy=icon_cy, r=_SCURVE_ICON_R * 0.62, color=stroke)
        if icon_svg:
            parts.append(f'<circle cx="{icon_cx:.1f}" cy="{icon_cy:.1f}" r="{_SCURVE_ICON_R:.1f}" fill="{theme.surface_color}"/>')
            parts.append(icon_svg)
        # No digit fallback here - see the identical fix+comment in
        # `_layout_process_step_cards` above (same bug: this style already
        # shows the step number as its own big bottom-right digit, so
        # repeating it inside the icon circle when `node.icon` doesn't
        # resolve would show the same number twice on one card).

        # The big bottom-right step number - always anchored to THIS
        # card's own bottom-right corner, however tall the card grew.
        number_x = card_x + card_w - _SCURVE_PAD_X
        number_y = y + card_h - _SCURVE_PAD_X * 0.5
        parts.append(
            f'<text x="{number_x:.1f}" y="{number_y:.1f}" font-size="{number_size:.1f}" '
            f'font-weight="800" fill="{label_color}" text-anchor="end" '
            f'font-family="{escape(theme.font_family)}">{index + 1:02d}</text>'
        )

        text_x = icon_cx + _SCURVE_ICON_R + 16.0
        text_top = y + _SCURVE_PAD_X
        label_svg, label_h = _text(
            text_x, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
            color=label_color, font_family=theme.font_family, anchor="start",
        )
        parts.append(label_svg)
        if detail_lines:
            detail_svg, _ = _text(
                text_x, text_top + label_h + 6.0 + detail_size * 0.85, detail_lines, font_size=detail_size,
                weight=400, color=detail_color, font_family=theme.font_family, anchor="start",
            )
            parts.append(detail_svg)
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        y += card_h

        if index < count - 1:
            _next_fill, next_stroke = palette[(index + 1) % len(palette)]
            arrow_cx = card_x + card_w / 2
            rect_top = y + connector_h * 0.12
            rect_bottom = y + connector_h * 0.6
            tip_y = y + connector_h - connector_h * 0.12
            half_w = _SCURVE_ARROW_HALF_W
            points = (
                f"{arrow_cx - half_w * 0.55:.1f},{rect_top:.1f} {arrow_cx + half_w * 0.55:.1f},{rect_top:.1f} "
                f"{arrow_cx + half_w * 0.55:.1f},{rect_bottom:.1f} {arrow_cx + half_w:.1f},{rect_bottom:.1f} "
                f"{arrow_cx:.1f},{tip_y:.1f} {arrow_cx - half_w:.1f},{rect_bottom:.1f} "
                f"{arrow_cx - half_w * 0.55:.1f},{rect_bottom:.1f}"
            )
            elements.append(f'<polygon class="diagram-icon" points="{points}" fill="{next_stroke}"/>')
            y += connector_h

    return elements, (y - top)


_CHAIN_BLOCK_W = 192.0
_CHAIN_HEADER_H = 46.0
_CHAIN_GAP_X = 50.0
_CHAIN_GAP_Y = 56.0
_CHAIN_BOOKEND_W = 42.0
_CHAIN_LABEL_SIZE = 16.5
_CHAIN_DETAIL_SIZE = 13.5
_CHAIN_CORNER_R = 14.0


def _rounded_top_rect_path(x: float, y: float, w: float, h: float, r: float) -> str:
    """A rect path rounded only at its top-left/top-right corners, square
    at the bottom - plain SVG `rect` has no per-corner radius, and this
    lets a header band sit flush inside an outer rounded card (see
    `_layout_process_chain`) without a separate clipPath element (a
    pattern this module otherwise never uses)."""
    r = min(r, w / 2, h)
    return (
        f"M{x + r:.1f},{y:.1f} L{x + w - r:.1f},{y:.1f} "
        f"A{r:.1f},{r:.1f} 0 0 1 {x + w:.1f},{y + r:.1f} "
        f"L{x + w:.1f},{y + h:.1f} L{x:.1f},{y + h:.1f} "
        f"L{x:.1f},{y + r:.1f} A{r:.1f},{r:.1f} 0 0 1 {x + r:.1f},{y:.1f} Z"
    )


def _chain_chevron_points(cx: float, cy: float, half_w: float, half_h: float, *, point_right: bool) -> str:
    """A solid notched chevron/arrow polygon centred at (cx, cy) - the
    small connector between two chain blocks, or (bigger) the two
    "bookend" caps at either end of the whole row - pointing right or
    left. Same notched-arrow shape `_layout_process_scurve`'s own
    connector already uses, rotated 90 degrees for a horizontal chain."""
    if point_right:
        tail_x, tip_x = cx - half_w, cx + half_w
    else:
        tail_x, tip_x = cx + half_w, cx - half_w
    notch_x = tail_x + (tip_x - tail_x) * 0.42
    return (
        f"{tail_x:.1f},{cy - half_h:.1f} {notch_x:.1f},{cy - half_h:.1f} "
        f"{tip_x:.1f},{cy:.1f} {notch_x:.1f},{cy + half_h:.1f} "
        f"{tail_x:.1f},{cy + half_h:.1f}"
    )


def _layout_process_chain(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float, gap_scale: float = 1.0,
) -> tuple[list[str], float]:
    """A horizontal row of two-tone blocks - a solid, bold-coloured number
    header band over a plain light body band holding the label/detail -
    joined left-to-right by small solid chevron connectors, with one
    larger chevron "bookend" capping the row at each end so it reads as a
    single directional chain rather than a loose set of cards. The real
    presentation-software "segmented process with end arrows" SmartArt
    look - visually distinct from every other flow_chart/process alt style
    (see this kind's own style-rotation comment above `_layout_process_
    ribbon`). Wraps to a new row (bookend arrows only on the very first
    row's left and the very last row's right, so a wrapped chain still
    reads as one directional sequence) once the row would otherwise run
    off the page - same convention `_layout_process_step_cards` already
    follows. For a PURE, non-branching sequence only - nodes render in
    LIST ORDER, edges are not consulted, same convention every other
    ordered "process strip" kind in this module already uses.

    Every connector/bookend chevron is a single `class="diagram-icon"`
    polygon - purely decorative, exactly like `_layout_process_banner`'s
    own background arrow (see that function's docstring for why
    `diagram-icon` is the correct, already-exempt class)."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    label_size = _scaled_font_size(_CHAIN_LABEL_SIZE)
    detail_size = _scaled_font_size(_CHAIN_DETAIL_SIZE)
    block_w = _CHAIN_BLOCK_W
    inner_w = block_w - 28.0
    gap_x = _CHAIN_GAP_X
    gap_y = _CHAIN_GAP_Y * gap_scale
    usable_w = CANVAS_WIDTH - 2 * MARGIN - 2 * _CHAIN_BOOKEND_W
    per_row = max(1, min(count, int((usable_w + gap_x) // (block_w + gap_x))))
    rows = math.ceil(count / per_row)

    # Measure every block's own body height before placing any of them -
    # the same "measure, then place" order every other variable-height
    # stack in this module (ribbon, step_cards, zigzag, banner, scurve)
    # already follows.
    block_lines: list[tuple[list[str], list[str]]] = []
    body_text_h: list[float] = []
    for node in nodes:
        label_lines = _wrap(node.label, font_size=label_size, width=inner_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=inner_w, max_lines=999)
        block_lines.append((label_lines, detail_lines))
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        body_text_h.append(text_h)

    elements: list[str] = []
    node_elements: list[str] = []
    y = top
    index = 0
    for row in range(rows):
        row_count = min(per_row, count - index)
        row_w = row_count * block_w + (row_count - 1) * gap_x
        has_left_bookend = row == 0
        has_right_bookend = row == rows - 1
        if has_left_bookend and not has_right_bookend:
            # Only the left bookend sits on THIS row - hug it flush
            # instead of centering within the full per-row zone (real,
            # confirmed bug this fixes: a real generated course's 4-node
            # chain wrapped to a 3-item row 0 + a 1-item row 1, and
            # centering that lone orphan block within the SAME zone sized
            # for 3 items stranded it far from its own right bookend,
            # which stays pinned to the canvas edge regardless of row
            # content - visually confirmed as a large, obviously
            # "detached" gap, not a QA-tool-catchable overlap/crossing).
            row_start_x = MARGIN + _CHAIN_BOOKEND_W
        elif has_right_bookend and not has_left_bookend:
            # Mirror image of the above - only the right bookend is on
            # this row, so hug that edge instead.
            row_start_x = CANVAS_WIDTH - MARGIN - _CHAIN_BOOKEND_W - row_w
        else:
            # Either BOTH bookends are on this one row (a single,
            # unwrapped chain) or NEITHER is (a middle row of 3+ rows) -
            # centering within the fixed zone is correct either way: a
            # single row reads as one inset chain between two bookends,
            # and a middle row has no bookend on either side to detach
            # from.
            row_start_x = MARGIN + _CHAIN_BOOKEND_W + (usable_w - row_w) / 2
        body_h = max(body_text_h[index : index + row_count], default=0.0) + 24.0
        block_h = _CHAIN_HEADER_H + body_h
        block_top = y
        row_centers: list[tuple[float, float, float, float]] = []
        for col in range(row_count):
            node = nodes[index]
            label_lines, detail_lines = block_lines[index]
            x = row_start_x + col * (block_w + gap_x)
            cx = x + block_w / 2
            role = _process_role(node)
            if role in ("start", "end"):
                header_fill, stroke = _node_colors(node, role)
            else:
                header_fill, stroke = _cycling_color_bold(node, theme, index)
            header_text_color, _ = _readable_text_colors(header_fill, theme)
            tooltip = node.label.strip()
            if node.detail.strip():
                tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
            parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
            parts.append(
                f'<rect class="diagram-box" x="{x:.1f}" y="{block_top:.1f}" width="{block_w:.1f}" '
                f'height="{block_h:.1f}" rx="{_CHAIN_CORNER_R:.1f}" fill="{theme.surface_color}" '
                f'stroke="{theme.border_color}" stroke-width="2" filter="url(#{_SHADOW_FILTER_ID})"/>'
            )
            header_path = _rounded_top_rect_path(x, block_top, block_w, _CHAIN_HEADER_H, _CHAIN_CORNER_R)
            # Purely decorative colour fill traced along the block's own
            # top edge - `class="diagram-icon"` keeps this `<path>` out of
            # `_edge_segments`' scan (diagram_render_qa.py), which reads
            # EVERY <path> as a candidate edge; without it, this header's
            # own boundary was repeatedly misread as an edge crossing the
            # very node it is drawn on top of (confirmed: this was the
            # real cause of a wall of false `edge_crosses_node` issues).
            parts.append(f'<path class="diagram-icon" d="{header_path}" fill="{header_fill}"/>')
            parts.append(
                f'<text x="{cx:.1f}" y="{block_top + _CHAIN_HEADER_H / 2 + label_size * 0.35:.1f}" '
                f'font-size="{label_size * 1.1:.1f}" font-weight="800" fill="{header_text_color}" '
                f'text-anchor="middle" font-family="{escape(theme.font_family)}">{index + 1:02d}</text>'
            )
            body_top = block_top + _CHAIN_HEADER_H
            text_top = body_top + 12.0
            label_svg, label_h = _text(
                cx, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
                color=theme.text_color, font_family=theme.font_family,
            )
            parts.append(label_svg)
            if detail_lines:
                detail_svg, _ = _text(
                    cx, text_top + label_h + 6.0 + detail_size * 0.85, detail_lines, font_size=detail_size,
                    weight=400, color=theme.muted_color, font_family=theme.font_family,
                )
                parts.append(detail_svg)
            node_elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
            row_centers.append((cx, block_top + block_h / 2, block_w / 2, block_h / 2))
            index += 1

        # Small connector chevrons between adjacent blocks on this row.
        for col in range(row_count - 1):
            rcx, rcy, rhw, _ = row_centers[col]
            next_cx, _, next_hw, _ = row_centers[col + 1]
            gap_mid = (rcx + rhw + next_cx - next_hw) / 2
            points = _chain_chevron_points(gap_mid, rcy, gap_x / 2 - 4.0, 16.0, point_right=True)
            elements.append(f'<polygon class="diagram-icon" points="{points}" fill="{theme.accent_color}"/>')

        # Bookend arrow caps: left cap only on the first row, right cap
        # only on the last row - so a wrapped chain still reads as ONE
        # directional sequence, not a bookend per visual row.
        if row == 0:
            left_cx = MARGIN + _CHAIN_BOOKEND_W / 2
            points = _chain_chevron_points(left_cx, block_top + block_h / 2, _CHAIN_BOOKEND_W / 2, block_h * 0.42, point_right=False)
            elements.append(f'<polygon class="diagram-icon" points="{points}" fill="{theme.text_color}" opacity="0.85"/>')
        if row == rows - 1:
            right_cx = CANVAS_WIDTH - MARGIN - _CHAIN_BOOKEND_W / 2
            points = _chain_chevron_points(right_cx, block_top + block_h / 2, _CHAIN_BOOKEND_W / 2, block_h * 0.42, point_right=True)
            elements.append(f'<polygon class="diagram-icon" points="{points}" fill="{theme.text_color}" opacity="0.85"/>')

        y = block_top + block_h + gap_y

    elements.extend(node_elements)
    return elements, (y - gap_y - top)


def _layout_cycle(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """Nodes arranged around a ring, connected head-to-tail."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0
    box_w = 220.0
    box_h = 92.0
    radius = max(170.0, count * 42.0)
    cx = radius + box_w / 2 + 20
    cy = top + radius + box_h / 2 + 20
    width = 2 * cx
    elements = [_arrow_marker("diagram-arrow", theme.accent_color)]

    centers: list[tuple[float, float]] = []
    for index in range(count):
        angle = (2 * math.pi * index / count) - math.pi / 2
        nx = cx + radius * math.cos(angle)
        ny = cy + radius * math.sin(angle)
        centers.append((nx, ny))

    for index, node in enumerate(nodes):
        nx, ny = centers[index]
        nxt_x, nxt_y = centers[(index + 1) % count]
        # Shorten the connecting line so it starts/ends at the box edge, not its centre.
        dx, dy = nxt_x - nx, nxt_y - ny
        dist = max(math.hypot(dx, dy), 1.0)
        ux, uy = dx / dist, dy / dist
        start = (nx + ux * box_w / 2, ny + uy * box_h / 2)
        end = (nxt_x - ux * box_w / 2, nxt_y - uy * box_h / 2)
        elements.append(
            f'<line x1="{start[0]:.1f}" y1="{start[1]:.1f}" x2="{end[0]:.1f}" y2="{end[1]:.1f}" '
            f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
        )
        svg, height = _node_block(
            node, x=nx - box_w / 2, y=ny - box_h / 2, width=box_w, theme=theme, badge=str(index + 1)
        )
        elements.append(svg)

    height_total = cy + radius + box_h / 2 + 20 - top
    return elements, width, height_total


def _layout_hierarchy(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """Nodes grouped into rows by `level`, connected to their parent edge.
    Each row's colour comes from _HIERARCHY_LEVEL_COLORS (root/children/
    deeper), the same fixed semantic-colour convention flow_chart uses -
    a hierarchy's depth is exactly what the colour is there to show at a
    glance, before a reader even reads a single label."""
    rows: dict[int, list[DiagramNode]] = {}
    for node in nodes:
        rows.setdefault(max(node.level, 0), []).append(node)
    levels = sorted(rows)

    box_w = 190.0
    row_gap = 56.0

    # Canvas width (and therefore each row's own centred starting x) needs
    # the WIDEST row's width known up front - a real, confirmed bug: every
    # row used to start flush at x=MARGIN regardless of its own width, so
    # only the single widest row ever happened to span the canvas
    # edge-to-edge; any NARROWER row (a lone root node, a shorter branch)
    # sat stuck to the left instead of centred under the ones around it.
    row_widths = {level: len(rows[level]) * box_w + (len(rows[level]) - 1) * 24.0 for level in levels}
    max_row_width = max(row_widths.values(), default=0.0)
    canvas_w = max(max_row_width + 2 * MARGIN, CANVAS_WIDTH)

    positions: dict[str, tuple[float, float, float]] = {}  # id -> (cx, top_y, bottom_y)
    elements: list[str] = []
    elements.append(_arrow_marker("diagram-arrow", theme.accent_color))

    y = top
    for level in levels:
        row_nodes = rows[level]
        row_width = row_widths[level]
        x = (canvas_w - row_width) / 2
        row_height = 0.0
        row_colors = _HIERARCHY_LEVEL_COLORS[min(level, len(_HIERARCHY_LEVEL_COLORS) - 1)]
        for node in row_nodes:
            svg, height = _node_block(node, x=x, y=y, width=box_w, theme=theme, colors=row_colors)
            elements.append(svg)
            cx = x + box_w / 2
            positions[node.id or node.label] = (cx, y, y + height)
            row_height = max(row_height, height)
            x += box_w + 24.0
        y += row_height + row_gap

    # Root-cause fix (real, confirmed defect, only visible once diagram_
    # render_qa's own `_walk_path` gained real cubic-bezier support - see
    # its docstring, which let `duplicate_arrowhead_issues` finally SEE
    # these curves at all): a node with two or more parents (a dotted-
    # line/matrix-style report, or any genuinely shared child) had every
    # incoming edge land at the exact same point - that child's own centre
    # - since the landing x was always just `child[0]`, with no notion
    # that more than one edge might converge there. Same "only spread out
    # when something is actually shared" rule `_layout_flow_network`'s own
    # `_landing_x` already follows - a child with just one parent still
    # lands dead centre, unchanged.
    landing_count: dict[str, int] = {}
    for edge in edges:
        if edge.source in positions and edge.target in positions:
            landing_count[edge.target] = landing_count.get(edge.target, 0) + 1
    landing_seen: dict[str, int] = {}
    for edge in edges:
        parent = positions.get(edge.source)
        child = positions.get(edge.target)
        if not parent or not child:
            continue
        total = landing_count.get(edge.target, 1)
        landing_x = child[0]
        if total > 1:
            n = landing_seen.get(edge.target, 0)
            landing_seen[edge.target] = n + 1
            landing_x = child[0] + (n - (total - 1) / 2.0) * _DUPLICATE_LANDING_SPACING
        elements.append(
            f'<path d="M{parent[0]:.1f},{parent[2]:.1f} '
            f'C{parent[0]:.1f},{(parent[2] + child[1]) / 2:.1f} '
            f'{landing_x:.1f},{(parent[2] + child[1]) / 2:.1f} {landing_x:.1f},{child[1] - 2:.1f}" '
            f'fill="none" stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
        )

    return elements, y - row_gap - top, canvas_w


def _ray_box_exit(cx: float, cy: float, ux: float, uy: float, half_w: float, half_h: float) -> tuple[float, float]:
    """Where a ray from (cx, cy) in direction (ux, uy) exits an axis-aligned
    box of half-size (half_w, half_h) centred there - the true rectangle
    boundary, not an approximation. Simple per-axis scaling (`ux*half_w`,
    `uy*half_h`) looks similar but actually traces a point on the ellipse
    inscribed in the box, which is always strictly inside it except on the
    two axes - exactly wrong for pulling a line back to touch the box."""
    candidates = []
    if abs(ux) > 1e-9:
        candidates.append(half_w / abs(ux))
    if abs(uy) > 1e-9:
        candidates.append(half_h / abs(uy))
    t = min(candidates) if candidates else 0.0
    return (cx + ux * t, cy + uy * t)


def _shorten_to_box_edge(
    p1: tuple[float, float], p2: tuple[float, float], *, w1: float, h1: float, w2: float, h2: float
) -> tuple[tuple[float, float], tuple[float, float]]:
    """Pull a connecting line back from box centres to box edges, along the
    line between them, so arrows (and any label placed on the line) touch
    the boxes instead of crossing into them."""
    dx, dy = p2[0] - p1[0], p2[1] - p1[1]
    dist = max(math.hypot(dx, dy), 1.0)
    ux, uy = dx / dist, dy / dist
    start = _ray_box_exit(p1[0], p1[1], ux, uy, w1 / 2, h1 / 2)
    end = _ray_box_exit(p2[0], p2[1], -ux, -uy, w2 / 2, h2 / 2)
    return start, end


def _bisecting_angle(a1: float, a2: float) -> float:
    """The angle 'between' a1 and a2 along their *shorter* arc - e.g. bisect
    (10°, 350°) as 0°, not 180°. Averaging the two angles directly breaks
    exactly at the wraparound point; this normalises the difference into
    (-π, π] first so the result always points the intuitive way, including
    for two satellites on nearly opposite sides of the ring, where averaging
    their *positions* instead would land almost exactly on the centre and
    give no usable outward direction at all."""
    diff = (a2 - a1 + math.pi) % (2 * math.pi) - math.pi
    return a1 + diff / 2


CONCEPT_MAP_LABEL_MAX_WIDTH = 190.0  # widened from 150 - see CONCEPT_MAP_EDGE_LABEL_MAX_LINES: a satellite-
# -satellite label has bulge room to spare (unlike a spoke), so letting it lean on WIDTH instead of extra
# LINES for an ordinary long phrase keeps its pill shorter, which a dense multi-edge convergence (several
# curves and labels competing for the same small patch of space) needs to still find a clean position for
# within the existing bounded retry below.
# A straight focal<->satellite SPOKE (unlike a bowed satellite-satellite
# curve, which has the whole outward bulge to spread into) sits directly on
# the radial gap this same label forces `_layout_concept_wheel` to reserve
# - so a wide label pill there has a DIRECT, immediate cost: every extra
# pixel of width widens that gap (and so the whole canvas) by the same
# amount, which a scaled-down display then has to re-shrink, risking the
# readability floor (a real, confirmed regression: widening the gap to the
# full `CONCEPT_MAP_LABEL_MAX_WIDTH` budget to stop a prior overlap bug
# pushed even short, ordinary spoke labels like "relates to" past that
# floor). Wrapping the same text to 2 narrower lines (`_edge_label` already
# supports this) instead of 1 wide line keeps it just as legible while
# costing far less width - used ONLY for a spoke's own gap/label sizing,
# never for a satellite-satellite curve's label (that one keeps the wider
# budget, since its bulge already has room to spare).
CONCEPT_MAP_SPOKE_LABEL_MAX_WIDTH = 130.0
# The reserved gap between focal/satellite box edges must comfortably fit
# the label pill *and* its own left/right margin - a gap merely equal to
# the label's own max width still lets it touch (or, for a near-horizontal
# or near-vertical spoke where the pill's screen-aligned width lines up
# with the radial direction, overlap) the boxes on either side.
CONCEPT_MAP_LABEL_GAP = CONCEPT_MAP_LABEL_MAX_WIDTH + 40.0
# How many lines a concept_map edge label may wrap to before the shrink-
# then-truncate safety valve inside `_edge_label_layout` kicks in -
# wide enough that an ordinary multi-word relationship phrase ("via
# magnetic flux change", "sets polarity across the terminals") wraps
# cleanly instead of being cut off with an ellipsis, the real, confirmed
# bug a 2-line cap produced on real production diagrams. Deliberately a
# LINE increase, not primarily a WIDTH one (see `CONCEPT_MAP_SPOKE_LABEL_
# MAX_WIDTH`'s own docstring on why spoke width growth has a direct canvas
# cost) - taller pills cost far less layout budget than wider ones here.
CONCEPT_MAP_EDGE_LABEL_MAX_LINES = 4
# Perpendicular distance a SPOKE label's pill sits off the straight spoke
# line it names, so the line never passes through the label - reusing the
# same small-fixed-offset convention other diagram kinds already use for
# their own edge labels elsewhere in this module (e.g. a plain vertical/
# horizontal nudge off the connector), not inventing a new one. Grows in
# bounded steps, alternating sides, only when the smallest offset doesn't
# clear a collision; most spokes never need more than the base offset.
_CONCEPT_MAP_SPOKE_OFFSET_BASE = 22.0
_CONCEPT_MAP_SPOKE_OFFSET_STEP = 16.0


def _focal_node(nodes: list[DiagramNode], edges: list[DiagramEdge]) -> DiagramNode:
    """The node the diagram should actually centre on - chosen by real
    connectivity (how many edges touch it), never by declared `level` or
    list position alone. A low-degree node forced into the focal role is a
    visually poor centre: every edge among the OTHER, better-connected
    nodes still has to bow around the ring to reach its real neighbours
    instead of radiating cleanly from the centre - a real, confirmed case:
    a 7-satellite concept map where the `level == 0` node had only 1 real
    connection while 6 of its satellites were actually wired to each other
    in 3 unrelated pairs, producing messy, crossing bulged chords. Falls
    back to the old level/position rule only when it's at least as
    connected as the degree-based pick (e.g. no edges at all, or a genuine
    tie), so a well-formed single-hub spec renders exactly as before."""
    degree: dict[str, int] = {}
    for edge in edges:
        degree[edge.source] = degree.get(edge.source, 0) + 1
        degree[edge.target] = degree.get(edge.target, 0) + 1
    default = next((n for n in nodes if n.level == 0), nodes[0])
    best = max(nodes, key=lambda n: degree.get(n.id, 0))
    return best if degree.get(best.id, 0) > degree.get(default.id, 0) else default


def _layout_concept_map(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A central subject with labelled components/relationships arranged
    around it - what a physical/structural phenomenon (a mechanism, an
    organ, a reaction) needs and a flow chart or a plain list cannot show:
    named things connected by named relationships, with no implied order.
    """
    if not nodes:
        return [], CANVAS_WIDTH, 0.0

    focal = _focal_node(nodes, edges)
    satellites = [n for n in nodes if n is not focal] or [focal]
    is_self_referential = satellites == [focal]
    if is_self_referential:
        satellites = []

    count = max(len(satellites), 1)
    focal_w, focal_h_box = 230.0, 80.0
    sat_w, sat_h_box = 200.0, 84.0

    # Measure each box's real (content-dependent) height up front, so both
    # the radius and the later "pull the line back to the box edge" maths
    # are based on what's actually drawn - a short label renders a
    # noticeably shorter box than the constants above, and a long one can
    # render taller; either mismatch could otherwise leave a relationship
    # label sitting inside a real box the assumed size didn't predict.
    elements = [_arrow_marker("diagram-arrow", theme.accent_color)]
    focal_id = focal.id or "__focal__"
    _, focal_h = _node_block(focal, x=0.0, y=0.0, width=focal_w, theme=theme, emphasis=True)
    sat_ids: list[str] = []
    sat_heights: list[float] = []
    for index, sat in enumerate(satellites):
        _, sat_h = _node_block(sat, x=0.0, y=0.0, width=sat_w, theme=theme, badge=str(index + 1))
        sat_ids.append(sat.id or f"__sat{index}__")
        sat_heights.append(sat_h)
    max_sat_h = max(sat_heights, default=sat_h_box)

    # Radius must be big enough that a relationship label can sit on the
    # spoke *between* the two box edges without touching either one - a
    # radius derived only from node count (as before) could leave near-zero
    # gap for small satellite counts, pushing the label onto the boxes.
    box_clearance_radius = focal_w / 2 + sat_w / 2 + CONCEPT_MAP_LABEL_GAP
    # Also keep adjacent satellites (and the labels beside them) from
    # crowding each other as count grows or boxes render taller - use each
    # box's bounding-circle radius so a tall box (a long node label wrapped
    # to 2-3 lines) still gets enough clearance, not just a wide one.
    sat_bounding_radius = math.hypot(sat_w, max_sat_h) / 2
    neighbour_clearance_radius = (
        (2 * sat_bounding_radius + 60.0) / (2 * math.sin(math.pi / count)) if count >= 2 else 0.0
    )
    radius = max(190.0, count * 50.0, box_clearance_radius, neighbour_clearance_radius)
    cx = radius + max(focal_w, sat_w) / 2 + 20
    cy = top + radius + max_sat_h / 2 + 20
    canvas_w = 2 * cx

    positions: dict[str, tuple[float, float, float, float]] = {focal_id: (cx, cy, focal_w, focal_h)}
    sat_angles: dict[str, float] = {}
    for index, sat in enumerate(satellites):
        angle = (2 * math.pi * index / count) - math.pi / 2
        sx = cx + radius * math.cos(angle)
        sy = cy + radius * math.sin(angle)
        positions[sat_ids[index]] = (sx, sy, sat_w, sat_heights[index])
        sat_angles[sat_ids[index]] = angle

    # Relationship lines first, so node boxes sit cleanly on top of their
    # stub ends - but edge LABELS are collected separately and painted last
    # (see below), never interleaved with the lines: a label sitting near a
    # box edge must stay fully legible even when its pill's estimated
    # position runs close to that box, which painting it before the boxes
    # could clip (a real, confirmed case: a label's leading character
    # vanished under a node box painted on top of it).
    edge_labels: list[str] = []
    for edge in edges:
        p1 = positions.get(edge.source)
        p2 = positions.get(edge.target)
        if not p1 or not p2:
            continue
        start, end = _shorten_to_box_edge(
            (p1[0], p1[1]), (p2[0], p2[1]), w1=p1[2], h1=p1[3], w2=p2[2], h2=p2[3]
        )
        if focal_id in (edge.source, edge.target):
            # A spoke to/from the focal node: straight, as before - these
            # never cross anything else since every satellite sits on the
            # same ring around the one shared centre.
            elements.append(
                f'<line x1="{start[0]:.1f}" y1="{start[1]:.1f}" x2="{end[0]:.1f}" y2="{end[1]:.1f}" '
                f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
            )
            mid = ((start[0] + end[0]) / 2, (start[1] + end[1]) / 2)
        else:
            # A relationship between two satellites (not through the focal
            # node) is real and common - e.g. "std::move produces an
            # xvalue" - but a straight chord between two ring positions cuts
            # across the focal box and every satellite in between, which is
            # exactly what read as "messy" crossing lines. Bow the line
            # outward instead, along the direction that bisects the two
            # satellites' own ring angles (not their averaged *position*,
            # which collapses toward the centre for near-opposite satellites
            # and would leave the curve just as central as a straight line).
            theta = _bisecting_angle(sat_angles[edge.source], sat_angles[edge.target])
            bulge = radius * 0.55 + 30.0
            ctrl = (cx + bulge * math.cos(theta), cy + bulge * math.sin(theta))
            elements.append(
                f'<path d="M{start[0]:.1f},{start[1]:.1f} Q{ctrl[0]:.1f},{ctrl[1]:.1f} '
                f'{end[0]:.1f},{end[1]:.1f}" fill="none" stroke="{theme.accent_color}" '
                f'stroke-width="2" marker-end="url(#diagram-arrow)"/>'
            )
            mid = (
                0.25 * start[0] + 0.5 * ctrl[0] + 0.25 * end[0],
                0.25 * start[1] + 0.5 * ctrl[1] + 0.25 * end[1],
            )
        edge_labels.append(_edge_label(mid[0], mid[1], edge.label, theme, max_width=CONCEPT_MAP_LABEL_MAX_WIDTH))

    focal_svg, _ = _node_block(
        focal, x=cx - focal_w / 2, y=cy - focal_h / 2, width=focal_w, theme=theme, emphasis=True
    )
    elements.append(focal_svg)
    for index, sat in enumerate(satellites):
        sx, sy, w, h = positions[sat_ids[index]]
        svg, _ = _node_block(sat, x=sx - w / 2, y=sy - h / 2, width=w, theme=theme, badge=str(index + 1))
        elements.append(svg)
    elements.extend(edge_labels)

    height_total = cy + radius + max_sat_h / 2 + 20 - top
    return elements, canvas_w, height_total


# ---------------------------------------------------------------------------
# er_diagram: entities (sharp-cornered boxes) and relationships (diamonds) in
# a row, connected by edges; attributes (ovals) fan out above whichever
# entity/relationship they belong to (DiagramNode.parent_id). Each entity's
# own column reserves whichever is wider - its box or its attribute fan - so
# two neighbouring columns' attribute fans can never collide with each
# other, the same "reserve by content, never let neighbours overlap"
# approach the rest of this module already uses elsewhere.
# ---------------------------------------------------------------------------

_ER_ATTR_W = 108.0
_ER_ATTR_H = 44.0
_ER_ATTR_GAP = 14.0
_ER_COLUMN_GAP = 44.0
_ER_ENTITY_W = 170.0
_ER_DIAMOND_W = 128.0
_ER_DIAMOND_H = 84.0
_ER_ATTR_ROW_GAP = 30.0  # vertical clearance for the attribute->parent leader line


def _draw_diamond(
    node: DiagramNode, *, cx: float, cy: float, width: float, height: float, theme: TemplateTheme,
    colors: tuple[str, str] | None = None, base_size: float = 12.5, min_size: float = 9.5,
) -> str:
    """A relationship (er_diagram) or decision (flow_chart), drawn as a
    rhombus. Text stays within the middle half of the shape's height (where
    a rhombus is at least half as wide as its full width), and
    _fit_boxed_text's own shrink-to-fit is the second, independent safety
    net - the same belt-and-suspenders approach every other shape in this
    module already relies on for text it can't fully control the length of.
    `colors`, when given, overrides the theme-derived default - flow_chart's
    decision diamonds are always semantic purple (see _FLOW_ROLE_COLORS),
    regardless of the course's own theme. `detail`, when set (a decision's
    own condition text, say), reaches the hover tooltip even though the
    diamond itself only ever shows the short `label`."""
    tooltip = node.label.strip()
    if node.detail.strip():
        tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
    points = (
        f"{cx:.1f},{cy - height / 2:.1f} {cx + width / 2:.1f},{cy:.1f} "
        f"{cx:.1f},{cy + height / 2:.1f} {cx - width / 2:.1f},{cy:.1f}"
    )
    fill, stroke = colors if colors is not None else (theme.accent_soft, theme.accent_color)
    label_color, _detail_color = _readable_text_colors(fill, theme)
    parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
    parts.append(
        f'<polygon class="diagram-box" points="{points}" fill="{fill}" '
        f'stroke="{stroke}" stroke-width="2"/>'
    )
    parts.append(
        _fit_boxed_text(
            cx, cy, node.label, width=width * 0.5, height=height * 0.5,
            color=label_color, theme=theme, base_size=base_size, min_size=min_size,
        )
    )
    return f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>'


def _draw_attribute_oval(
    node: DiagramNode, *, cx: float, cy: float, width: float, height: float, theme: TemplateTheme
) -> str:
    """An attribute, drawn as an ellipse. The safe inscribed rectangle for
    centred text in an ellipse is width/√2 by height/√2 - comfortably wider
    than the 0.7/0.6 used here, left deliberately smaller as extra margin,
    plus _fit_boxed_text's own shrink-to-fit underneath.

    `base_size` is RING_LABEL_SIZE, not the old hardcoded 11.5 - a real,
    confirmed readability bug: 11.5px scales to only ~8.7px once the page
    shrinks this canvas to its real column width, under the 11px
    readability floor (the same `diagram_render_qa.readability_issues`
    floor every ring/mesh node is already sized to clear) - and this kind
    wasn't even in that check's own per-kind lookup table, so nothing
    caught it. RING_LABEL_SIZE is the established safe floor for small-
    shape text everywhere else in this module."""
    tooltip = node.label.strip()
    parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
    parts.append(
        f'<ellipse class="diagram-box" cx="{cx:.1f}" cy="{cy:.1f}" rx="{width / 2:.1f}" ry="{height / 2:.1f}" '
        f'fill="{theme.surface_color}" stroke="{theme.border_color}" stroke-width="1.5"/>'
    )
    parts.append(
        _fit_boxed_text(
            cx, cy, node.label, width=width * 0.7, height=height * 0.6,
            color=theme.text_color, theme=theme, base_size=RING_LABEL_SIZE, min_size=10.0, weight=500,
        )
    )
    return f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>'


def _ordered_er_main_nodes(main_nodes: list[DiagramNode], edges: list[DiagramEdge]) -> list[DiagramNode]:
    """Lay entities/relationships out left-to-right as a CHAIN following the
    edges between them (entity -> relationship -> entity -> ...) - the real
    ER convention - regardless of what order the spec's own `nodes` list
    happens to list them in. A real, confirmed bug: a spec that lists all
    its entities first and its relationship node last (e.g. Customer,
    Order, Places, in that order) placed the relationship in the FAR
    column, so its connector to the first entity became a straight line
    cutting straight through the unrelated entity physically sitting
    between them - exactly the "Order" box and "Places" diamond reading as
    overlapping that a real generated diagram showed. The writer prompt
    never promised the model would order `nodes` with every relationship
    adjacent to its own two entities, so the renderer has to make that
    true itself rather than trust the input order - a breadth-first walk
    along each connected component's own edges is the only ordering where
    a relationship always lands next to the entities it actually
    connects to, so the straight-line connectors this layout draws never
    need to cross another node's box."""
    by_id = {n.id: n for n in main_nodes if n.id}
    adjacency: dict[str, list[str]] = {nid: [] for nid in by_id}
    for edge in edges:
        if edge.source in by_id and edge.target in by_id:
            adjacency[edge.source].append(edge.target)
            adjacency[edge.target].append(edge.source)

    visited: set[str] = set()
    ordered: list[DiagramNode] = []
    for node in main_nodes:  # preserves original first-appearance order across components
        if not node.id or node.id in visited:
            continue
        queue = [node.id]
        visited.add(node.id)
        while queue:
            nid = queue.pop(0)
            ordered.append(by_id[nid])
            for neighbour in adjacency.get(nid, []):
                if neighbour not in visited:
                    visited.add(neighbour)
                    queue.append(neighbour)
    ordered.extend(n for n in main_nodes if not n.id)
    return ordered


def _layout_er(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    is_attribute = lambda n: n.shape_role.strip().lower() == "attribute"  # noqa: E731
    main_nodes = _ordered_er_main_nodes([n for n in nodes if not is_attribute(n)], edges)
    if not main_nodes:
        return [], CANVAS_WIDTH, 0.0

    main_ids = {n.id for n in main_nodes if n.id}
    attrs_by_parent: dict[str, list[DiagramNode]] = {}
    for attr in nodes:
        if is_attribute(attr) and attr.parent_id in main_ids:
            attrs_by_parent.setdefault(attr.parent_id, []).append(attr)

    def is_relationship(n: DiagramNode) -> bool:
        return n.shape_role.strip().lower() == "relationship"

    def own_width(n: DiagramNode) -> float:
        return _ER_DIAMOND_W if is_relationship(n) else _ER_ENTITY_W

    def fan_width(n: DiagramNode) -> float:
        attrs = attrs_by_parent.get(n.id, [])
        if not attrs:
            return 0.0
        return len(attrs) * _ER_ATTR_W + (len(attrs) - 1) * _ER_ATTR_GAP

    col_widths = [max(own_width(n), fan_width(n)) for n in main_nodes]
    total_w = sum(col_widths) + _ER_COLUMN_GAP * (len(main_nodes) - 1)
    canvas_w = max(total_w + 2 * MARGIN, CANVAS_WIDTH)

    has_attrs = any(attrs_by_parent.values())
    attr_top = top
    main_top = top + (_ER_ATTR_H + _ER_ATTR_ROW_GAP if has_attrs else 0.0)

    elements = [_arrow_marker("diagram-arrow", theme.accent_color)]
    x = (canvas_w - total_w) / 2
    # id -> (centre_x, centre_y, bbox_w, bbox_h) - centre/bbox, not top-left,
    # since a diamond's own draw call is centre-anchored while a box's is
    # top-left-anchored; this table normalises both for the edge connectors.
    positions: dict[str, tuple[float, float, float, float]] = {}
    main_bottom = main_top

    for node, col_w in zip(main_nodes, col_widths):
        cx = x + col_w / 2
        if is_relationship(node):
            elements.append(
                _draw_diamond(
                    node, cx=cx, cy=main_top + _ER_DIAMOND_H / 2,
                    width=_ER_DIAMOND_W, height=_ER_DIAMOND_H, theme=theme,
                )
            )
            positions[node.id] = (cx, main_top + _ER_DIAMOND_H / 2, _ER_DIAMOND_W, _ER_DIAMOND_H)
            main_bottom = max(main_bottom, main_top + _ER_DIAMOND_H)
        else:
            svg, height = _node_block(
                node, x=cx - _ER_ENTITY_W / 2, y=main_top, width=_ER_ENTITY_W, theme=theme, box_shape="sharp"
            )
            elements.append(svg)
            positions[node.id] = (cx, main_top + height / 2, _ER_ENTITY_W, height)
            main_bottom = max(main_bottom, main_top + height)

        attrs = attrs_by_parent.get(node.id, [])
        if attrs:
            fan_w = len(attrs) * _ER_ATTR_W + (len(attrs) - 1) * _ER_ATTR_GAP
            ax = cx - fan_w / 2
            for attr in attrs:
                a_cx = ax + _ER_ATTR_W / 2
                a_cy = attr_top + _ER_ATTR_H / 2
                elements.append(
                    _draw_attribute_oval(attr, cx=a_cx, cy=a_cy, width=_ER_ATTR_W, height=_ER_ATTR_H, theme=theme)
                )
                # A real, confirmed bug: every attribute's connector used to
                # end at the SAME point (cx, main_top) - the entity's own
                # centre - regardless of which attribute it was, so 2+
                # attributes' lines converged on one identical spot instead
                # of fanning out (duplicate_arrowhead_side correctly flagged
                # this: two lines landing on the same point of an entity's
                # edge read as one ambiguous connection, not two). Each
                # attribute's own x position (a_cx) is where its connector
                # should land instead - a proper fan, the standard ER
                # attribute-oval convention.
                elements.append(
                    f'<line x1="{a_cx:.1f}" y1="{a_cy + _ER_ATTR_H / 2:.1f}" x2="{a_cx:.1f}" y2="{main_top:.1f}" '
                    f'stroke="{theme.border_color}" stroke-width="1.5"/>'
                )
                ax += _ER_ATTR_W + _ER_ATTR_GAP
        x += col_w + _ER_COLUMN_GAP

    label_by_id = {n.id: n.label for n in nodes if n.id}
    # Diagram-correctness audit: a relationship/cardinality label used to be
    # drawn directly on its own connector - the user explicitly said they
    # don't want text on the arrow at all. Collected here instead and
    # rendered as a plain numbered Key list below the diagram (see
    # _layout_standard_flowchart's identical fix for the same complaint).
    key_entries: list[tuple[str, str, str]] = []
    for edge in edges:
        a = positions.get(edge.source)
        b = positions.get(edge.target)
        if not a or not b:
            continue
        start, end = _shorten_to_box_edge(
            (a[0], a[1]), (b[0], b[1]), w1=a[2], h1=a[3], w2=b[2], h2=b[3]
        )
        elements.append(
            f'<line x1="{start[0]:.1f}" y1="{start[1]:.1f}" x2="{end[0]:.1f}" y2="{end[1]:.1f}" '
            f'stroke="{theme.accent_color}" stroke-width="2"/>'
        )
        if edge.label.strip():
            key_entries.append((
                "", f"{label_by_id.get(edge.source, '')} → {label_by_id.get(edge.target, '')}",
                edge.label.strip(),
            ))

    bottom = main_bottom
    if key_entries:
        key_rows, key_h = _key_table_rows(key_entries, top=bottom + 24.0, width=canvas_w - 2 * MARGIN, theme=theme)
        elements.extend(key_rows)
        bottom += 24.0 + key_h

    return elements, canvas_w, bottom - top


# ---------------------------------------------------------------------------
# schematic: a small, topic-agnostic vocabulary of illustrated primitives
# (block/coil/gauge/arrow/label) instead of labelled boxes - for a
# physical apparatus or mechanism (a magnet and coil, a circuit, a lab
# setup) that reads better as a simplified textbook illustration than as a
# node graph. See SchematicShape/SchematicState in app.schemas.diagram.
# ---------------------------------------------------------------------------


def _centered_text(
    cx: float, cy: float, text: str, *, color: str, theme: TemplateTheme, size: float = 13.0, weight: int = 700
) -> str:
    text = text.strip()
    if not text:
        return ""
    return (
        f'<text x="{cx:.1f}" y="{cy + size * 0.35:.1f}" font-size="{size:.1f}" font-weight="{weight}" '
        f'fill="{color}" text-anchor="middle" font-family="{escape(theme.font_family)}">{escape(text)}</text>'
    )


def _fit_boxed_text(
    cx: float, cy: float, text: str, *, width: float, height: float, color: str,
    theme: TemplateTheme, base_size: float = 13.0, weight: int = 700,
    min_size: float = 9.5, padding: float = 6.0,
) -> str:
    """Centers `text` inside a box of the given pixel size, wrapping to
    multiple lines and - only if that still doesn't fit - shrinking the
    font down to `min_size` (and, as a last resort, letting `_wrap`'s own
    ellipsis truncate it) so a long model-generated label can never bleed
    outside its own shape into whatever sits next to it. The deterministic
    layout engine fixes every schematic shape's box size before this runs,
    so growing the box itself isn't an option here - fitting the text to
    the box (not the other way around) is what keeps a shape's own
    footprint - and the collision/clipping guarantees QA already checked
    against it - unchanged."""
    text = " ".join((text or "").split())
    if not text:
        return ""
    usable_w = max(width - 2 * padding, 10.0)
    usable_h = max(height - 2 * padding, 10.0)
    # Only actually grows the drawn text when the caller's own box was
    # ALSO sized for the scaled font (e.g. _draw_process_box/_draw_diamond,
    # fed a box from the now-scale-aware _ideal_process_box_size/_ideal_
    # decision_box_size) - a caller that hands this a genuinely FIXED,
    # already-tight box (a schematic shape, a step-number badge) just
    # shrinks straight back down through the loop below, which is
    # harmless (not a regression - that text was already as big as its
    # fixed box could hold).
    size = _scaled_font_size(base_size)
    min_size = _scaled_font_size(min_size)
    bold = weight >= 600
    ratio = _BOLD_RATIO if bold else _SANS_RATIO
    words = text.split(" ")
    lines: list[str] = []
    while True:
        max_lines = max(int(usable_h // (size * LINE_HEIGHT)), 1)
        full_lines = _wrap(text, font_size=size, width=usable_w, max_lines=1000, bold=bold)
        # Real, confirmed bug: `_wrap` force-breaks a single word MID-WORD
        # once it alone exceeds this size's own chars-per-line (its own
        # documented last-resort safeguard for a genuinely unbreakable
        # 70+ character identifier) - but at a size still well above
        # `min_size`, shrinking further would often let that same word
        # fit on one line whole. Stopping as soon as the forced-broken
        # version happens to satisfy `max_lines` (the original behaviour)
        # accepted a mid-word break ("Implementati"/"on") that a few more
        # 0.75px shrink steps would have avoided - so a word-forced result
        # is only accepted once no further shrinking is possible.
        chars_per_line = max(int(usable_w / (size * ratio)), 6)
        word_forced = any(len(w) > chars_per_line for w in words)
        if (len(full_lines) <= max_lines and not word_forced) or size <= min_size:
            lines = _wrap(text, font_size=size, width=usable_w, max_lines=max_lines, bold=bold)
            break
        size -= 0.75
    line_gap = size * LINE_HEIGHT
    first_y = cy - line_gap * (len(lines) - 1) / 2 + size * 0.35
    svg, _ = _text(cx, first_y, lines, font_size=size, weight=weight, color=color, font_family=theme.font_family)
    return svg


def _caption_text(
    cx: float, top_y: float, text: str, *, width: float, color: str, theme: TemplateTheme,
    size: float = 12.5, weight: int = 500, max_lines: int = 2,
) -> str:
    """A caption sitting *beside/below* a shape (a coil/gauge's name, a
    circle's outer label) rather than inside a fixed box - wrapped to a
    reasonable width so a long label doesn't run into a neighbouring shape,
    but without `_fit_boxed_text`'s font-shrinking since there's no hard
    height ceiling here the way there is inside a shape's own outline."""
    size = _scaled_font_size(size)
    lines = _wrap(text, font_size=size, width=max(width, 70.0), max_lines=max_lines, bold=weight >= 600)
    if not lines:
        return ""
    svg, _ = _text(cx, top_y, lines, font_size=size, weight=weight, color=color, font_family=theme.font_family)
    return svg


def _anchored_label(
    x: float, y: float, text: str, *, width: float, color: str, theme: TemplateTheme,
    size: float = 13.0, weight: int = 600, max_lines: int = 2, anchor: str = "middle",
) -> str:
    """Same job as `_caption_text` (a free-standing label beside a shape,
    no hard height ceiling) but with a controllable `text-anchor` -
    needed for an external leader-line label that must sit clearly to one
    SIDE of its own leader (donut_segments/orbit_diagram) rather than
    centred on it, which is the only thing `_caption_text` itself offers."""
    size = _scaled_font_size(size)
    lines = _wrap(text, font_size=size, width=max(width, 70.0), max_lines=max_lines, bold=weight >= 600)
    if not lines:
        return ""
    svg, _ = _text(x, y, lines, font_size=size, weight=weight, color=color, font_family=theme.font_family, anchor=anchor)
    return svg


def _polar(cx: float, cy: float, radius: float, degrees: float) -> tuple[float, float]:
    """A point at `radius` from (cx, cy), `degrees` CLOCKWISE from
    straight up (0deg = 12 o'clock, 90deg = 3 o'clock) - the conventional
    pie/donut-chart angle convention, shared by every arc-based kind below
    (donut_segments/pie_wedge/orbit_diagram/progress_rings/bridge_process)."""
    rad = math.radians(degrees - 90.0)
    return cx + radius * math.cos(rad), cy + radius * math.sin(rad)


def _donut_wedge_path(cx: float, cy: float, r_inner: float, r_outer: float, start_deg: float, end_deg: float) -> str:
    """One filled annulus sector (a donut "slice") from `start_deg` to
    `end_deg` - the one new path primitive donut_segments/pie_wedge/
    bridge_process need (an actual filled arc REGION; every existing kind
    only ever positions discrete node shapes around a ring, never draws
    the ring itself as a filled sector). `r_inner=0` degenerates cleanly
    to a true pie wedge (a zero-radius inner "arc" is just the centre
    point), so pie_wedge reuses this unchanged rather than needing its
    own, near-identical path builder."""
    sweep = end_deg - start_deg
    large_arc = 1 if abs(sweep) > 180 else 0
    x1o, y1o = _polar(cx, cy, r_outer, start_deg)
    x2o, y2o = _polar(cx, cy, r_outer, end_deg)
    x1i, y1i = _polar(cx, cy, r_inner, end_deg)
    x2i, y2i = _polar(cx, cy, r_inner, start_deg)
    return (
        f"M{x1o:.2f},{y1o:.2f} "
        f"A{r_outer:.2f},{r_outer:.2f} 0 {large_arc} 1 {x2o:.2f},{y2o:.2f} "
        f"L{x1i:.2f},{y1i:.2f} "
        f"A{r_inner:.2f},{r_inner:.2f} 0 {large_arc} 0 {x2i:.2f},{y2i:.2f} Z"
    )


def _shape_group(shape: SchematicShape, inner_svg: str) -> str:
    tooltip = shape.label.strip()
    if shape.sublabel.strip():
        tooltip = f"{tooltip} / {shape.sublabel.strip()}" if tooltip else shape.sublabel.strip()
    title = f"<title>{escape(tooltip)}</title>" if tooltip else ""
    return f'<g class="diagram-node" tabindex="0" role="img">{title}{inner_svg}</g>'


def _schematic_colors(shape: SchematicShape, theme: TemplateTheme) -> tuple[str, str, str, float]:
    """(fill, stroke, text_color, stroke_width) for a schematic shape's main
    body. A blank `color_role` (every legacy/coordinate-authored shape, and
    any shape a model simply didn't set one on) falls back to exactly the
    theme colors this renderer always used - zero visual change for those.
    A primary shape's stroke is heavier regardless of color, reinforcing
    focal hierarchy the same way concept_map's `emphasis` flag already does
    for labelled boxes."""
    stroke_width = stroke_width_for(shape.role)
    if not shape.color_role.strip():
        return theme.surface_color, theme.border_color, theme.text_color, stroke_width
    role = resolve_color_role(shape.color_role)
    return role.fill, role.stroke, role.text, stroke_width


def _draw_block(shape: SchematicShape, cx: float, cy: float, w: float, h: float, theme: TemplateTheme) -> str:
    x, y = cx - w / 2, cy - h / 2
    fill, stroke, text_color, stroke_width = _schematic_colors(shape, theme)
    if shape.sublabel.strip():
        # A two-part object (a magnet's N/S poles, a battery's +/- terminals,
        # any two-state block) - solid, high-contrast halves so the split
        # reads clearly at a glance. The left/primary half carries the
        # shape's semantic color (or the theme's accent, unchanged, when no
        # color_role is set); the right/secondary half stays a neutral dark
        # tone either way - two strong colors on one block would fight the
        # "don't make every object equally saturated" rule.
        half_w = w / 2
        left_fill = stroke if shape.color_role.strip() else theme.accent_color
        parts = [
            f'<rect class="diagram-box" x="{x:.1f}" y="{y:.1f}" width="{half_w:.1f}" height="{h:.1f}" '
            f'fill="{left_fill}" stroke="{theme.border_color}" stroke-width="1.5"/>',
            f'<rect class="diagram-box" x="{x + half_w:.1f}" y="{y:.1f}" width="{half_w:.1f}" height="{h:.1f}" '
            f'fill="{theme.text_color}" stroke="{theme.border_color}" stroke-width="1.5"/>',
            _fit_boxed_text(
                x + half_w / 2, cy, shape.label, width=half_w, height=h, color="#ffffff",
                theme=theme, base_size=14,
            ),
            _fit_boxed_text(
                x + half_w + half_w / 2, cy, shape.sublabel, width=half_w, height=h, color="#ffffff",
                theme=theme, base_size=14,
            ),
        ]
    else:
        parts = [
            f'<rect class="diagram-box" x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="6" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="{stroke_width}"/>',
            _fit_boxed_text(cx, cy, shape.label, width=w, height=h, color=text_color, theme=theme, base_size=13),
        ]
    return _shape_group(shape, "".join(parts))


def _draw_circle(shape: SchematicShape, cx: float, cy: float, w: float, h: float, theme: TemplateTheme) -> str:
    """A round object - a cell, an atom, a planet, a seed - generic across
    biology/chemistry/astronomy the same way `block` is generic for
    rectangular objects. With a `sublabel`, draws a smaller labelled circle
    inside it (a nucleus, a core, an embryo)."""
    radius = min(w, h) / 2
    fill, stroke, text_color, stroke_width = _schematic_colors(shape, theme)
    if shape.sublabel.strip():
        inner_r = radius * 0.42
        # A merged "inside:" child (see _merge_inside_anchors) carries its
        # own color_role separately in `sublabel_color_role` - use that when
        # set so a nested object (a nucleus) reads as its own distinct
        # semantic color instead of just a smaller copy of the parent's.
        # Falls back to the parent's own color_role for a directly-authored
        # sublabel (a gauge caption, a block's second half - no separate
        # nested shape ever existed to have its own color).
        inner_role = shape.sublabel_color_role.strip() or shape.color_role.strip()
        inner_fill = resolve_color_role(inner_role).fill if inner_role else theme.accent_soft
        inner_stroke = resolve_color_role(inner_role).stroke if inner_role else theme.accent_color
        parts = [
            f'<circle class="diagram-box" cx="{cx:.1f}" cy="{cy:.1f}" r="{radius:.1f}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="{stroke_width}"/>',
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{inner_r:.1f}" fill="{inner_fill}" '
            f'stroke="{inner_stroke}" stroke-width="1.5"/>',
            _fit_boxed_text(
                cx, cy, shape.sublabel, width=inner_r * 1.6, height=inner_r * 1.6, color=inner_stroke,
                theme=theme, base_size=13, min_size=10.0,
            ),
            _caption_text(cx, cy + radius + 16, shape.label, width=max(radius * 2.2, 90), color=theme.text_color, theme=theme, size=15, weight=700),
        ]
    else:
        parts = [
            f'<circle class="diagram-box" cx="{cx:.1f}" cy="{cy:.1f}" r="{radius:.1f}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="{stroke_width}"/>',
            _fit_boxed_text(
                cx, cy, shape.label, width=radius * 1.6, height=radius * 1.6, color=text_color,
                theme=theme, base_size=16, min_size=11.0,
            ),
        ]
    return _shape_group(shape, "".join(parts))


def _draw_coil(shape: SchematicShape, cx: float, cy: float, w: float, h: float, theme: TemplateTheme) -> str:
    loops = max(int(w / 24), 4)
    step = w / loops
    left = cx - w / 2
    _, stroke, text_color, stroke_width = _schematic_colors(shape, theme)
    loop_stroke = stroke if shape.color_role.strip() else theme.text_color
    parts = [
        f'<ellipse cx="{left + step * (i + 0.5):.1f}" cy="{cy:.1f}" rx="{step * 0.55:.1f}" ry="{h / 2:.1f}" '
        f'fill="none" stroke="{loop_stroke}" stroke-width="{stroke_width}"/>'
        for i in range(loops)
    ]
    parts.append(
        _caption_text(
            cx, cy + h / 2 + 18, shape.label, width=max(w, 90), color=text_color, theme=theme,
            size=12.5, weight=700,
        )
    )
    return _shape_group(shape, "".join(parts))


def _draw_gauge(shape: SchematicShape, cx: float, cy: float, w: float, h: float, theme: TemplateTheme) -> str:
    radius = min(w, h) / 2
    angle = math.radians(shape.rotation - 90)  # rotation=0 -> needle points up (resting)
    needle_len = radius * 0.72
    nx, ny = cx + needle_len * math.cos(angle), cy + needle_len * math.sin(angle)
    fill, stroke, text_color, stroke_width = _schematic_colors(shape, theme)
    needle_color = stroke if shape.color_role.strip() else theme.accent_color
    parts = [
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{radius:.1f}" fill="{fill}" '
        f'stroke="{stroke}" stroke-width="{stroke_width}"/>',
        f'<line x1="{cx:.1f}" y1="{cy:.1f}" x2="{nx:.1f}" y2="{ny:.1f}" stroke="{needle_color}" '
        f'stroke-width="2.5" stroke-linecap="round"/>',
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="3" fill="{needle_color}"/>',
        _caption_text(
            cx, cy + radius + 18, shape.sublabel or shape.label, width=max(radius * 2.2, 90),
            color=theme.text_color, theme=theme, size=12.5, weight=700,
        ),
    ]
    return _shape_group(shape, "".join(parts))


def _draw_arrow(
    shape: SchematicShape, cx: float, cy: float, w: float, h: float, theme: TemplateTheme,
    connector: tuple[tuple[float, float], tuple[float, float]] | None = None,
) -> str:
    line_color = resolve_color_role(shape.color_role).stroke if shape.color_role.strip() else theme.accent_color
    if connector is not None:
        # A real point-to-point connector: `target_id` resolved to another
        # shape in this state, so the arrow is drawn from its own box edge
        # all the way to that shape's box edge (see _draw_shape) instead of
        # a short segment floating near its own anchor position - what makes
        # "applied force -> pulley" or "reaction -> water" actually read as
        # touching the thing it's pointing at.
        (sx, sy), (ex, ey) = connector
        mx, my = (sx + ex) / 2, (sy + ey) / 2
        dx, dy = ex - sx, ey - sy
        dist = max(math.hypot(dx, dy), 1.0)
        # Label offset perpendicular to the connector, not along it - keeps
        # it clear of the line itself regardless of the connector's angle.
        px, py = -dy / dist, dx / dist
        lx, ly = mx + px * 14, my + py * 14
        parts = [
            f'<line x1="{sx:.1f}" y1="{sy:.1f}" x2="{ex:.1f}" y2="{ey:.1f}" '
            f'stroke="{line_color}" stroke-width="3" marker-end="url(#diagram-arrow)"/>',
            _caption_text(lx, ly, shape.label, width=130, color=line_color, theme=theme, size=12, weight=700),
        ]
        return _shape_group(shape, "".join(parts))

    length = max(w, h)
    angle = math.radians(shape.rotation)
    dx, dy = (length / 2) * math.cos(angle), (length / 2) * math.sin(angle)
    parts = [
        f'<line x1="{cx - dx:.1f}" y1="{cy - dy:.1f}" x2="{cx + dx:.1f}" y2="{cy + dy:.1f}" '
        f'stroke="{line_color}" stroke-width="3" marker-end="url(#diagram-arrow)"/>',
        _caption_text(cx, cy - 14, shape.label, width=130, color=line_color, theme=theme, size=12, weight=700),
    ]
    return _shape_group(shape, "".join(parts))


def _draw_label(shape: SchematicShape, cx: float, cy: float, w: float, theme: TemplateTheme) -> str:
    # A standalone annotation has no fill behind it (it sits directly on the
    # page background), so its color_role tints the text itself rather than
    # a box - every palette stroke color is dark/saturated enough to stay
    # readable on white, unlike the light `fill` tones meant for behind text.
    text_color = resolve_color_role(shape.color_role).stroke if shape.color_role.strip() else theme.text_color
    lines = _wrap(shape.label, font_size=DETAIL_SIZE, width=max(w, 80), max_lines=3) or [""]
    svg, _ = _text(
        cx, cy, lines, font_size=DETAIL_SIZE, weight=500, color=text_color,
        font_family=theme.font_family,
    )
    return _shape_group(shape, svg)


def _shape_rotation(shape: SchematicShape, cx: float, cy: float, positions: dict[str, tuple[float, float]]) -> float:
    if shape.target_id and shape.target_id in positions:
        tx, ty = positions[shape.target_id]
        return math.degrees(math.atan2(ty - cy, tx - cx))
    return shape.rotation


def _draw_shape(
    shape: SchematicShape,
    *,
    panel_x0: float,
    panel_y0: float,
    panel_w: float,
    panel_h: float,
    positions: dict[str, tuple[float, float]],
    boxes: dict[str, tuple[float, float, float, float]],
    theme: TemplateTheme,
) -> str:
    cx = panel_x0 + shape.x * panel_w
    cy = panel_y0 + shape.y * panel_h
    w = max(shape.width, 0.04) * panel_w
    h = max(shape.height, 0.04) * panel_h
    kind = shape.type if shape.type in SHAPE_TYPES else "block"
    if kind == "block":
        return _draw_block(shape, cx, cy, w, h, theme)
    if kind == "circle":
        return _draw_circle(shape, cx, cy, w, h, theme)
    if kind == "coil":
        return _draw_coil(shape, cx, cy, w, h, theme)
    if kind == "gauge":
        return _draw_gauge(shape, cx, cy, w, h, theme)
    resolved = shape.model_copy(update={"rotation": _shape_rotation(shape, cx, cy, positions)})
    if kind == "arrow":
        connector = None
        target_box = boxes.get(shape.target_id) if shape.target_id else None
        if target_box is not None:
            tx, ty, tw, th = target_box
            connector = _shorten_to_box_edge((cx, cy), (tx, ty), w1=w, h1=h, w2=tw, h2=th)
        return _draw_arrow(resolved, cx, cy, w, h, theme, connector=connector)
    return _draw_label(shape, cx, cy, w, theme)


# Declared relationships that are worth drawing as an actual connector line
# between the two shapes' resolved positions - a physical/functional link a
# reader would otherwise have to infer from proximity alone. Split into
# "directional" (rendered with an arrowhead - something clearly flows/points
# from source to target) and "structural" (rendered dashed, no arrowhead - a
# mutual link with no implied direction, like two parts touching or being
# fastened together). Spatial-only descriptors (above/below/left_of/right_of/
# between) are already conveyed by the anchor-driven layout itself, and
# containment (inside/contains/surrounds) is already conveyed by nesting/the
# sublabel merge - drawing a line for either would be redundant, not
# clarifying, so both are deliberately left undrawn here.
_RELATIONSHIP_DIRECTIONAL_TYPES = {"points_to", "flows_into"}
_RELATIONSHIP_STRUCTURAL_TYPES = {"connected_to", "attached_to", "contacts", "passes_through", "rotates_around"}
_DRAWABLE_RELATIONSHIP_TYPES = _RELATIONSHIP_DIRECTIONAL_TYPES | _RELATIONSHIP_STRUCTURAL_TYPES


def _draw_relationship_connectors(
    relationships, *, boxes: dict[str, tuple[float, float, float, float]], theme: TemplateTheme,
) -> list[str]:
    """One subtle connector line per declared relationship whose type is
    drawable and whose source/target both resolve to a real shape in this
    state - e.g. a merged-into-sublabel id (see _merge_inside_anchors)
    simply has no entry in `boxes` and is silently skipped, never an error.
    Deliberately muted/thin relative to the shapes' own semantic colors:
    this is a structural hint, not another colored object competing for
    attention."""
    elements: list[str] = []
    for rel in relationships:
        rel_type = rel.type.strip().lower()
        if rel_type not in _DRAWABLE_RELATIONSHIP_TYPES or rel.source == rel.target:
            continue
        box1, box2 = boxes.get(rel.source), boxes.get(rel.target)
        if not box1 or not box2:
            continue
        x1, y1, w1, h1 = box1
        x2, y2, w2, h2 = box2
        start, end = _shorten_to_box_edge((x1, y1), (x2, y2), w1=w1, h1=h1, w2=w2, h2=h2)
        if rel_type in _RELATIONSHIP_DIRECTIONAL_TYPES:
            elements.append(
                f'<line x1="{start[0]:.1f}" y1="{start[1]:.1f}" x2="{end[0]:.1f}" y2="{end[1]:.1f}" '
                f'stroke="{theme.muted_color}" stroke-width="1.5" '
                f'marker-end="url(#schematic-relationship-arrow)"/>'
            )
        else:
            elements.append(
                f'<line x1="{start[0]:.1f}" y1="{start[1]:.1f}" x2="{end[0]:.1f}" y2="{end[1]:.1f}" '
                f'stroke="{theme.muted_color}" stroke-width="1.5" stroke-dasharray="4 3"/>'
            )
    return elements


def _layout_schematic(spec: DiagramSpec, *, theme: TemplateTheme, top: float) -> tuple[list[str], float]:
    # Multi-state ("before/after") rendering is permanently retired - see
    # app.agents.prompts' schematic guidance, which no longer tells the
    # writer to populate `states` at all. A real, confirmed case: two
    # stacked panels repeating the same cramped shape set, with real
    # overlap bugs in the anchor layout on top of it, read as a genuinely
    # unwanted visual format, not just a bug to patch. Only the FIRST state
    # (or `spec.shapes` directly, the normal single-panel case) is ever
    # rendered now - any stray `states` entry beyond the first (legacy data,
    # or a model that set it anyway despite no prompt encouragement) is
    # silently ignored rather than drawn, so this format can never render
    # again regardless of what a spec happens to contain.
    states = [spec.states[0]] if spec.states else [SchematicState(caption="", shapes=spec.shapes)]
    panel_w = CANVAS_WIDTH - 2 * MARGIN
    elements = [_arrow_marker("diagram-arrow", theme.muted_color)]
    if spec.relationships:
        elements.append(_arrow_marker("schematic-relationship-arrow", theme.muted_color))

    y = top
    for state in states:
        panel_y0 = y
        elements.append(
            f'<rect x="{MARGIN:.1f}" y="{panel_y0:.1f}" width="{panel_w:.1f}" height="{PANEL_HEIGHT:.1f}" '
            f'rx="10" fill="{theme.page_background}" stroke="{theme.border_color}" stroke-width="1.5"/>'
        )
        # One box per identified shape (centre x/y + pixel width/height) -
        # the single source of truth `_shape_rotation` (target direction),
        # `_draw_shape`'s arrow-target lookup and the relationship connectors
        # below all resolve other shapes' positions from, so a target/
        # relationship endpoint is always measured against the same numbers
        # actually drawn on screen.
        boxes = {
            shape.id: (
                MARGIN + shape.x * panel_w, panel_y0 + shape.y * PANEL_HEIGHT,
                max(shape.width, 0.04) * panel_w, max(shape.height, 0.04) * PANEL_HEIGHT,
            )
            for shape in state.shapes
            if shape.id
        }
        positions = {shape_id: (x, y) for shape_id, (x, y, _, _) in boxes.items()}
        if spec.relationships:
            elements.extend(
                _draw_relationship_connectors(spec.relationships, boxes=boxes, theme=theme)
            )
        for shape in state.shapes:
            elements.append(
                _draw_shape(
                    shape, panel_x0=MARGIN, panel_y0=panel_y0, panel_w=panel_w, panel_h=PANEL_HEIGHT,
                    positions=positions, boxes=boxes, theme=theme,
                )
            )
        if state.caption.strip():
            caption_svg, _ = _text(
                CANVAS_WIDTH / 2, panel_y0 + PANEL_HEIGHT - 16, [state.caption.strip()],
                font_size=PANEL_CAPTION_SIZE, weight=600, color=theme.muted_color,
                font_family=theme.font_family,
            )
            elements.append(caption_svg)
        y = panel_y0 + PANEL_HEIGHT + PANEL_GAP

    return elements, y - PANEL_GAP - top


_COMPARISON_TABLE_ROW_LABEL_W = 150.0
_COMPARISON_TABLE_MIN_COL_W = 70.0
_COMPARISON_TABLE_CELL_PAD_X = 10.0
_COMPARISON_TABLE_CELL_PAD_Y = 10.0
# Diagram-correctness audit: these had no shrink-to-fit growth path (plain
# _wrap/_text, not _fit_boxed_text), so the raw constant WAS the effective
# floor - 12.5px cell text rendered at ~9.46px post-scale, the single
# lowest effective font size found anywhere in the audit. Raised to clear
# this module's own >=14px/>=12px post-scale target (raw >=18.5/>=15.9 -
# see LABEL_SIZE's docstring, ~line 62-67).
_COMPARISON_TABLE_HEADER_SIZE = 18.0
_COMPARISON_TABLE_ROW_LABEL_SIZE = 17.0
_COMPARISON_TABLE_CELL_SIZE = 16.5


def _comparison_table_keys(nodes: list[DiagramNode]) -> tuple[list[str], bool]:
    """The union of every node's `properties` keys, first-seen order -
    mirrors `app.render.concept_experience_renderer._comparison_table_html`'s
    identical key-collection algorithm exactly, so both comparison-table
    renderers (this SVG diagram family, that HTML concept_experience
    family) read as the same shape regardless of which pipeline authored
    the content. Returns `(keys, used_properties)` - `used_properties=
    False` means no node set any `properties` at all (content authored
    before this field existed, or the model used `detail` instead) - the
    caller falls back to one synthetic "Description" row built from each
    node's `detail`, never a crash or an empty table."""
    keys: list[str] = []
    seen: set[str] = set()
    for node in nodes:
        for key in node.properties:
            if key.strip() and key not in seen:
                seen.add(key)
                keys.append(key)
    if keys:
        return keys, True
    return (["Description"] if any(n.detail.strip() for n in nodes) else []), False


def _layout_comparison(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    """A real table - rows = criteria, columns = the things being compared
    - replacing this kind's old card-grid rendering (root-cause fix: a
    real, confirmed, recurring complaint that every `comparison` diagram
    rendered as a grid of text-paragraph boxes instead of a scannable
    table, see `DiagramNode.properties`'s own docstring). Same row/column
    orientation `concept_experience_renderer._comparison_table_html`
    already uses for its own sibling kind, so a reader sees one consistent
    shape either way.

    Built from pure SVG primitives (rects/lines/text via this module's own
    `_wrap`/`_text`), deliberately NOT a foreignObject-embedded HTML table:
    `app.services.diagram_render_qa` parses this SVG's `<rect>`/`<text>`
    geometry directly for its overlap/crossing/legibility checks and would
    be structurally blind to anything drawn via foreignObject, silently
    losing every one of those guarantees for this content alone - staying
    SVG-native keeps `comparison` under the exact same safety net (and the
    same "never truncate, grow instead" wrapping rule) every other kind in
    this module already has.

    Column width shrinks toward `_COMPARISON_TABLE_MIN_COL_W` as more
    things are compared (bounded by this kind's own `max_nodes_for` node
    cap at generation time, so this never needs to handle an unbounded
    column count) - the row-label column narrows first if even the floor
    width doesn't fit everything, rather than ever overflowing the canvas."""
    nodes = [n for n in nodes if n.label.strip()]
    if not nodes:
        return [], 0.0
    keys, used_properties = _comparison_table_keys(nodes)
    if not keys:
        return [], 0.0

    def cell_value(node: DiagramNode, key: str) -> str:
        return node.properties.get(key, "").strip() if used_properties else node.detail.strip()

    available = CANVAS_WIDTH - 2 * MARGIN
    row_label_w = _COMPARISON_TABLE_ROW_LABEL_W
    col_w = (available - row_label_w) / len(nodes)
    if col_w < _COMPARISON_TABLE_MIN_COL_W:
        col_w = _COMPARISON_TABLE_MIN_COL_W
        row_label_w = max(available - col_w * len(nodes), 80.0)
        col_w = (available - row_label_w) / len(nodes)

    header_size = _scaled_font_size(_COMPARISON_TABLE_HEADER_SIZE)
    row_label_size = _scaled_font_size(_COMPARISON_TABLE_ROW_LABEL_SIZE)
    cell_size = _scaled_font_size(_COMPARISON_TABLE_CELL_SIZE)
    pad_x, pad_y = _COMPARISON_TABLE_CELL_PAD_X, _COMPARISON_TABLE_CELL_PAD_Y

    # Diagram-correctness audit: raising the three sizes above (see their
    # own definitions) made a real, confirmed case regress - 7 short-but-
    # compound column headers ("Reynolds number (Re)", ...) packed into
    # narrow columns, where a single long word (no space to break on) no
    # longer fit its own column at the new, bigger size and force-broke
    # mid-word ("Reynol"/"ds" - `_wrap`'s own last-resort safeguard, never
    # acceptable - see that function's docstring). Shrink header/row-label/
    # cell together (so the table still reads as one consistent size, never
    # a lopsided mix) only as far as actually needed, with a floor at this
    # kind's ORIGINAL pre-audit sizes (14/13/12.5 - proven to fit this exact
    # case already) - an ordinary few-column comparison never shrinks at
    # all; only a genuinely crowded one trades some of the new readability
    # gain for a guarantee no word ever breaks.
    floor_scale = 14.0 / _COMPARISON_TABLE_HEADER_SIZE
    longest_header_word = max((len(w) for n in nodes for w in n.label.split()), default=0)
    longest_cell_word = max(
        (len(w) for n in nodes for key in keys for w in cell_value(n, key).split()), default=0
    )
    longest_row_label_word = max((len(w) for key in keys for w in key.split()), default=0)
    scale = 1.0
    while True:
        cur_header, cur_row, cur_cell = header_size * scale, row_label_size * scale, cell_size * scale
        fits = (
            longest_header_word * cur_header * _BOLD_RATIO <= col_w - 2 * pad_x
            and longest_cell_word * cur_cell * _SANS_RATIO <= col_w - 2 * pad_x
            and longest_row_label_word * cur_row * _BOLD_RATIO <= row_label_w - 2 * pad_x
        )
        if fits or scale <= floor_scale:
            break
        scale = max(scale * 0.95, floor_scale)
    header_size *= scale
    row_label_size *= scale
    cell_size *= scale
    x0 = MARGIN
    elements: list[str] = []
    y = top

    header_lines = [
        _wrap(node.label, font_size=header_size, width=col_w - 2 * pad_x, max_lines=999, bold=True)
        for node in nodes
    ]
    header_row_h = max(
        (len(lines) for lines in header_lines), default=1
    ) * header_size * LINE_HEIGHT + 2 * pad_y
    elements.append(
        f'<rect x="{x0:.1f}" y="{y:.1f}" width="{available:.1f}" height="{header_row_h:.1f}" '
        f'fill="{theme.border_color}" opacity="0.18"/>'
    )
    cx = x0 + row_label_w
    for node, lines in zip(nodes, header_lines):
        svg, _ = _text(
            cx + col_w / 2, y + pad_y + header_size * 0.85, lines,
            font_size=header_size, weight=700, color=theme.text_color,
            font_family=theme.font_family, anchor="middle",
        )
        elements.append(svg)
        cx += col_w
    y += header_row_h
    elements.append(
        f'<line x1="{x0:.1f}" y1="{y:.1f}" x2="{x0 + available:.1f}" y2="{y:.1f}" '
        f'stroke="{theme.border_color}" stroke-width="1.25"/>'
    )

    for row_index, key in enumerate(keys):
        row_label_lines = _wrap(key, font_size=row_label_size, width=row_label_w - 2 * pad_x, max_lines=999, bold=True)
        cell_lines = [
            _wrap(cell_value(node, key) or "—", font_size=cell_size, width=col_w - 2 * pad_x, max_lines=999)
            for node in nodes
        ]
        row_h = max(
            [len(row_label_lines) * row_label_size * LINE_HEIGHT]
            + [len(lines) * cell_size * LINE_HEIGHT for lines in cell_lines]
        ) + 2 * pad_y
        if row_index % 2 == 1:
            elements.append(
                f'<rect x="{x0:.1f}" y="{y:.1f}" width="{available:.1f}" height="{row_h:.1f}" '
                f'fill="{theme.surface_color}"/>'
            )
        label_svg, _ = _text(
            x0 + pad_x, y + pad_y + row_label_size * 0.85, row_label_lines,
            font_size=row_label_size, weight=700, color=theme.text_color,
            font_family=theme.font_family, anchor="start",
        )
        elements.append(label_svg)
        cx = x0 + row_label_w
        for lines in cell_lines:
            svg, _ = _text(
                cx + col_w / 2, y + pad_y + cell_size * 0.85, lines,
                font_size=cell_size, weight=400, color=theme.muted_color,
                font_family=theme.font_family, anchor="middle",
            )
            elements.append(svg)
            cx += col_w
        y += row_h
        elements.append(
            f'<line x1="{x0:.1f}" y1="{y:.1f}" x2="{x0 + available:.1f}" y2="{y:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="0.75" opacity="0.5"/>'
        )

    cx = x0 + row_label_w
    for _ in range(len(nodes) + 1):
        elements.append(
            f'<line x1="{cx:.1f}" y1="{top:.1f}" x2="{cx:.1f}" y2="{y:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="0.75" opacity="0.5"/>'
        )
        cx += col_w
    elements.append(
        f'<rect x="{x0:.1f}" y="{top:.1f}" width="{available:.1f}" height="{y - top:.1f}" '
        f'fill="none" stroke="{theme.border_color}" stroke-width="1.25"/>'
    )
    return elements, y - top


# --- circuit_schematic (kind == "circuit_schematic") ----------------------
#
# Real electrical topology - junction nodes connected by wires, some of which
# carry a component symbol (resistor/capacitor/inductor/source/switch) -
# built on the same DiagramNode/DiagramEdge graph structure every other
# relationship kind already uses (see DiagramNode.lane/shape_role and
# DiagramEdge.label's own docstrings for the exact reuse convention), NOT an
# extension of `schematic`'s anchor/orbit system (see DiagramSpec.is_usable's
# own docstring: that illustrated-scene system is permanently retired after
# real, confirmed overlap/unreadability failures - wholly unsuited to
# precise wire-to-terminal topology anyway, which needs exact connection
# points, not "orbit near this other shape").
#
# Root cause this closes: a circuit-topology comparison (e.g. "Series vs
# Parallel - Valid and Invalid Reductions") used to get authored as
# `diagram_kind: "comparison"` - a generic card grid of text boxes - because
# no kind in this module could draw real wires/nodes/component symbols at
# all. See app.agents.prompts for the authoring-guidance half of this fix.

_CIRCUIT_COMPONENT_PREFIXES = {
    "R": "resistor", "C": "capacitor", "L": "inductor",
    "V": "source", "B": "source", "SW": "switch", "S": "switch",
}


def _parse_circuit_component(label: str) -> tuple[str, str]:
    """"R:220Ω" -> ("resistor", "220Ω"); "SW" -> ("switch", ""); "" ->
    ("wire", ""); "node A tap" (no recognised tag) -> ("wire", "node A tap")
    - an unrecognised tag degrades to a plain wire carrying that text as its
    own label, never a crash on a malformed/unexpected edge label. See
    DiagramEdge.label's own docstring for the full convention."""
    label = (label or "").strip()
    if not label:
        return "wire", ""
    if ":" in label:
        prefix, _, value = label.partition(":")
        kind = _CIRCUIT_COMPONENT_PREFIXES.get(prefix.strip().upper())
        if kind:
            return kind, value.strip()
        return "wire", label
    kind = _CIRCUIT_COMPONENT_PREFIXES.get(label.upper())
    if kind:
        return kind, ""
    return "wire", label


def _circuit_symbol_svg(kind: str, *, color: str) -> str:
    """A component glyph in LOCAL coordinates, centred on the origin,
    drawn along the local +x axis (the caller wraps this in a `translate
    (cx,cy) rotate(deg)` group - see `_draw_circuit_component` - so this
    never needs to know its own final position or orientation). Every
    primitive here is a plain line/path, the same "no font-dependent glyph,
    ever" rule every other shape in this module already follows (see
    the icon-badge section's own comment above)."""
    sw = 2.2
    if kind == "resistor":
        pts = [(-17, 0), (-11, -7), (-5.5, 7), (0, -7), (5.5, 7), (11, -7), (17, 0)]
        d = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in pts)
        return (
            f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{sw}" '
            f'stroke-linejoin="round" stroke-linecap="round"/>'
        )
    if kind == "capacitor":
        return (
            f'<line x1="-3" y1="-11" x2="-3" y2="11" stroke="{color}" stroke-width="{sw + 0.8:.1f}" stroke-linecap="round"/>'
            f'<line x1="3" y1="-11" x2="3" y2="11" stroke="{color}" stroke-width="{sw + 0.8:.1f}" stroke-linecap="round"/>'
        )
    if kind == "inductor":
        arcs = []
        for i in range(4):
            cx = -15.0 + i * 10.0
            arcs.append(
                f'<path d="M{cx - 5:.1f},0 A5,6 0 0 1 {cx + 5:.1f},0" fill="none" '
                f'stroke="{color}" stroke-width="{sw}"/>'
            )
        return "".join(arcs)
    if kind == "source":
        # Standard long-bar/short-bar cell symbol - long bar is the positive
        # terminal, by convention the one facing the edge's own direction of
        # travel (source -> target), so a model's "V:9V" edge consistently
        # reads with + toward its declared target.
        return (
            f'<line x1="-5" y1="-12" x2="-5" y2="12" stroke="{color}" stroke-width="{sw + 1.4:.1f}" stroke-linecap="round"/>'
            f'<line x1="5" y1="-6" x2="5" y2="6" stroke="{color}" stroke-width="{sw + 0.4:.1f}" stroke-linecap="round"/>'
        )
    if kind == "switch":
        return (
            f'<circle cx="-11" cy="0" r="2.4" fill="{color}"/>'
            f'<line x1="-11" y1="0" x2="10" y2="-9" stroke="{color}" stroke-width="{sw}" stroke-linecap="round"/>'
            f'<circle cx="11" cy="0" r="2.4" fill="{color}"/>'
        )
    return ""


def _draw_circuit_component(
    cx: float, cy: float, angle_deg: float, kind: str, value: str, *, theme: TemplateTheme, side: float = 1.0,
) -> str:
    glyph = _circuit_symbol_svg(kind, color=theme.text_color)
    if not glyph:
        return ""
    # class="diagram-icon" - the SAME marker _draw_icon already uses for its
    # own small-local-coordinate glyphs (see its own comment): this
    # component symbol is drawn in a small LOCAL box (roughly -20..20)
    # around the origin, meant to be read only through this transform.
    # Without this exact class, app.services.diagram_render_qa's geometry
    # scan (which has no notion of SVG `transform`) misreads the glyph's
    # own small negative local coordinates as absolute canvas points - a
    # real, confirmed false `out_of_canvas` finding this closes.
    svg = f'<g class="diagram-icon" transform="translate({cx:.1f},{cy:.1f}) rotate({angle_deg:.1f})">{glyph}</g>'
    if value.strip():
        # The value label is drawn upright in PANEL space (never rotated
        # with the glyph - a 9V battery drawn vertically must not print its
        # label sideways), offset perpendicular to the wire so it never
        # sits on top of the glyph itself.
        label_size = _scaled_font_size(_CIRCUIT_LABEL_SIZE)
        rad = math.radians(angle_deg)
        # `side` (-1.0/+1.0, see the fan-out loop in _draw_one_circuit_panel)
        # pushes the label AWAY from the shared centerline a fanned-out rail
        # was offset from, not always in one fixed direction - a real,
        # confirmed bug otherwise: with 2 parallel rails only _CIRCUIT_FAN_
        # STEP (22px) apart, a fixed "always below/right" offset put the TOP
        # rail's own label almost exactly on top of the BOTTOM rail's wire
        # (label baseline ~0.7px from the second wire, measured directly from
        # a real rendered SVG). A single, non-fanned component (side=1.0,
        # the default) keeps the original always-below/right placement.
        offset = 16.0 * side
        lx = cx - math.sin(rad) * offset
        ly = cy + math.cos(rad) * offset
        label_svg, _ = _text(
            lx, ly + label_size * 0.35, [value.strip()],
            font_size=label_size, weight=600, color=theme.muted_color, font_family=theme.font_family,
        )
        svg += label_svg
    return svg


def _circuit_panel_positions(
    node_ids: list[str], edges: list[tuple[str, str]], *, box_x: float, box_y: float, box_w: float, box_h: float
) -> dict[str, tuple[float, float]]:
    """Deterministic layered (Sugiyama-style) layout for one small circuit's
    junction nodes: BFS rank = hop count from the best-connected node, nodes
    sharing a rank stack in one vertical column. This is what makes a series
    chain read left-to-right (A, B, C each one hop further) AND a parallel
    pair read as two columns (both components tie the SAME two nodes, so
    both land at rank 0/rank 1 regardless of which one the model listed
    first) AND an "invalid - different node" variant read as a visible
    mismatch (two SEPARATE nodes that both happen to be one hop from the
    source land in the same column, side by side, rather than being forced
    to overlap at one shared position) - without any kind-specific series-
    vs-parallel branching: the same one algorithm produces a sensible
    picture for all of them, and for any future topology (e.g. a bridge/
    Wheatstone network) nobody has hand-cased here yet."""
    if not node_ids:
        return {}
    adjacency: dict[str, list[str]] = {n: [] for n in node_ids}
    for a, b in edges:
        if a in adjacency and b in adjacency and a != b:
            adjacency[a].append(b)
            adjacency[b].append(a)

    degree = {n: len(adjacency[n]) for n in node_ids}
    # A true endpoint (degree 1, first declared) makes a plain series chain
    # read as a clean straight line left-to-right (A -> B -> C) instead of
    # starting from the middle node and splaying both neighbours out beside
    # it - which is still topologically correct but reads as a "V" rather
    # than a line. Only falls back to "most-connected node" (the old rule,
    # still right for a branching/hub shape - e.g. the invalid pseudo-series
    # variant's extra tap - or a pure parallel pair where every node has
    # degree >= 2) when no true endpoint exists.
    endpoints = [n for n in node_ids if degree[n] == 1]
    root = endpoints[0] if endpoints else max(node_ids, key=lambda n: (degree[n], -node_ids.index(n)))

    rank: dict[str, int] = {root: 0}
    frontier = [root]
    while frontier:
        nxt: list[str] = []
        for n in frontier:
            for neighbour in adjacency[n]:
                if neighbour not in rank:
                    rank[neighbour] = rank[n] + 1
                    nxt.append(neighbour)
        frontier = nxt
    # Any node unreachable from root (a disconnected sub-circuit - not
    # expected for a well-formed panel, but never a crash) gets its own
    # trailing rank so it still renders instead of vanishing.
    next_rank = (max(rank.values()) + 1) if rank else 0
    for n in node_ids:
        if n not in rank:
            rank[n] = next_rank

    ranks_present = sorted(set(rank.values()))
    rank_index = {r: i for i, r in enumerate(ranks_present)}
    num_cols = len(ranks_present)
    columns: dict[int, list[str]] = {}
    for n in node_ids:  # declaration order -> stable within-rank ordering
        columns.setdefault(rank_index[rank[n]], []).append(n)

    positions: dict[str, tuple[float, float]] = {}
    for col, members in columns.items():
        x = box_x + box_w * (col + 1) / (num_cols + 1)
        count = len(members)
        for i, n in enumerate(members):
            y = box_y + box_h * (i + 1) / (count + 1)
            positions[n] = (x, y)
    return positions


# 15.0, not a smaller "fits more on a small panel" size that first looked
# tempting - the same MIN_READABLE_PX floor every other kind's own label
# size constant is calibrated against (see diagram_render_qa.readability_
# issues) would reject anything much smaller once scaled down to the
# document's real on-page width; RING_LABEL_SIZE already proves 15.0 clears
# it comfortably for small circular/compact shapes like these.
_CIRCUIT_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
_CIRCUIT_HEADER_SIZE = 16.5
_CIRCUIT_CAPTION_SIZE = 15.0
_CIRCUIT_MIN_PANEL_W = 240.0
_CIRCUIT_PANEL_GUTTER = 22.0
_CIRCUIT_ROW_GAP = 20.0
_CIRCUIT_DRAW_HEIGHT = 190.0
# 36.0, not the original 22.0: a fanned rail's own y also has to clear the
# shared junction node's OWN label, which sits a fixed ~10px
# (_CIRCUIT_DOT_R + 6) above/below the node's unfanned y - at 22.0 (±11.0
# half-step) the nearer rail came within ~1px of that node label, a real,
# confirmed near-overlap measured directly from a rendered SVG's own
# coordinates alongside the label-collision bug the `side` parameter above
# fixes.
_CIRCUIT_FAN_STEP = 36.0
_CIRCUIT_DOT_R = 4.0


def _draw_one_circuit_panel(
    *, junctions: list[DiagramNode], caption: DiagramNode | None, edges: list[DiagramEdge],
    lane: str, x: float, y: float, width: float, theme: TemplateTheme,
) -> tuple[str, float]:
    elements: list[str] = []
    cursor_y = y

    if lane.strip():
        header_svg, header_h = _text(
            x + width / 2, cursor_y + _CIRCUIT_HEADER_SIZE, [lane.strip()],
            font_size=_scaled_font_size(_CIRCUIT_HEADER_SIZE), weight=700,
            color=theme.text_color, font_family=theme.font_family,
        )
        elements.append(header_svg)
        cursor_y += header_h + 10.0

    box_x, box_y, box_w, box_h = x + 14.0, cursor_y, width - 28.0, _CIRCUIT_DRAW_HEIGHT
    node_ids = [n.id for n in junctions if n.id]
    positions = _circuit_panel_positions(
        node_ids, [(e.source, e.target) for e in edges], box_x=box_x, box_y=box_y, box_w=box_w, box_h=box_h,
    )
    by_id = {n.id: n for n in junctions if n.id}

    # Group parallel edges (same unordered node pair) so 2+ components tied
    # to the identical two nodes fan out instead of drawing on top of each
    # other - the exact geometry a VALID parallel pair needs to read clearly
    # as "two separate branches between the same two nodes."
    groups: dict[frozenset, list[DiagramEdge]] = {}
    order: list[frozenset] = []
    for e in edges:
        if e.source not in positions or e.target not in positions:
            continue
        key = frozenset((e.source, e.target))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(e)

    for key in order:
        group = groups[key]
        ax, ay = positions[group[0].source]
        bx, by = positions[group[0].target]
        # Right-angle (Manhattan) routing via a shared "rail" - not a direct
        # diagonal/curved line - THE visual convention that makes this read
        # as an actual wired circuit rather than a generic node graph.
        # `horizontal` picks which axis the rail runs along: nodes almost
        # always differ more in x (different BFS-rank columns - see
        # _circuit_panel_positions), so the rail is a horizontal run at some
        # y between the two nodes' own y, reached by a short vertical stub
        # off each one. The component sits on the RAIL itself (guaranteed
        # real length = the dominant-axis separation, never zero), not on
        # the stub - which is what keeps this correct even when both nodes
        # happen to share the exact same y (a plain series chain: A, B, C
        # all sit on one centred row - see _circuit_panel_positions - so
        # naive "bend at the midpoint column" routing would put the
        # component on a zero-length vertical stub there instead). A fan
        # offset (multiple components between the SAME two nodes - a
        # parallel pair) shifts the rail itself away from that baseline,
        # which is exactly the classic parallel-resistor "ladder rung"
        # picture: several rails at different offsets, each with its own
        # component, between two shared stub points.
        horizontal = abs(bx - ax) >= abs(by - ay)
        n = len(group)
        for i, e in enumerate(group):
            offset = (i - (n - 1) / 2.0) * _CIRCUIT_FAN_STEP
            if horizontal:
                rail_y = (ay + by) / 2 + offset
                path_d = f"M{ax:.1f},{ay:.1f} L{ax:.1f},{rail_y:.1f} L{bx:.1f},{rail_y:.1f} L{bx:.1f},{by:.1f}"
                mx, my = (ax + bx) / 2, rail_y
                angle_deg = 0.0
                label_dx, label_dy = (0.0, 1.0)
            else:
                rail_x = (ax + bx) / 2 + offset
                path_d = f"M{ax:.1f},{ay:.1f} L{rail_x:.1f},{ay:.1f} L{rail_x:.1f},{by:.1f} L{bx:.1f},{by:.1f}"
                mx, my = rail_x, (ay + by) / 2
                angle_deg = 90.0
                label_dx, label_dy = (1.0, 0.0)
            elements.append(f'<path d="{path_d}" fill="none" stroke="{theme.text_color}" stroke-width="1.8"/>')
            # Which side of the shared centerline THIS rail fanned to (see
            # _draw_circuit_component's own comment) - a single, non-fanned
            # edge (offset == 0, n == 1) keeps the original default (1.0).
            side = -1.0 if offset < -0.01 else 1.0
            component_kind, value = _parse_circuit_component(e.label)
            if component_kind != "wire":
                elements.append(
                    _draw_circuit_component(mx, my, angle_deg, component_kind, value, theme=theme, side=side)
                )
            elif value:
                # A plain (uncomponented) wire's own text, e.g. a bare node-
                # tap annotation - offset to the side of its own rung (and,
                # same reasoning as the component label above, AWAY from a
                # fanned sibling's own side) so it never collides with it.
                label_size = _scaled_font_size(_CIRCUIT_LABEL_SIZE)
                offset_label = 14.0 * side
                lx = mx + label_dx * offset_label
                ly = my + label_dy * offset_label
                label_svg, _ = _text(
                    lx, ly + label_size * 0.35, [value], font_size=label_size, weight=500,
                    color=theme.muted_color, font_family=theme.font_family,
                )
                elements.append(label_svg)

    for node_id, (nx, ny) in positions.items():
        node = by_id.get(node_id)
        # Deliberately NOT wrapped in `class="diagram-node"`/"diagram-box"`
        # (the convention `_node_boxes`/`text_overflow_issues` key off of,
        # see app.services.diagram_render_qa's own module docstring): that
        # pairing assumes the label is drawn INSIDE its own box, the same
        # way `_node_block` always has - a junction's label is deliberately
        # drawn just OUTSIDE its tiny dot instead (see below), which would
        # read as a false "text overflow" against that assumption. Same
        # reasoning the existing external-label primitives (`_anchored_
        # label`/`_caption_text`, used by donut_segments/orbit_diagram) are
        # already exempt for.
        elements.append(f'<circle cx="{nx:.1f}" cy="{ny:.1f}" r="{_CIRCUIT_DOT_R:.1f}" fill="{theme.text_color}"/>')
        label = (node.label.strip() if node else "") or node_id
        label_size = _scaled_font_size(_CIRCUIT_LABEL_SIZE)
        below = ny < box_y + box_h / 2
        label_y = ny + (label_size + 8.0 if below else -(_CIRCUIT_DOT_R + 6.0))
        label_svg, _ = _text(
            nx, label_y, [label], font_size=label_size, weight=600,
            color=theme.text_color, font_family=theme.font_family,
        )
        elements.append(label_svg)

    cursor_y = box_y + box_h + 10.0

    if caption is not None and (caption.label.strip() or caption.detail.strip()):
        verdict = caption.label.strip().lower()
        # Checked in this order deliberately: "invalid" contains "valid" as
        # a literal substring, so testing for it second (only once the
        # "invalid"/"✗" case has already been ruled out) is what keeps
        # "✗ Invalid" from ever being misread as the valid/green case.
        is_invalid = "invalid" in verdict or caption.label.strip().startswith("✗")
        is_valid = not is_invalid and ("valid" in verdict or caption.label.strip().startswith("✓"))
        badge_color = "#dc2626" if is_invalid else ("#16a34a" if is_valid else theme.muted_color)
        if caption.label.strip():
            badge_svg, badge_h = _text(
                x + width / 2, cursor_y + _CIRCUIT_CAPTION_SIZE, [caption.label.strip()],
                font_size=_scaled_font_size(_CIRCUIT_CAPTION_SIZE), weight=700,
                color=badge_color, font_family=theme.font_family,
            )
            elements.append(badge_svg)
            cursor_y += badge_h + 4.0
        if caption.detail.strip():
            detail_lines = _wrap(caption.detail, font_size=_CIRCUIT_CAPTION_SIZE, width=width - 16.0, max_lines=3)
            detail_svg, detail_h = _text(
                x + width / 2, cursor_y + _CIRCUIT_CAPTION_SIZE, detail_lines,
                font_size=_scaled_font_size(_CIRCUIT_CAPTION_SIZE), weight=400,
                color=theme.muted_color, font_family=theme.font_family,
            )
            elements.append(detail_svg)
            cursor_y += detail_h

    panel_border = (
        f'<rect x="{x:.1f}" y="{y - 10:.1f}" width="{width:.1f}" height="{(cursor_y - y + 20):.1f}" '
        f'rx="10" fill="none" stroke="{theme.border_color}" stroke-width="1.2"/>'
    )
    elements.insert(0, panel_border)
    return "".join(elements), cursor_y - y + 20


def _layout_circuit_schematic(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    """One circuit, or (when `DiagramNode.lane` varies) several small
    captioned circuit panels side by side - the multi-scenario comparison
    shape "Series vs Parallel - Valid and Invalid Reductions" needs, reusing
    the exact same "grow down into another row, never shrink past a
    readable floor" wrapping rule `_layout_comparison` already established
    for its own card grid."""
    panels: dict[str, list[DiagramNode]] = {}
    panel_order: list[str] = []
    for node in nodes:
        lane = node.lane.strip()
        if lane not in panels:
            panels[lane] = []
            panel_order.append(lane)
        panels[lane].append(node)

    if not panel_order:
        return [], 0.0

    available = CANVAS_WIDTH - 2 * MARGIN
    cols_per_row = max(
        1, int((available + _CIRCUIT_PANEL_GUTTER) / (_CIRCUIT_MIN_PANEL_W + _CIRCUIT_PANEL_GUTTER))
    )
    cols_per_row = min(cols_per_row, len(panel_order))
    panel_w = (available - (cols_per_row - 1) * _CIRCUIT_PANEL_GUTTER) / cols_per_row

    elements: list[str] = []
    y = top
    for row_start in range(0, len(panel_order), cols_per_row):
        row_lanes = panel_order[row_start : row_start + cols_per_row]
        x = MARGIN
        row_height = 0.0
        for lane in row_lanes:
            panel_nodes = panels[lane]
            caption = next((n for n in panel_nodes if n.shape_role == "caption"), None)
            junctions = [n for n in panel_nodes if n.shape_role != "caption" and n.id]
            junction_ids = {n.id for n in junctions}
            panel_edges = [e for e in edges if e.source in junction_ids and e.target in junction_ids]
            svg, height = _draw_one_circuit_panel(
                junctions=junctions, caption=caption, edges=panel_edges,
                lane=lane, x=x, y=y, width=panel_w, theme=theme,
            )
            elements.append(svg)
            row_height = max(row_height, height)
            x += panel_w + _CIRCUIT_PANEL_GUTTER
        y += row_height + _CIRCUIT_ROW_GAP

    return elements, y - _CIRCUIT_ROW_GAP - top


# --- periodic_table: the real, fixed 118-element grid -----------------------
# (app.render.periodic_table_data) - see DIAGRAM_KINDS' own comment in
# app.schemas.diagram for why this is a hardcoded reference table, never
# authored by a model, the same way `toc` is a deterministic page nothing
# ever asks the writer agent to invent.

# 16.0, not a smaller value that first looked tempting - the readability
# floor this whole module's render-QA checker enforces (MIN_READABLE_PX,
# app.services.diagram_render_qa) is checked AFTER scaling this diagram's
# own CANVAS_WIDTH (880) down to the page's real display width
# (CONTENT_WIDTH, 666) - a real, confirmed case: 14.0 scaled to ~10.6px,
# just under the 11.0px floor, failing every real generation attempt.
# 16.0 scales to ~12.1px, comfortably clear.
# 43.0, not 46.0 (first tried, before 16.0's extra width pushed the 18th
# column past CANVAS_WIDTH - a real, confirmed `out_of_canvas` finding):
# (CANVAS_WIDTH - 2*MARGIN - _PT_GUTTER) / 18 columns, exactly - leaves the
# same right-hand margin every other kind's canvas already keeps.
_PT_CELL_W = 43.0
_PT_CELL_H = 50.0
_PT_GUTTER = 26.0  # narrow left column for period numbers
_PT_SYMBOL_SIZE = 16.0
_PT_NUMBER_SIZE = 9.0
_PT_STRIP_GAP = 18.0  # blank row between the main grid and the f-block strips


def _pt_cell(
    x: float, y: float, *, symbol: str, atomic_number: int, fill: str, stroke: str, theme: TemplateTheme,
    highlight_detail: str = "",
) -> str:
    tooltip = f"{symbol} ({atomic_number})"
    if highlight_detail:
        tooltip = f"{tooltip} — {highlight_detail}"
    parts = [
        f"<title>{escape(tooltip)}</title>",
        f'<rect class="diagram-box" x="{x:.1f}" y="{y:.1f}" width="{_PT_CELL_W - 3:.1f}" '
        f'height="{_PT_CELL_H - 3:.1f}" rx="4" fill="{fill}" stroke="{stroke}" stroke-width="1.3"/>',
        f'<text x="{x + 5:.1f}" y="{y + _PT_NUMBER_SIZE + 4:.1f}" font-size="{_PT_NUMBER_SIZE:.1f}" '
        f'fill="{theme.muted_color}" text-anchor="start" font-family="{escape(theme.font_family)}">'
        f"{atomic_number}</text>",
        f'<text x="{x + (_PT_CELL_W - 3) / 2:.1f}" y="{y + _PT_CELL_H / 2 + 10:.1f}" '
        f'font-size="{_PT_SYMBOL_SIZE:.1f}" font-weight="700" fill="{theme.text_color}" '
        f'text-anchor="middle" font-family="{escape(theme.font_family)}">{escape(symbol)}</text>',
    ]
    return f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>'


def _layout_periodic_table(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    """The real 118-element grid, always drawn complete and scientifically
    correct from `app.render.periodic_table_data.ELEMENTS` - `nodes` never
    supplies the grid itself (see DiagramSpec.is_usable's own periodic_table
    case), only an OPTIONAL small set of highlighted cells: a node whose
    `id` matches a real element symbol (case-insensitive) gets its own
    `color` as a fill override and, if `detail` is set, a line in the small
    legend below the grid - exactly the "which cells to annotate, never the
    grid itself" contract DIAGRAM_KINDS' own periodic_table comment
    describes."""
    from app.render.periodic_table_data import ACTINIDES, BY_SYMBOL, LANTHANIDES, MAIN_GRID, block_fill

    highlights = {
        n.id.strip().lower(): n for n in nodes if n.id and n.id.strip().lower() in BY_SYMBOL
    }

    grid_x0 = MARGIN + _PT_GUTTER
    elements: list[str] = []

    def _draw_row(items: list, *, row_top: float, col_of) -> None:
        for el in items:
            col = col_of(el)
            x = grid_x0 + (col - 1) * _PT_CELL_W
            highlight = highlights.get(el.symbol.lower())
            fill = (highlight.color.strip() if highlight and highlight.color.strip() else block_fill(el.block))
            stroke = theme.border_color if not highlight else theme.accent_color
            elements.append(
                _pt_cell(
                    x, row_top, symbol=el.symbol, atomic_number=el.atomic_number,
                    fill=fill, stroke=stroke, theme=theme,
                    highlight_detail=highlight.detail if highlight else "",
                )
            )

    for period in range(1, 8):
        row_top = top + (period - 1) * _PT_CELL_H
        _draw_row([e for e in MAIN_GRID if e.period == period], row_top=row_top, col_of=lambda e: e.group)

    grid_bottom = top + 7 * _PT_CELL_H
    lant_top = grid_bottom + _PT_STRIP_GAP
    act_top = lant_top + _PT_CELL_H
    _draw_row(LANTHANIDES, row_top=lant_top, col_of=lambda e: (e.f_index or 0) + 2)
    _draw_row(ACTINIDES, row_top=act_top, col_of=lambda e: (e.f_index or 0) + 2)

    cursor_y = act_top + _PT_CELL_H + 10.0

    if any(n.detail.strip() for n in highlights.values()):
        cursor_y += 10.0
        for symbol_id, node in [(sid, n) for sid, n in highlights.items() if n.detail.strip()]:
            element = BY_SYMBOL[symbol_id]
            swatch_color = node.color.strip() if node.color.strip() else block_fill(element.block)
            elements.append(
                f'<rect x="{MARGIN:.1f}" y="{cursor_y - 11:.1f}" width="14" height="14" rx="3" '
                f'fill="{swatch_color}" stroke="{theme.border_color}" stroke-width="1"/>'
            )
            label_svg, label_h = _text(
                MARGIN + 22, cursor_y, [f"{element.symbol} ({element.name}) — {node.detail.strip()}"],
                font_size=_scaled_font_size(12.5), weight=500, color=theme.text_color,
                font_family=theme.font_family, anchor="start",
            )
            elements.append(label_svg)
            cursor_y += max(label_h, 18.0) + 6.0

    return elements, cursor_y - top


# --- graph/chart (kind == "graph") -------------------------------------------

# Fixed, not theme-derived - same "universal convention, not brand colour"
# reasoning as _FLOW_ROLE_COLORS/_HIERARCHY_LEVEL_COLORS above. Cycles so any
# count of functions/series still gets a distinct, readable colour.
_GRAPH_SERIES_COLORS = ("#2563eb", "#dc2626", "#16a34a", "#d97706", "#7c3aed", "#0891b2")

_GRAPH_PLOT_HEIGHT = 320.0
_GRAPH_AXIS_LABEL_SIZE = 16.0  # diagram-correctness audit: raised to clear this module's own >=12px post-scale detail-line target (raw >=15.9)
_GRAPH_TICK_LABEL_SIZE = 16.0  # diagram-correctness audit: raised to clear this module's own >=12px post-scale detail-line target (raw >=15.9)
_GRAPH_LEGEND_ROW_HEIGHT = 20.0


def _fmt_tick(value: float) -> str:
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


def _layout_graph(spec: DiagramSpec, *, theme: TemplateTheme, top: float) -> tuple[list[str], float]:
    """Mathematical function plots and categorical bar/line charts -
    deterministic, never a raster image: axes, gridlines and labels are
    drawn directly, and plotted content comes from real data (a function
    safely sampled via app.render.graph_math, or the spec's own series
    values) - never an invented scale or dataset."""
    elements: list[str] = []
    plot_left = MARGIN + 56.0
    plot_right = CANVAS_WIDTH - MARGIN - 16.0
    plot_width = plot_right - plot_left
    plot_top = top + 8.0
    plot_bottom = plot_top + _GRAPH_PLOT_HEIGHT

    is_function = spec.graph_type == "function"
    series_labels: list[str]
    if is_function:
        x_min = spec.x_min if spec.x_min is not None else -10.0
        x_max = spec.x_max if spec.x_max is not None else 10.0
        curves = [
            (fn.label or fn.expression, sample_function(fn.expression, x_min, x_max))
            for fn in spec.functions
            if fn.expression.strip()
        ]
        curves = [(label, points) for label, points in curves if points]
        series_labels = [label for label, _ in curves]
        all_y = [y for _, points in curves for _, y in points]
        y_lo, y_hi = (min(all_y), max(all_y)) if all_y else (-1.0, 1.0)
        pad = (y_hi - y_lo) * 0.1 or 1.0
        y_lo, y_hi = y_lo - pad, y_hi + pad

        def scale_x(value: float) -> float:
            return plot_left + (value - x_min) / (x_max - x_min) * plot_width

    else:
        categories = spec.categories
        series_labels = [s.label or f"Series {i + 1}" for i, s in enumerate(spec.series)]
        all_values = [v for s in spec.series for v in s.values]
        y_lo, y_hi = (min(all_values), max(all_values)) if all_values else (0.0, 1.0)
        if spec.graph_type == "bar":
            # Bar height is a visual proportion of the value - starting
            # anywhere but zero would misrepresent every bar's real size,
            # the standard bar-chart convention. A line chart has no such
            # convention, so it keeps the padded-around-the-data range below.
            y_lo = min(0.0, y_lo)
            y_hi = max(0.0, y_hi) + (y_hi - y_lo) * 0.1 or 1.0
        else:
            pad = (y_hi - y_lo) * 0.1 or 1.0
            y_lo, y_hi = y_lo - pad, y_hi + pad
        slot_width = plot_width / max(len(categories), 1)

        def scale_x(index: float) -> float:  # noqa: ANN001 - index is a category position here
            return plot_left + index * slot_width

    # Snap the drawn axis extent to bracket the computed "nice" ticks (the
    # same convention most charting libraries use) - without this, a padded
    # range that doesn't land on a round number (e.g. 0..97) leaves the top
    # of the plot with no gridline at all, which reads as unfinished rather
    # than textbook-clean.
    y_ticks = nice_ticks(y_lo, y_hi)
    y_lo, y_hi = min(y_lo, y_ticks[0]), max(y_hi, y_ticks[-1])

    def scale_y(value: float) -> float:
        if y_hi <= y_lo:
            return plot_bottom
        return plot_bottom - (value - y_lo) / (y_hi - y_lo) * _GRAPH_PLOT_HEIGHT

    # Plot area background + border, gridlines and y-axis ticks.
    elements.append(
        f'<rect x="{plot_left:.1f}" y="{plot_top:.1f}" width="{plot_width:.1f}" '
        f'height="{_GRAPH_PLOT_HEIGHT:.1f}" fill="{theme.surface_color}" '
        f'stroke="{theme.border_color}" stroke-width="1"/>'
    )
    for tick in y_ticks:
        ty = scale_y(tick)
        elements.append(
            f'<line x1="{plot_left:.1f}" y1="{ty:.1f}" x2="{plot_right:.1f}" y2="{ty:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="1" stroke-dasharray="3,3"/>'
        )
        label_svg, _ = _text(
            plot_left - 8, ty + _GRAPH_TICK_LABEL_SIZE / 3, [_fmt_tick(tick)],
            font_size=_GRAPH_TICK_LABEL_SIZE, weight=400, color=theme.muted_color,
            font_family=theme.font_family, anchor="end",
        )
        elements.append(label_svg)

    if is_function:
        for tick in nice_ticks(x_min, x_max):
            tx = scale_x(tick)
            label_svg, _ = _text(
                tx, plot_bottom + _GRAPH_TICK_LABEL_SIZE + 4, [_fmt_tick(tick)],
                font_size=_GRAPH_TICK_LABEL_SIZE, weight=400, color=theme.muted_color,
                font_family=theme.font_family,
            )
            elements.append(label_svg)
        # x and y axes themselves, where they cross zero (or the plot's
        # own edge when zero is outside the visible range).
        zero_y = scale_y(0.0) if y_lo <= 0.0 <= y_hi else plot_bottom
        elements.append(
            f'<line x1="{plot_left:.1f}" y1="{zero_y:.1f}" x2="{plot_right:.1f}" y2="{zero_y:.1f}" '
            f'stroke="{theme.text_color}" stroke-width="1.5"/>'
        )
        zero_x = scale_x(0.0) if x_min <= 0.0 <= x_max else plot_left
        elements.append(
            f'<line x1="{zero_x:.1f}" y1="{plot_top:.1f}" x2="{zero_x:.1f}" y2="{plot_bottom:.1f}" '
            f'stroke="{theme.text_color}" stroke-width="1.5"/>'
        )
        for index, (_, points) in enumerate(curves):
            color = _GRAPH_SERIES_COLORS[index % len(_GRAPH_SERIES_COLORS)]
            path = " ".join(
                f"{'M' if i == 0 else 'L'}{scale_x(x):.1f},{scale_y(y):.1f}" for i, (x, y) in enumerate(points)
            )
            elements.append(f'<path d="{path}" fill="none" stroke="{color}" stroke-width="2.5"/>')
    else:
        for index, category in enumerate(categories):
            cx = scale_x(index) + slot_width / 2
            label_svg, _ = _text(
                cx, plot_bottom + _GRAPH_TICK_LABEL_SIZE + 4,
                _wrap(category, font_size=_GRAPH_TICK_LABEL_SIZE, width=slot_width),
                font_size=_GRAPH_TICK_LABEL_SIZE, weight=400, color=theme.muted_color,
                font_family=theme.font_family,
            )
            elements.append(label_svg)
        zero_y = scale_y(0.0)
        elements.append(
            f'<line x1="{plot_left:.1f}" y1="{zero_y:.1f}" x2="{plot_right:.1f}" y2="{zero_y:.1f}" '
            f'stroke="{theme.text_color}" stroke-width="1.5"/>'
        )
        if spec.graph_type == "bar":
            series_count = max(len(spec.series), 1)
            bar_gutter = slot_width * 0.15
            group_width = slot_width - bar_gutter
            bar_width = group_width / series_count
            for s_index, s in enumerate(spec.series):
                color = _GRAPH_SERIES_COLORS[s_index % len(_GRAPH_SERIES_COLORS)]
                for c_index, value in enumerate(s.values):
                    bx = scale_x(c_index) + bar_gutter / 2 + s_index * bar_width
                    by = scale_y(max(value, 0.0))
                    bh = abs(scale_y(value) - scale_y(0.0))
                    elements.append(
                        f'<rect x="{bx:.1f}" y="{by:.1f}" width="{(bar_width * 0.85):.1f}" '
                        f'height="{bh:.1f}" fill="{color}" rx="2"/>'
                    )
        else:  # line
            for s_index, s in enumerate(spec.series):
                color = _GRAPH_SERIES_COLORS[s_index % len(_GRAPH_SERIES_COLORS)]
                points = [(scale_x(i) + slot_width / 2, scale_y(v)) for i, v in enumerate(s.values)]
                path = " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}" for i, (x, y) in enumerate(points))
                elements.append(f'<path d="{path}" fill="none" stroke="{color}" stroke-width="2.5"/>')
                for x, y in points:
                    elements.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.5" fill="{color}"/>')

    bottom = plot_bottom + _GRAPH_TICK_LABEL_SIZE + 18.0

    if spec.x_label.strip():
        label_svg, label_h = _text(
            (plot_left + plot_right) / 2, bottom + _GRAPH_AXIS_LABEL_SIZE, [spec.x_label],
            font_size=_GRAPH_AXIS_LABEL_SIZE, weight=600, color=theme.text_color, font_family=theme.font_family,
        )
        elements.append(label_svg)
        bottom += label_h + 10.0

    if spec.y_label.strip():
        mid_y = (plot_top + plot_bottom) / 2
        elements.append(
            f'<text x="{(MARGIN + 14):.1f}" y="{mid_y:.1f}" font-size="{_GRAPH_AXIS_LABEL_SIZE:.1f}" '
            f'font-weight="600" fill="{theme.text_color}" text-anchor="middle" '
            f'font-family="{escape(theme.font_family)}" '
            f'transform="rotate(-90 {(MARGIN + 14):.1f} {mid_y:.1f})">{escape(spec.y_label)}</text>'
        )

    if len(series_labels) > 1 or not is_function:
        legend_y = bottom + _GRAPH_LEGEND_ROW_HEIGHT / 2
        for index, label in enumerate(series_labels):
            color = _GRAPH_SERIES_COLORS[index % len(_GRAPH_SERIES_COLORS)]
            row_y = legend_y + index * _GRAPH_LEGEND_ROW_HEIGHT
            elements.append(f'<rect x="{plot_left:.1f}" y="{row_y - 9:.1f}" width="14" height="14" fill="{color}" rx="2"/>')
            label_svg, _ = _text(
                plot_left + 20, row_y + 4, [label],
                font_size=_GRAPH_TICK_LABEL_SIZE, weight=500, color=theme.text_color,
                font_family=theme.font_family, anchor="start",
            )
            elements.append(label_svg)
        bottom = legend_y + len(series_labels) * _GRAPH_LEGEND_ROW_HEIGHT

    return elements, bottom - top


# ---------------------------------------------------------------------------
# pyramid / funnel, matrix, radial mind map, venn - new SmartArt-style kinds.
# All four follow the exact same discipline every kind above already does:
# a shape only ever holds a short label (never truncated - grow/shrink-to-
# fit, never `_wrap`'s own ellipsis), the full explanation lives in the
# shared Key table below instead, and every drawn shape/arrow carries the
# common `class="diagram-box"`/`class="diagram-node"` markers so the
# existing render-QA geometry checks and hover/focus CSS apply unchanged.
# ---------------------------------------------------------------------------

_PYRAMID_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
_PYRAMID_MIN_LAYER_H = 56.0
_PYRAMID_APEX_W = 140.0
_PYRAMID_BASE_W = 640.0


def _layout_pyramid(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float, inverted: bool,
) -> tuple[list[str], float]:
    """Stacked trapezoid layers narrowing toward one end - a classic
    pyramid (inverted=False: `nodes[0]` is the narrow APEX/top layer,
    `nodes[-1]` the wide BASE/bottom layer - "levels of importance/
    foundation" content) or a funnel (inverted=True: the same node order,
    just drawn wide-top-narrow-bottom instead - "narrowing stages"
    content). One fixed semantic colour per layer (not theme-derived - the
    same "fixed palette" convention _WHEEL_SEGMENT_COLORS already uses),
    cycling if there are more layers than colours. A layer's own short
    label is centred and shrink-to-fit (_fit_boxed_text) - never
    `node.detail`, which has almost no room in a narrow apex layer; detail
    is a Key table row below instead, same rule as every ring/wheel/
    flowchart node above.

    Each layer draws a small OFFSET duplicate of its own trapezoid behind
    the real one (same points, shifted down-right, filled with that
    layer's own `stroke` tone) - a flat-design "stacked block" depth cue
    (the reference infographic template's own 3D pyramid style), zero new
    geometry math since it reuses the exact same `points` string already
    computed for the real shape, so it can never drift out of alignment
    with it or introduce a new text-fit/overlap risk."""
    count = len(nodes)
    if count == 0:
        return [], 0.0
    cx = CANVAS_WIDTH / 2
    layer_h = max(_PYRAMID_MIN_LAYER_H, min(110.0, 420.0 / count))
    if inverted:
        edge_widths = [_PYRAMID_BASE_W - (_PYRAMID_BASE_W - _PYRAMID_APEX_W) * k / count for k in range(count + 1)]
    else:
        edge_widths = [_PYRAMID_APEX_W + (_PYRAMID_BASE_W - _PYRAMID_APEX_W) * k / count for k in range(count + 1)]

    elements: list[str] = []
    key_entries: list[tuple[str, str, str]] = []
    y = top
    depth = 7.0
    for index, node in enumerate(nodes):
        w_top, w_bottom = edge_widths[index], edge_widths[index + 1]
        fill, stroke = _cycling_color_bold(node, theme, index)
        label_color, _detail_color = _readable_text_colors(fill, theme)
        points = (
            f"{cx - w_top / 2:.1f},{y:.1f} {cx + w_top / 2:.1f},{y:.1f} "
            f"{cx + w_bottom / 2:.1f},{y + layer_h:.1f} {cx - w_bottom / 2:.1f},{y + layer_h:.1f}"
        )
        shadow_points = (
            f"{cx - w_top / 2 + depth:.1f},{y + depth:.1f} {cx + w_top / 2 + depth:.1f},{y + depth:.1f} "
            f"{cx + w_bottom / 2 + depth:.1f},{y + layer_h + depth:.1f} {cx - w_bottom / 2 + depth:.1f},{y + layer_h + depth:.1f}"
        )
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        parts.append(f'<polygon points="{shadow_points}" fill="{stroke}" opacity="0.35"/>')
        parts.append(
            f'<polygon class="diagram-box" points="{points}" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )
        fit_w = max(min(w_top, w_bottom) * 0.9, 60.0)
        parts.append(
            _fit_boxed_text(
                cx, y + layer_h / 2, node.label, width=fit_w, height=layer_h * 0.75,
                color=label_color, theme=theme, base_size=_PYRAMID_LABEL_SIZE, min_size=10.0,
            )
        )
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        key_entries.append((str(index + 1), node.label, node.detail))
        y += layer_h

    key_gap = 28.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=y + key_gap, width=CANVAS_WIDTH - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, (y + key_gap + key_h - top)


# --- pyramid: a second visual style, "annotated" ---------------------------
#
# Diagram-variety fix (same client complaint the flow_chart/smart_art/
# layered_diagram/staircase_process/chevron_process style rotations above
# already address): a pyramid always drew as `_layout_pyramid`'s own
# centred trapezoid stack with the label INSIDE each layer. `_render_
# diagram_svg`'s own "pyramid" dispatch now also offers `_layout_pyramid_
# annotated` - the same trapezoid stack, shifted right, with each layer's
# full label+detail in a left-hand caption column joined to its own layer
# by a leader arrow - picked deterministically per diagram (see `_pyramid_
# style`). "funnel" (the same `_layout_pyramid(inverted=True)` geometry
# under its own kind name by default - see that dispatch branch's own
# comment) now ALSO offers its own distinct second look, `_layout_funnel_
# swimlane` (see that function's own docstring and `_funnel_style`) - but
# only when the model actually grouped its nodes into real `lane` columns
# (the same convention `swimlane`/`kanban_board`/`sipoc_diagram` already
# use), since that look needs at least 2 real columns to make sense; a
# funnel with no lanes keeps the plain trapezoid stack regardless of the
# digest.
def _pyramid_style(spec_key: str) -> str:
    """"blocks" (the original `_layout_pyramid`) or "annotated"
    (`_layout_pyramid_annotated`) for a pyramid - deterministic (a sha256
    digest of the diagram's own title + node labels, never Python's
    randomized `hash()`)."""
    digest = hashlib.sha256(spec_key.encode("utf-8")).digest()
    return "annotated" if digest[0] % 2 == 0 else "blocks"


def _funnel_style(spec_key: str) -> str:
    """"stack" (the original `_layout_pyramid(inverted=True)`) or
    "swimlane" (`_layout_funnel_swimlane`) for a funnel - deterministic
    (a sha256 digest of the diagram's own title + node labels, never
    Python's randomized `hash()`). The caller only honours "swimlane" when
    the spec actually has >=2 real lanes (see this module's own funnel
    dispatch comment) - this function's own result is purely about LOOK,
    not about whether the data supports it."""
    digest = hashlib.sha256(spec_key.encode("utf-8")).digest()
    return "swimlane" if digest[0] % 2 == 0 else "stack"


_FUNNEL_LANE_HEADER_H = 44.0
_FUNNEL_LANE_GAP = 10.0
_FUNNEL_CHIP_GAP = 12.0
_FUNNEL_CHIP_MIN_H = 48.0
_FUNNEL_CHIP_PAD_X = 16.0
_FUNNEL_LABEL_SIZE = 15.5
_FUNNEL_DETAIL_SIZE = 15.0
_FUNNEL_NECK_FRACTION = 0.3


def _layout_funnel_swimlane(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """Column headers (one per `DiagramNode.lane`, in the order first
    seen - the same lane convention `swimlane`/`kanban_board`/`sipoc_
    diagram` already use) sit above a wide-to-narrow funnel silhouette,
    each column holding its own item chips stacked vertically - the real
    presentation-software "backlog funnel" SmartArt look (distinct stages
    of a pipeline, narrowing left to right), visually distinct from
    `_layout_pyramid`'s own plain trapezoid-stack funnel (see this kind's
    own style-rotation comment above `_pyramid_style`).

    The funnel silhouette is bare decoration (`class="diagram-icon"`, no
    `diagram-box`) drawn BEHIND the chips purely as a visual cue - it
    never constrains a chip's own real size, so a lane with more/longer
    items than its neighbours simply draws a taller column of chips,
    never clipped or squeezed to fit the narrowing shape. Every chip is
    its own non-overlapping `diagram-box` (real gaps between chips and
    between lanes, not a 1px float-rounding inset), so no overlap-
    exemption is needed despite the decorative background."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    lanes: list[str] = []
    by_lane: dict[str, list[DiagramNode]] = {}
    for node in nodes:
        lane = node.lane.strip() or "Stage"
        if lane not in by_lane:
            lanes.append(lane)
            by_lane[lane] = []
        by_lane[lane].append(node)

    lane_count = len(lanes)
    usable_w = CANVAS_WIDTH - 2 * MARGIN
    col_w = usable_w / lane_count
    chip_w = col_w - 2 * _FUNNEL_CHIP_PAD_X
    # A chip's text is centre-anchored, so app.services.diagram_render_
    # qa's own right-edge formula (`tspan_x + estimated_width / 2`, tspan_x
    # being the chip's own centre) needs `estimated_width <= chip_w -
    # 2*BOX_PADDING + 2*TOLERANCE` to clear `chip_w`'s own box - wrapping
    # to the FULL chip_w (as every other kind's start-anchored text safely
    # does) left a confirmed, reproducible few-px overflow on text that
    # used nearly the whole width. 40px of margin clears that with room
    # to spare.
    text_wrap_w = max(chip_w - 40.0, 40.0)
    label_size = _scaled_font_size(_FUNNEL_LABEL_SIZE)
    detail_size = _scaled_font_size(_FUNNEL_DETAIL_SIZE)
    palette = _cycling_palette(theme)

    header_size = 16.0
    header_wrap_w = max(col_w - 2 * _FUNNEL_CHIP_PAD_X - 24.0, 40.0)
    header_lines_by_lane = {lane: (_wrap(lane, font_size=header_size, width=header_wrap_w, max_lines=999, bold=True) or ["—"]) for lane in lanes}
    max_header_lines = max(len(v) for v in header_lines_by_lane.values())
    header_h = max(_FUNNEL_LANE_HEADER_H, max_header_lines * header_size * LINE_HEIGHT + 16.0)

    funnel_top = top + header_h + _FUNNEL_LANE_GAP
    lane_stack_h: list[float] = []
    for lane in lanes:
        lane_nodes = by_lane[lane]
        stack_h = 0.0
        for node in lane_nodes:
            label_lines = _wrap(node.label, font_size=label_size, width=text_wrap_w, max_lines=999, bold=True) or ["—"]
            detail_lines = _wrap(node.detail, font_size=detail_size, width=text_wrap_w, max_lines=999)
            text_h = len(label_lines) * label_size * LINE_HEIGHT
            if detail_lines:
                text_h += 4.0 + len(detail_lines) * detail_size * LINE_HEIGHT
            stack_h += max(_FUNNEL_CHIP_MIN_H, text_h + 16.0) + _FUNNEL_CHIP_GAP
        lane_stack_h.append(max(stack_h - _FUNNEL_CHIP_GAP, 0.0))

    funnel_h = max(lane_stack_h, default=0.0)
    content_h = header_h + _FUNNEL_LANE_GAP + funnel_h

    elements: list[str] = []
    # The funnel's own silhouette: one trapezoid per column boundary,
    # each narrower than the last (the "pipeline narrows toward
    # conversion" look), drawn as a single soft-filled band per lane so
    # it never has to be one impossibly-complex multi-point polygon.
    for index, lane in enumerate(lanes):
        frac_left = index / lane_count
        frac_right = (index + 1) / lane_count
        h_left = funnel_h * (1.0 - frac_left * (1.0 - _FUNNEL_NECK_FRACTION))
        h_right = funnel_h * (1.0 - frac_right * (1.0 - _FUNNEL_NECK_FRACTION))
        x_left = MARGIN + index * col_w
        x_right = x_left + col_w
        mid_y = funnel_top + funnel_h / 2
        _pastel_fill, stroke = palette[index % len(palette)]
        points = (
            f"{x_left:.1f},{mid_y - h_left / 2:.1f} {x_right:.1f},{mid_y - h_right / 2:.1f} "
            f"{x_right:.1f},{mid_y + h_right / 2:.1f} {x_left:.1f},{mid_y + h_left / 2:.1f}"
        )
        elements.append(f'<polygon class="diagram-icon" points="{points}" fill="{stroke}" opacity="0.14"/>')
        if index > 0:
            elements.append(
                f'<line class="diagram-icon" x1="{x_left:.1f}" y1="{funnel_top - _FUNNEL_LANE_GAP:.1f}" '
                f'x2="{x_left:.1f}" y2="{funnel_top + funnel_h:.1f}" stroke="{theme.border_color}" stroke-width="1"/>'
            )
        header_lines = header_lines_by_lane[lane]
        header_text_h = len(header_lines) * header_size * LINE_HEIGHT
        header_svg, _ = _text(
            x_left + col_w / 2, top + (header_h - header_text_h) / 2 + header_size * 0.85, header_lines,
            font_size=header_size, weight=700, color=theme.text_color, font_family=theme.font_family, anchor="middle",
        )
        elements.append(header_svg)

        y = funnel_top
        for node in by_lane[lane]:
            label_lines = _wrap(node.label, font_size=label_size, width=text_wrap_w, max_lines=999, bold=True) or ["—"]
            detail_lines = _wrap(node.detail, font_size=detail_size, width=text_wrap_w, max_lines=999)
            text_h = len(label_lines) * label_size * LINE_HEIGHT
            if detail_lines:
                text_h += 4.0 + len(detail_lines) * detail_size * LINE_HEIGHT
            chip_h = max(_FUNNEL_CHIP_MIN_H, text_h + 16.0)
            chip_x = x_left + _FUNNEL_CHIP_PAD_X

            tooltip = node.label.strip()
            if node.detail.strip():
                tooltip = f"{tooltip} — {node.detail.strip()}"
            parts = [f"<title>{escape(tooltip)}</title>"]
            parts.append(
                f'<rect class="diagram-box" x="{chip_x:.1f}" y="{y:.1f}" width="{chip_w:.1f}" height="{chip_h:.1f}" '
                f'rx="8" fill="{stroke}" filter="url(#{_SHADOW_FILTER_ID})"/>'
            )
            text_top = y + chip_h / 2 - text_h / 2
            label_svg, label_h = _text(
                chip_x + chip_w / 2, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
                color="#ffffff", font_family=theme.font_family, anchor="middle",
            )
            parts.append(label_svg)
            if detail_lines:
                detail_svg, _ = _text(
                    chip_x + chip_w / 2, text_top + label_h + 4.0 + detail_size * 0.85, detail_lines,
                    font_size=detail_size, weight=400, color="#ffffff", font_family=theme.font_family, anchor="middle",
                )
                parts.append(detail_svg)
            elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
            y += chip_h + _FUNNEL_CHIP_GAP

    return elements, content_h


_PYRAMID_CAPTION_W = 280.0
_PYRAMID_CAPTION_GAP = 40.0
_PYRAMID_ANNOT_APEX_W = 90.0
_PYRAMID_ANNOT_BASE_W = 420.0
_PYRAMID_ANNOT_LABEL_SIZE = 17.0
_PYRAMID_ANNOT_DETAIL_SIZE = 15.0


def _layout_pyramid_annotated(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """The same narrowing trapezoid stack `_layout_pyramid` draws (apex at
    `nodes[0]`, base at `nodes[-1]`), shifted right to make room for a
    left-hand caption column - each layer's own bold heading + wrapped
    detail, joined to its own layer by a leader arrow pointing at that
    layer's left edge at its own vertical midpoint (linearly interpolated
    between the trapezoid's top and bottom edge widths there) - the real
    presentation-software "annotated pyramid" SmartArt look, visually
    distinct from `_layout_pyramid`'s own label-inside-the-layer style (see
    this kind's own style-rotation comment above). Unlike that style, no
    text is drawn inside a layer at all - exactly like `_layout_layered_
    disks`'s own side-caption convention (see its docstring) - since every
    layer's full explanation already lives in its own, far roomier caption
    column instead of a cramped trapezoid interior."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    caption_x = MARGIN
    caption_w = _PYRAMID_CAPTION_W
    cx = caption_x + caption_w + _PYRAMID_CAPTION_GAP + _PYRAMID_ANNOT_BASE_W / 2
    layer_h = max(_PYRAMID_MIN_LAYER_H, min(110.0, 420.0 / count))
    edge_widths = [
        _PYRAMID_ANNOT_APEX_W + (_PYRAMID_ANNOT_BASE_W - _PYRAMID_ANNOT_APEX_W) * k / count
        for k in range(count + 1)
    ]
    label_size = _scaled_font_size(_PYRAMID_ANNOT_LABEL_SIZE)
    detail_size = _scaled_font_size(_PYRAMID_ANNOT_DETAIL_SIZE)

    elements: list[str] = []
    y = top
    depth = 7.0
    for index, node in enumerate(nodes):
        w_top, w_bottom = edge_widths[index], edge_widths[index + 1]
        _pastel_fill, stroke = _cycling_color(node, theme, index)
        fill = stroke
        points = (
            f"{cx - w_top / 2:.1f},{y:.1f} {cx + w_top / 2:.1f},{y:.1f} "
            f"{cx + w_bottom / 2:.1f},{y + layer_h:.1f} {cx - w_bottom / 2:.1f},{y + layer_h:.1f}"
        )
        shadow_points = (
            f"{cx - w_top / 2 + depth:.1f},{y + depth:.1f} {cx + w_top / 2 + depth:.1f},{y + depth:.1f} "
            f"{cx + w_bottom / 2 + depth:.1f},{y + layer_h + depth:.1f} {cx - w_bottom / 2 + depth:.1f},{y + layer_h + depth:.1f}"
        )
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        parts.append(f'<polygon points="{shadow_points}" fill="{stroke}" opacity="0.35"/>')
        parts.append(
            f'<polygon class="diagram-box" points="{points}" fill="{fill}" stroke="{_shade(stroke, toward_black=0.2)}" stroke-width="2"/>'
        )

        cy = y + layer_h / 2
        left_edge_mid = cx - (w_top + w_bottom) / 4
        label_lines = _wrap(node.label, font_size=label_size, width=caption_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=caption_w, max_lines=999)
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        text_top = cy - text_h / 2
        # class="diagram-icon" (not a real connector): it joins this SAME
        # layer's own trapezoid to this SAME layer's own caption - the same
        # self-referential false-positive app.services.diagram_render_qa's
        # edge-vs-node scan would otherwise raise, already solved this way
        # for `_layout_smart_art_stems`'s stem line and `_layout_layered_
        # disks`'s leader line (see either one's own comment).
        parts.append(
            f'<line class="diagram-icon" x1="{caption_x + caption_w + 6.0:.1f}" y1="{cy:.1f}" '
            f'x2="{left_edge_mid - 8.0:.1f}" y2="{cy:.1f}" stroke="{stroke}" stroke-width="2"/>'
        )
        parts.append(
            f'<polygon points="{left_edge_mid - 8.0:.1f},{cy - 6.0:.1f} {left_edge_mid - 8.0:.1f},{cy + 6.0:.1f} '
            f'{left_edge_mid:.1f},{cy:.1f}" fill="{stroke}"/>'
        )
        label_svg, label_h = _text(
            caption_x, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
            color=theme.text_color, font_family=theme.font_family, anchor="start",
        )
        parts.append(label_svg)
        if detail_lines:
            detail_svg, _ = _text(
                caption_x, text_top + label_h + 6.0 + detail_size * 0.85, detail_lines, font_size=detail_size,
                weight=400, color=theme.muted_color, font_family=theme.font_family, anchor="start",
            )
            parts.append(detail_svg)
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        y += layer_h

    return elements, (y - top)


# Same post-scale reasoning as RING_LABEL_SIZE's own comment: this kind's
# canvas stays a fixed CANVAS_WIDTH regardless of node count (more nodes
# only add rows, never width - see _layout_honeycomb), so the display
# scale is always ~0.757x; 15.0 clears MIN_READABLE_PX
# (app.services.diagram_render_qa) with the same real margin RING_
# LABEL_SIZE does.
_HONEYCOMB_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)


def _layout_honeycomb(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    """A cluster of pointy-top hexagons tessellated in horizontal rows,
    alternate rows offset by half a hexagon's width so they interlock -
    the classic "honeycomb" SmartArt look for a SET of related categories/
    components with no inherent order (as opposed to chevron_process's
    row of arrows, which IS an ordered sequence - see RELATIONSHIP_KINDS'
    own docstring on that distinction). Each cell's own short label is
    centred and shrink-to-fit (_fit_boxed_text) with an optional icon
    badge above it; the full explanation is a Key table row below, the
    same rule every kind in this module already follows. Row width is
    chosen to keep the cluster roughly as wide as it is tall rather than
    either a single long row or a single tall column, for the same
    "reads as one cohesive cluster" reason _layout_matrix picks its own
    `ceil(sqrt(n))` column count.

    Two real, confirmed-in-production bugs this layout used to have, both
    fixed by how `hex_r` is computed below rather than by patching text
    after the fact:

    1. `label_scale` (the editor's "increase text size" control) grows the
    rendered FONT via `_scaled_font_size`, but `hex_r` used to be computed
    without it - bigger font, same cell, meant a SMALLER effective
    character budget per line. A real diagram at `label_scale=1.2`
    confirmed this concretely: "Asteroids" force-broke mid-word
    ("Asteroi"/"ds") even though the identical label rendered as one clean
    line at `label_scale=1.0`. Scaling `hex_r` by the same factor the font
    already uses restores the unscaled case's chars-per-line ratio - the
    cell grows WITH the text instead of the text getting cramped into an
    unchanged cell.

    2. A genuinely long, multi-word label (a "title"-style node
    summarising the whole cluster, not an ordinary short category name)
    can still need more wrapped lines than a cell allows even at the
    smallest font this kind permits - no amount of further font-shrinking
    fixes that; only more room does. The loop below checks every label
    against the WORST-case (floor) font before finalising `hex_r`, and
    grows the radius (uniformly - a honeycomb can't mix cell sizes, so
    this must apply to every cell, not just the long one) just enough to
    fit, bounded by how wide this many columns can ever get on the fixed
    canvas. If a label still can't fit even at the widest cell this column
    count allows, that is a genuine, finite ceiling (this many columns on
    an 880px canvas, at no font smaller than the readability floor, can
    only hold so many characters per line) - not a bug to chase further;
    render-QA reports it honestly rather than this function hiding it
    behind an ellipsis."""
    count = len(nodes)
    if count == 0:
        return [], 0.0
    cols = max(math.ceil(math.sqrt(count * 1.3)), 2)
    scale = _label_scale_ctx.get()
    width_ceiling = (CANVAS_WIDTH - 2 * MARGIN) / (cols * 1.73 + 0.87)
    hex_r = max(min(70.0 * scale, width_ceiling), 46.0 * scale)

    base_font = _scaled_font_size(_HONEYCOMB_LABEL_SIZE)
    min_font = _scaled_font_size(14.5)

    def _needs_more_room(label: str, *, hex_w: float, hex_r: float, has_icon: bool) -> bool:
        """Mirrors `_fit_boxed_text`'s own size-selection loop exactly (same
        starting size, same 0.75 decrement, same "stop as soon as the line
        count fits, or the floor is reached" rule) so this checks the exact
        font size IT will actually settle on, then asks the two independent
        questions that settling point can still fail on:

        1. Does the line count STILL exceed the cell's height budget even
        at the settled size (which, if the floor was reached without ever
        satisfying it, means no amount of shrinking can help - only more
        height can)? If so, `_fit_boxed_text` will ellipsis-truncate it - a
        real "What we'll meet in space" title needing 4 lines in a 3-line
        budget confirmed this, independent of any single word being long.

        2. At that SAME settled size, does the longest single word still
        exceed the cell's character-per-line budget? Checking this at the
        FLOOR font alone is backwards - a smaller font gives MORE chars per
        line, the easiest case, not the worst one. If the line count
        already satisfies `max_lines` at a size well above the floor (the
        common case for an ordinary 2-3 word phrase), `_fit_boxed_text`
        never shrinks further - so a word that doesn't fit at that HIGHER,
        actually-used size can still force-break even though it fits fine
        at the floor. A real 10-category stress case ("Hydroelectric dam
        systems" force-breaking as "Hydroelectri"/"c") confirmed this gap
        in an earlier version of this check that only ever tested the
        floor font and nothing else - and a version that checked only the
        settled word-fit and dropped the line-count question regressed the
        very first bug this function exists to catch. Both checks are
        needed; neither alone is sufficient."""
        usable_w = max(hex_w * 0.8 - 12.0, 10.0)
        usable_h = max(hex_r * (1.05 if has_icon else 1.1) - 12.0, 10.0)
        size = base_font
        while True:
            max_lines = max(int(usable_h // (size * LINE_HEIGHT)), 1)
            full_lines = _wrap(label, font_size=size, width=usable_w, max_lines=1000, bold=True)
            if len(full_lines) <= max_lines or size <= min_font:
                if len(full_lines) > max_lines:
                    return True
                chars_per_line = max(int(usable_w / (size * _BOLD_RATIO)), 6)
                longest_word = max((len(w) for w in label.split()), default=0)
                return longest_word > chars_per_line
            size -= 0.75

    for _attempt in range(8):
        hex_w = hex_r * math.sqrt(3)
        all_fit = True
        for node in nodes:
            has_icon = bool((node.icon or "").strip())
            if _needs_more_room(node.label, hex_w=hex_w, hex_r=hex_r, has_icon=has_icon):
                all_fit = False
                break
        if all_fit or hex_r >= width_ceiling - 0.01:
            break
        hex_r = min(hex_r * 1.08, width_ceiling)

    hex_w = hex_r * math.sqrt(3)
    row_step = hex_r * 1.5
    rows = math.ceil(count / cols)
    cluster_w = cols * hex_w + hex_w / 2
    start_x = (CANVAS_WIDTH - cluster_w) / 2 + hex_w / 2

    elements: list[str] = []
    key_entries: list[tuple[str, str, str]] = []
    palette = _cycling_palette(theme)
    index = 0
    max_cy = top
    for row in range(rows):
        row_offset = (hex_w / 2) if row % 2 == 1 else 0.0
        row_count = min(cols, count - index)
        if row_count <= 0:
            break
        for col in range(row_count):
            node = nodes[index]
            cx = start_x + col * hex_w + row_offset
            cy = top + hex_r + row * row_step
            fill, stroke = palette[index % len(palette)]
            points = " ".join(
                f"{cx + hex_r * math.cos(math.radians(-90 + 60 * i)):.1f},"
                f"{cy + hex_r * math.sin(math.radians(-90 + 60 * i)):.1f}"
                for i in range(6)
            )
            tooltip = node.label.strip()
            if node.detail.strip():
                tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
            parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
            parts.append(f'<polygon class="diagram-box" points="{points}" fill="{fill}" stroke="{stroke}" stroke-width="2"/>')
            icon_svg = _icon_badge(node, cx=cx, cy=cy - hex_r * 0.46, theme=theme, color=stroke)
            label_cy = cy + (hex_r * 0.34 if icon_svg else 0.0)
            if icon_svg:
                parts.append(icon_svg)
            parts.append(
                # min_size pinned close to base_size (never _fit_boxed_text's
                # usual lenient default) - shrinking below ~14.5 here would
                # cross the same readability floor base_size is already
                # sized to clear. The height budget below (1.05*hex_r with
                # an icon, same as before without one) is sized so an
                # ordinary short phrase ("Rotating machinery", "Pipelines
                # near HV lines") gets its real wrapped lines at the full
                # base font instead of hitting the shrink loop and _wrap's
                # ellipsis fallback almost immediately - a confirmed real
                # bug, not just a theoretical one (every label in a real
                # generated honeycomb was truncating at ~10 characters
                # before this). This scales with hex_r itself, not a count
                # of nodes, so it holds at any cluster size; only a
                # genuinely long label (well past what a short category
                # name needs) still reaches the shrink-then-ellipsis path,
                # exactly as intended.
                _fit_boxed_text(
                    cx, label_cy, node.label, width=hex_w * 0.8, height=hex_r * (1.05 if icon_svg else 1.1),
                    color=theme.text_color, theme=theme, base_size=_HONEYCOMB_LABEL_SIZE, min_size=14.5,
                )
            )
            elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
            key_entries.append((str(index + 1), node.label, node.detail))
            max_cy = max(max_cy, cy + hex_r)
            index += 1

    key_gap = 28.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=max_cy + key_gap, width=CANVAS_WIDTH - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, (max_cy + key_gap + key_h - top)


# Same reasoning as _HONEYCOMB_LABEL_SIZE above, but this kind's canvas DOES
# grow wider with more pieces (a horizontal row, like chevron_process) - see
# max_nodes_for's own puzzle_pieces case for the node-count cap that keeps
# that growth from ever crossing the readability floor at this base size.
_PUZZLE_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
_PUZZLE_MIN_SIZE = 130.0
_PUZZLE_TAB_R = 16.0


def _layout_puzzle_pieces(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A horizontal row of square puzzle pieces, each interlocking with
    its neighbour via a circular tab (bulging right, into the next piece)
    and a matching notch (cut into the left edge, where the previous
    piece's tab fits) - the classic "components of one whole/strategy"
    SmartArt look. The first piece's left edge and the last piece's right
    edge stay flat (no tab/notch), the same "first/last edge stays plain"
    convention _layout_chevron_process already uses for its own strip.
    Canvas grows wider to fit more pieces rather than wrapping, same as
    chevron_process/timeline/staircase_process."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0
    # Diagram-correctness/visual-quality audit: a real, confirmed bug - the
    # piece's fixed 130px square never grew for a longer single WORD (not
    # just a longer label), so an entirely ordinary word that merely
    # exceeds this module's own force-break threshold at the font-shrink
    # floor ("Strategy", "Technology") rendered split mid-syllable across
    # two lines ("Strate"/"gy", "Techno"/"logy") - `_wrap`'s own mid-word
    # break exists as a last-resort safeguard for a genuinely unbreakable
    # long token (a URL, an identifier), never meant to fire on a plain
    # short dictionary word. Growing the square (the same "canvas grows to
    # fit its own content" convention chevron_process/staircase_process
    # already use) to comfortably hold the longest single word at the
    # label's own minimum readable size fixes this at the root rather than
    # letting `_fit_boxed_text` fall through to its mid-word fallback.
    # `_fit_boxed_text` only ever shrinks the font BELOW its base size when
    # the word-wrapped line count at the CURRENT size still exceeds the
    # box's own line budget - a force-broken single word that already
    # fits within that many lines (2, here) satisfies the budget at the
    # very first (largest, un-shrunk) size it tries, so the font never
    # actually shrinks down to `min_size` at all. The box must therefore
    # be wide enough for the longest word at the label's base size, not
    # its shrink floor, or this same bug just reappears at a different
    # word length.
    longest_word = max((w for n in nodes for w in n.label.split()), key=len, default="")
    base_font_px = _scaled_font_size(_PUZZLE_LABEL_SIZE)
    # +1 character of slack: `_wrap`'s own `chars_per_line` floors its
    # division, so a word landing exactly on the computed budget can still
    # be one character over the TRUE (unfloored) width available.
    needed_w = (len(longest_word) + 1) * base_font_px * _BOLD_RATIO + 12.0 + 2 * _PUZZLE_TAB_R + 16.0
    size = min(max(_PUZZLE_MIN_SIZE, needed_w), 260.0)
    total_w = count * size
    canvas_w = max(CANVAS_WIDTH, total_w + 2 * MARGIN)
    start_x = (canvas_w - total_w) / 2
    y = top
    tab_r = _PUZZLE_TAB_R
    mid = size / 2

    elements: list[str] = []
    key_entries: list[tuple[str, str, str]] = []
    palette = _cycling_palette(theme)
    for index, node in enumerate(nodes):
        x = start_x + index * size
        fill, stroke = palette[index % len(palette)]
        has_right_tab = index < count - 1
        has_left_notch = index > 0
        d = [f"M{x:.1f},{y:.1f}", f"L{x + size:.1f},{y:.1f}"]
        if has_right_tab:
            d.append(f"L{x + size:.1f},{y + mid - tab_r:.1f}")
            d.append(f"A{tab_r:.1f},{tab_r:.1f} 0 0 1 {x + size:.1f},{y + mid + tab_r:.1f}")
        d.append(f"L{x + size:.1f},{y + size:.1f}")
        d.append(f"L{x:.1f},{y + size:.1f}")
        if has_left_notch:
            d.append(f"L{x:.1f},{y + mid + tab_r:.1f}")
            d.append(f"A{tab_r:.1f},{tab_r:.1f} 0 0 1 {x:.1f},{y + mid - tab_r:.1f}")
        d.append("Z")
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        parts.append(f'<path class="diagram-box" d="{" ".join(d)}" fill="{fill}" stroke="{stroke}" stroke-width="2"/>')
        icon_svg = _icon_badge(node, cx=x + mid, cy=y + mid - 28.0, theme=theme, color=stroke)
        label_cy = y + mid + (14.0 if icon_svg else 0.0)
        if icon_svg:
            parts.append(icon_svg)
        parts.append(
            _fit_boxed_text(
                x + mid, label_cy, node.label, width=size - 2 * tab_r - 16.0, height=size * (0.45 if icon_svg else 0.75),
                color=theme.text_color, theme=theme, base_size=_PUZZLE_LABEL_SIZE, min_size=14.5,
            )
        )
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        key_entries.append((str(index + 1), node.label, node.detail))

    bottom = y + size
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, canvas_w, (bottom + key_gap + key_h - top)


_GEAR_RADIUS = 58.0
_GEAR_TEETH = 10
_GEAR_GAP = 46.0
# Same readability-floor reasoning as _HONEYCOMB_LABEL_SIZE/_PUZZLE_LABEL_SIZE
# above - this kind's canvas also grows wider with more gears (a single
# row, like puzzle_pieces/chevron_process); see max_nodes_for's own
# gears_process case for the node-count cap that keeps that growth from
# ever crossing MIN_READABLE_PX at this base size.
_GEAR_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)


def _gear_points(cx: float, cy: float, r: float, *, teeth: int = _GEAR_TEETH) -> str:
    """A simple cogwheel outline: `teeth` alternating outer/inner radius
    points - the same geometry `_icon_gear` draws as a small badge glyph,
    scaled up and drawn as a real filled/stroked node shape here instead
    of a decorative icon."""
    inner_r = r * 0.78
    n = teeth * 2
    points = []
    for i in range(n):
        angle = 2 * math.pi * i / n
        radius = r if i % 2 == 0 else inner_r
        points.append(f"{cx + radius * math.cos(angle):.1f},{cy + radius * math.sin(angle):.1f}")
    return " ".join(points)


def _layout_gears_process(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A horizontal row of cogwheel shapes, each with a numbered hub and
    its label below - the reference infographic template's own "gears"
    SmartArt look for a short mechanism/process whose steps genuinely
    work together as one system (as opposed to chevron_process's arrow
    strip, which is for an ordinary linear sequence with no "these parts
    mesh together" framing). Evenly spaced with a real gap (never
    overlapping - unlike honeycomb's hexagons, two gears don't need to
    touch to read as "this mechanism," and a real tooth-mesh render would
    need exactly-matching tooth phase between neighbours, not worth the
    complexity for a decorative diagram). Canvas grows wider to fit more
    gears, same convention as chevron_process/timeline."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0
    r = _GEAR_RADIUS
    slot_w = 2 * r + _GEAR_GAP
    total_w = count * slot_w - _GEAR_GAP
    canvas_w = max(CANVAS_WIDTH, total_w + 2 * MARGIN)
    start_x = (canvas_w - total_w) / 2 + r
    cy = top + r

    elements: list[str] = []
    key_entries: list[tuple[str, str, str]] = []
    for index, node in enumerate(nodes):
        cx = start_x + index * slot_w
        fill, stroke = _cycling_color_bold(node, theme, index)
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        parts.append(
            f'<polygon class="diagram-box" points="{_gear_points(cx, cy, r)}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )
        hub_r = r * 0.46
        parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{hub_r:.1f}" fill="{theme.page_background}" stroke="{stroke}" stroke-width="2"/>')
        parts.append(
            f'<text x="{cx:.1f}" y="{cy + 6.5:.1f}" font-size="18" font-weight="700" '
            f'fill="{stroke}" text-anchor="middle" font-family="{escape(theme.font_family)}">{index + 1}</text>'
        )
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        elements.append(
            _fit_boxed_text(
                cx, cy + r + 34.0, node.label, width=slot_w - 14.0, height=60.0,
                color=theme.text_color, theme=theme, base_size=_GEAR_LABEL_SIZE, min_size=14.5,
            )
        )
        key_entries.append((str(index + 1), node.label, node.detail))

    bottom = cy + r + 64.0
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, canvas_w, (bottom + key_gap + key_h - top)


_MATRIX_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
_MATRIX_CELL_H = 150.0


def _layout_matrix(spec: DiagramSpec, *, theme: TemplateTheme, top: float) -> tuple[list[str], float]:
    """A quadrant/classification grid - one cell per node, reading order
    (row-major: top-left, top-right, ..., same order as `nodes`). Exactly
    4 labelled nodes PLUS at least one of the `matrix_x_*`/`matrix_y_*`
    fields set draws the classic 2-axis quadrant cross (axis titles,
    endpoint labels, a dividing "+") - a SWOT-style grid is just this with
    no axis fields set at all, which renders as a plain 2x2 grid instead
    (see DiagramSpec's own field docstrings - opt-in, never inferred). Any
    other node count (a 3x3 priority grid, a simple classification list)
    renders as a plain `ceil(sqrt(n))`-column grid, no axis cross. A cell's
    own short label is shrink-to-fit centred (_fit_boxed_text); the full
    explanation is a Key table row below, same rule as every kind above."""
    nodes = spec.nodes
    count = len(nodes)
    if count == 0:
        return [], 0.0
    cols = max(math.ceil(math.sqrt(count)), 1)
    rows = math.ceil(count / cols)
    draw_axis_cross = count == 4 and any(
        s.strip() for s in (
            spec.matrix_x_label, spec.matrix_y_label,
            spec.matrix_x_low, spec.matrix_x_high, spec.matrix_y_low, spec.matrix_y_high,
        )
    )
    axis_margin = 52.0 if draw_axis_cross else 0.0
    grid_left = MARGIN + axis_margin
    # A real, confirmed bug: reserving the y-axis label's gutter ONLY on
    # the left (subtracting axis_margin just once here) left the grid's
    # own right edge flush with the canvas margin while its left edge sat
    # inset by axis_margin - the grid itself (the dominant visual element)
    # read as shifted right of centre, even though "axis label + grid"
    # together technically filled the margin-to-margin width. Reserving a
    # MATCHING empty gutter on the right (subtracting axis_margin twice)
    # keeps the grid itself truly centred on the canvas, same as its own
    # title above it.
    grid_w = CANVAS_WIDTH - 2 * MARGIN - 2 * axis_margin
    cell_w = grid_w / cols
    grid_top = top

    elements: list[str] = []
    key_entries: list[tuple[str, str, str]] = []
    for index, node in enumerate(nodes):
        r, c = divmod(index, cols)
        x = grid_left + c * cell_w
        y = grid_top + r * _MATRIX_CELL_H
        fill, stroke = _cycling_color_bold(node, theme, index)
        label_color, _detail_color = _readable_text_colors(fill, theme)
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        parts.append(
            f'<rect class="diagram-box" x="{x + 4:.1f}" y="{y + 4:.1f}" '
            f'width="{cell_w - 8:.1f}" height="{_MATRIX_CELL_H - 8:.1f}" rx="10" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )
        parts.append(
            _fit_boxed_text(
                x + cell_w / 2, y + _MATRIX_CELL_H / 2, node.label,
                width=cell_w - 32.0, height=_MATRIX_CELL_H - 32.0,
                color=label_color, theme=theme, base_size=_MATRIX_LABEL_SIZE, min_size=10.0,
            )
        )
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        key_entries.append((str(index + 1), node.label, node.detail))

    grid_bottom = grid_top + rows * _MATRIX_CELL_H
    axis_label_h = 0.0
    if draw_axis_cross:
        mid_x = grid_left + grid_w / 2
        mid_y = grid_top + (grid_bottom - grid_top) / 2
        elements.append(
            f'<line x1="{mid_x:.1f}" y1="{grid_top:.1f}" x2="{mid_x:.1f}" y2="{grid_bottom:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="2"/>'
        )
        elements.append(
            f'<line x1="{grid_left:.1f}" y1="{mid_y:.1f}" x2="{grid_left + grid_w:.1f}" y2="{mid_y:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="2"/>'
        )
        if spec.matrix_x_low.strip():
            elements.append(_centered_text(
                grid_left + 10, grid_bottom + 16, spec.matrix_x_low,
                color=theme.muted_color, theme=theme, size=11.0, weight=500,
            ))
        if spec.matrix_x_high.strip():
            elements.append(_centered_text(
                grid_left + grid_w - 10, grid_bottom + 16, spec.matrix_x_high,
                color=theme.muted_color, theme=theme, size=11.0, weight=500,
            ))
        if spec.matrix_x_label.strip():
            elements.append(_centered_text(
                mid_x, grid_bottom + 36, spec.matrix_x_label,
                color=theme.text_color, theme=theme, size=13.0, weight=700,
            ))
            axis_label_h = 48.0
        elif spec.matrix_x_low.strip() or spec.matrix_x_high.strip():
            axis_label_h = 24.0
        if spec.matrix_y_label.strip():
            elements.append(
                f'<text x="{(grid_left - 34):.1f}" y="{mid_y:.1f}" font-size="13" font-weight="700" '
                f'fill="{theme.text_color}" text-anchor="middle" font-family="{escape(theme.font_family)}" '
                f'transform="rotate(-90 {(grid_left - 34):.1f} {mid_y:.1f})">{escape(spec.matrix_y_label)}</text>'
            )
        if spec.matrix_y_low.strip():
            elements.append(_centered_text(
                grid_left - 34, grid_bottom - 6, spec.matrix_y_low,
                color=theme.muted_color, theme=theme, size=11.0, weight=500,
            ))
        if spec.matrix_y_high.strip():
            elements.append(_centered_text(
                grid_left - 34, grid_top + 6, spec.matrix_y_high,
                color=theme.muted_color, theme=theme, size=11.0, weight=500,
            ))

    key_gap = 28.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=grid_bottom + axis_label_h + key_gap, width=CANVAS_WIDTH - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, (grid_bottom + axis_label_h + key_gap + key_h - top)


def _layout_radial_mindmap(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A central topic with branching sub-ideas radiating outward, each
    branch connected to the centre by a visible curved line - what makes
    this genuinely different from the concept wheel (_layout_concept_wheel,
    kind concept_map/conceptual): a wheel deliberately draws NO connecting
    lines at all ("parts/properties of X", shown by proximity/colour only -
    see its own docstring); a mind map's whole point IS the visible
    branching structure, so every branch is connected to the centre by a
    real line. Two levels deep in this first pass: the centre (the node
    with `level == 0`, or `nodes[0]`) and its direct branches (every other
    node) - a branch's own further `edges` to a child node are deliberately
    not drawn as a third ring here (documented simplification, not silently
    dropped); that child node still appears, as a flat spoke off the
    centre, so no content is ever lost, just not yet nested visually.
    Canvas grows to fit (like _layout_cycle/_layout_concept_wheel) rather
    than capping branch spacing, so a dense mind map never crowds."""
    if not nodes:
        return [], CANVAS_WIDTH, 0.0
    center = next((n for n in nodes if n.level == 0), nodes[0])
    branches = [n for n in nodes if n is not center]
    branch_count = len(branches)

    def _has_icon(node: DiagramNode) -> bool:
        return bool(_ICON_DRAWERS.get(node.icon.strip().lower().replace(" ", "_").replace("-", "_")))

    # +22 min_radius when an icon is set - the same reasoning the comment
    # just below already gives for min_radius=75 over a smaller value:
    # `_circle_node_size`'s own wrap-width budget scales with min_radius,
    # so reserving the icon's real headroom here (rather than letting
    # `_circle_node` squeeze one into whatever radius the label alone
    # produced) keeps a label-plus-icon node from reading cramped.
    center_sizing = _circle_node_size(
        center.label, min_radius=70.0 + (22.0 if _has_icon(center) else 0.0), font_size=RING_LABEL_SIZE
    )
    # min_radius=75 (not a smaller, visually-"branch-sized" value) is
    # deliberate: _circle_node_size's own wrap-width budget scales with
    # min_radius, so a too-small one forces a long label into very few,
    # very wide lines, actually growing the circle MUCH larger than a
    # wider starting budget does - confirmed empirically (the same label
    # measured 121.8px at min_radius=50 but only 87.4px at min_radius=75,
    # wrapping into one more, better-balanced line instead of a few
    # overly-wide ones).
    branch_sizings = [
        _circle_node_size(b.label, min_radius=75.0 + (22.0 if _has_icon(b) else 0.0), font_size=13.5)
        for b in branches
    ]
    max_branch_r = max((r for _, r in branch_sizings), default=0.0)

    # Same chord-length "keep neighbours from touching" math
    # _layout_ring_process/_layout_concept_wheel already use for their own
    # evenly-spaced circles (see _layout_ring_process's own comment on the
    # exact bug this avoids) - a fixed `branch_count * 34.0` heuristic
    # doesn't account for a branch label long enough to grow its circle
    # well past `min_radius`, which a real 6-branch/long-label mind map
    # confirmed: adjacent branch circles overlapped at that fixed spacing.
    # The extra sqrt(2) factor is for a second, DIFFERENT real bug the
    # chord formula alone doesn't cover: render_qa's own node_overlap check
    # compares each node's axis-aligned bounding SQUARE, not true circle-
    # to-circle distance (see diagram_render_qa._node_shapes's own
    # docstring on this exact gap) - at exactly 4 branches (90 degrees
    # apart, starting from the top), two adjacent branch circles sit at a
    # relative angle that makes their bounding squares touch even though
    # the circles themselves clear each other with room to spare (a real,
    # measured case: true centre distance 334.5 vs a radius sum of 238.1 -
    # comfortably clear - while the bounding squares still overlapped).
    # sqrt(2) is the worst-case ratio between the two measures (exactly at
    # 90 degrees of separation - every other branch count needs less
    # extra room, so this one factor covers all of them safely).
    # The bounding-box-vs-true-circle-distance gap this margin exists to
    # cover is NOT a flat sqrt(2) at every branch count - it is a function
    # of the angle between adjacent branches, exact formula below, and
    # sqrt(2) is only its value at EXACTLY 90 degrees (4 branches) - the
    # genuine worst case, confirmed by checking every branch count from 2
    # to 12: the ratio strictly decreases on both sides of 4 (1.0 at 2,
    # 1.1547 at 3, 1.4142 at 4, 1.2361 at 5, 1.1547 at 6, ... -> 1.0 as
    # branch_count grows). Using the flat worst-case value for every count
    # (a real, confirmed bug: it pushed a 5-branch mind map's canvas wide
    # enough that its 15px label text scaled down to 10.7px once shown at
    # the page's own content width, below the 11px readability floor, even
    # though 5 branches never needed anywhere near that much margin) wastes
    # real canvas width exactly where it's least needed; this exact,
    # per-count value keeps the SAME protection at 4 branches (bit-for-bit
    # the same sqrt(2) margin, so the original overlap bug stays fixed)
    # while giving every other count only the margin it actually needs.
    half_angle = math.pi / branch_count if branch_count >= 2 else 0.0
    dx, dy = 1 - math.cos(2 * half_angle), -math.sin(2 * half_angle)
    chebyshev = max(abs(dx), abs(dy))
    bbox_safety_ratio = math.hypot(dx, dy) / chebyshev if chebyshev > 1e-9 else 1.0
    neighbour_clearance_radius = (
        (2 * max_branch_r + 24.0) / (2 * math.sin(math.pi / branch_count)) * bbox_safety_ratio
        if branch_count >= 2 else 0.0
    )
    r1 = max(150.0, neighbour_clearance_radius, center_sizing[1] + max_branch_r + 30.0)
    cx = max(CANVAS_WIDTH / 2, r1 + max_branch_r + MARGIN)
    canvas_w = 2 * cx
    cy = top + r1 + max(center_sizing[1], max_branch_r) + 40.0

    elements = [_arrow_marker("diagram-arrow", theme.accent_color)]
    center_svg, center_r = _circle_node(
        center.label, cx=cx, cy=cy, theme=theme, number="", fill=theme.accent_soft,
        stroke=theme.accent_color, min_radius=70.0, font_size=RING_LABEL_SIZE,
        detail=center.detail, sizing=center_sizing, icon=center.icon,
    )
    elements.append(center_svg)
    key_entries: list[tuple[str, str, str]] = [("", center.label, center.detail)]

    for index, branch in enumerate(branches):
        angle = (2 * math.pi * index / max(branch_count, 1)) - math.pi / 2
        ux, uy = math.cos(angle), math.sin(angle)
        bx, by = cx + r1 * ux, cy + r1 * uy
        fill, stroke = _cycling_color_bold(branch, theme, index)
        branch_svg, branch_r = _circle_node(
            branch.label, cx=bx, cy=by, theme=theme, number="", fill=fill, stroke=stroke,
            min_radius=75.0, font_size=13.5, detail=branch.detail, sizing=branch_sizings[index],
            icon=branch.icon,
        )
        start = (cx + center_r * ux, cy + center_r * uy)
        end = (bx - branch_r * ux, by - branch_r * uy)
        elements.append(_curved_connector(start[0], start[1], end[0], end[1], cx=cx, cy=cy, theme=theme))
        elements.append(branch_svg)
        key_entries.append((str(index + 1), branch.label, branch.detail))

    bottom = cy + r1 + max_branch_r + 40.0
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, canvas_w, (bottom + key_gap + key_h - top)


_VENN_SET_COLORS = [
    ("#bfdbfe", "#1d4ed8", 0.55),  # blue
    ("#fde68a", "#b45309", 0.55),  # amber
    ("#bbf7d0", "#16a34a", 0.55),  # green
    ("#e9d5ff", "#7e22ce", 0.55),  # purple - the 4-circle "flower" layout's 4th set
]
_VENN_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
_VENN_RADIUS = 150.0


def _layout_venn(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    """2, 3 or 4 overlapping circles (DiagramSpec.is_usable() rejects any
    other count for this kind - Venn geometry only reads cleanly up to 4
    sets). Each circle gets only its own short set name, pulled toward its
    own non-overlapping outer edge - never the WHY (what's unique to a set,
    or what two sets share): a lens-shaped overlap region has no reliable
    room to wrap real sentences into (unlike a rectangle or even a wedge),
    so - the same rule every other kind in this module already follows for
    its own full explanation - the Key table below carries it instead: one
    row per set (`node.detail` - what's unique to it) plus one row per edge
    whose both ends are real node ids and whose `label` is set (what the
    two sets share).

    4 sets (a real, confirmed distinct-design request - a specific
    reference image of exactly this look) draw a symmetric four-petal
    "flower": NW/NE/SW/SE circles all close enough together to overlap
    their immediate neighbours generously near a shared centre, unlike the
    strict pairwise/triple-overlap geometry a textbook 4-set Venn would
    need (which requires ellipses, not circles, to show all 16 regions
    correctly) - this kind has never claimed to be a logically complete
    Venn diagram at 3 sets either (see the Key table's own role above);
    4 sets extends that same "overlap reads as relatedness, the Key table
    carries the actual logic" approach one set further, not a sudden jump
    to formal set-theory correctness."""
    count = len(nodes)
    if count < 2:
        return [], 0.0
    r = _VENN_RADIUS
    cx = CANVAS_WIDTH / 2
    if count == 2:
        cy = top + r
        centers = [(cx - r * 0.55, cy), (cx + r * 0.55, cy)]
        bottom = cy + r
    elif count == 3:
        cy = top + r * 1.52
        centers = [
            (cx, cy - r * 0.52),
            (cx - r * 0.45, cy + r * 0.26),
            (cx + r * 0.45, cy + r * 0.26),
        ]
        bottom = cy + r * 1.26
    else:
        # `offset` (not `r`, which would make adjacent circles coincide)
        # is tuned so every pair of ADJACENT circles overlaps generously,
        # matching the reference's dense shared centre - and chosen so
        # this falls back to the same "topmost circle's own top edge lands
        # exactly at `top`" placement rule the 2/3-circle cases above
        # already use.
        offset = r * 0.6
        cy = top + r + offset
        centers = [
            (cx - offset, cy - offset),
            (cx + offset, cy - offset),
            (cx - offset, cy + offset),
            (cx + offset, cy + offset),
        ]
        bottom = cy + offset + r

    elements: list[str] = []
    key_entries: list[tuple[str, str, str]] = []
    for node, (nx, ny) in zip(nodes, centers):
        index = len(key_entries)
        fill, stroke, opacity = _VENN_SET_COLORS[index % len(_VENN_SET_COLORS)]
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        title = f"<title>{escape(tooltip)}</title>" if tooltip else ""
        elements.append(
            f'<g class="diagram-node" tabindex="0" role="group">{title}'
            f'<circle class="diagram-box" cx="{nx:.1f}" cy="{ny:.1f}" r="{r:.1f}" '
            f'fill="{fill}" fill-opacity="{opacity}" stroke="{stroke}" stroke-width="2.5"/></g>'
        )
        key_entries.append((str(index + 1), node.label, node.detail))

    # Labels drawn AFTER every circle (so none sits under a later circle's
    # own semi-transparent fill), pulled from each circle's own centre
    # toward its outer edge, away from the shared hub point - exactly where
    # a 3-circle Venn's triple-overlap region sits, which text must avoid.
    hub = (
        sum(c[0] for c in centers) / len(centers),
        sum(c[1] for c in centers) / len(centers),
    )
    for node, (nx, ny) in zip(nodes, centers):
        dx, dy = nx - hub[0], ny - hub[1]
        dist = math.hypot(dx, dy)
        ux, uy = (dx / dist, dy / dist) if dist > 1e-6 else (0.0, -1.0)
        label_x, label_y = nx + ux * r * 0.45, ny + uy * r * 0.45
        elements.append(
            _fit_boxed_text(
                label_x, label_y, node.label, width=r * 0.85, height=r * 0.6,
                color=theme.text_color, theme=theme, base_size=_VENN_LABEL_SIZE, min_size=10.0,
            )
        )

    by_id = {n.id: n.label for n in nodes if n.id}
    for edge in edges:
        if edge.source in by_id and edge.target in by_id and edge.label.strip():
            key_entries.append(("", f"{by_id[edge.source]} ∩ {by_id[edge.target]}", edge.label))

    key_gap = 20.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=bottom + key_gap, width=CANVAS_WIDTH - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, (bottom + key_gap + key_h - top)


CHEVRON_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
_CHEVRON_H = 90.0
_CHEVRON_NOTCH = 22.0
_CHEVRON_GAP = 14.0
_CHEVRON_MIN_W = 150.0


def _layout_chevron_process(nodes: list[DiagramNode], *, theme: TemplateTheme, top: float) -> tuple[list[str], float, float]:
    """A horizontal row of arrow-shaped "chevron" steps pointing right -
    the classic PowerPoint SmartArt process strip, visually distinct from
    the vertical oval/rectangle/diamond column _layout_standard_flowchart
    draws - best for a SHORT linear sequence shown as a strip (a product-
    launch phase strip, a short onboarding flow) rather than a long
    procedure with decisions, which the standard flowchart already covers.
    Every chevron is drawn the SAME width (the widest one actually needs -
    sized up front, never truncated), matching the classic uniform-chevron
    look; a gap (not an overlapping/nested notch) separates consecutive
    chevrons, so their own bounding boxes never register as a false
    node_overlap. Only the short label lives inside a chevron - the full
    explanation is a Key table row below, the same rule every kind in this
    module already follows. Canvas grows wider to fit more steps (like the
    ring/wheel) rather than wrapping to a second row."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0
    # _CHEVRON_H is fixed (every chevron is the same height), so sizing
    # chevron_w from the WIDEST wrapped line alone isn't enough - a real,
    # confirmed bug: a very long label wrapped at a narrow budget breaks
    # into many short, narrow lines (a small `longest`, so a narrow
    # chevron_w), but those many lines then don't fit the fixed height,
    # silently truncating with "…" inside _fit_boxed_text's own shrink-
    # then-truncate fallback at draw time - the box was sized to the wrong
    # dimension. Widening the wrap budget (same technique
    # _circle_node_size already uses) until the line count actually fits
    # the available height is what makes this never truncate.
    max_fit_lines = max(int((_CHEVRON_H * 0.7) // (CHEVRON_LABEL_SIZE * LINE_HEIGHT)), 1)
    chevron_w = _CHEVRON_MIN_W
    for node in nodes:
        label = node.label.strip() or "—"
        width_budget = _CHEVRON_MIN_W - 40.0
        # No longest-word floor needed here (unlike _layout_chevron_diagonal):
        # this sizing loop only decides the BOX width - the label is actually
        # drawn via `_fit_boxed_text` below, which already has its own
        # correct "never accept a mid-word break until min_size is reached"
        # safeguard (see its own docstring/word_forced check), so a narrow
        # box here just means a smaller (not broken) drawn font, never a
        # genuinely broken word.
        lines = _wrap(label, font_size=CHEVRON_LABEL_SIZE, width=width_budget, max_lines=999, bold=True)
        while len(lines) > max_fit_lines and width_budget < 2000.0:
            width_budget += 60.0
            lines = _wrap(label, font_size=CHEVRON_LABEL_SIZE, width=width_budget, max_lines=999, bold=True)
        longest = max((len(line) for line in lines), default=0)
        chevron_w = max(chevron_w, longest * CHEVRON_LABEL_SIZE * _BOLD_RATIO + 60.0)

    total_w = count * chevron_w + (count - 1) * _CHEVRON_GAP
    canvas_w = max(CANVAS_WIDTH, total_w + 2 * MARGIN)
    start_x = (canvas_w - total_w) / 2
    # An icon badge floats ABOVE each chevron (the reference "icon strip"
    # look) only when at least one node actually set a recognised `icon` -
    # a diagram with no icons at all keeps today's exact layout (no wasted
    # top margin), same "additive, never a forced look" contract every
    # other icon_badge caller in this module follows.
    normalize = lambda value: value.strip().lower().replace(" ", "_").replace("-", "_")  # noqa: E731
    has_any_icon = any(_ICON_DRAWERS.get(normalize(n.icon)) for n in nodes)
    icon_offset = 2 * _ICON_BADGE_RADIUS + 18.0 if has_any_icon else 0.0
    y = top + icon_offset

    elements: list[str] = []
    key_entries: list[tuple[str, str, str]] = []
    for index, node in enumerate(nodes):
        x = start_x + index * (chevron_w + _CHEVRON_GAP)
        fill, stroke = _cycling_color_bold(node, theme, index)
        label_color, _detail_color = _readable_text_colors(fill, theme)
        nd = _CHEVRON_NOTCH if index > 0 else 0.0  # the first chevron's left edge stays flat
        points = (
            f"{x:.1f},{y:.1f} {x + chevron_w - _CHEVRON_NOTCH:.1f},{y:.1f} "
            f"{x + chevron_w:.1f},{y + _CHEVRON_H / 2:.1f} "
            f"{x + chevron_w - _CHEVRON_NOTCH:.1f},{y + _CHEVRON_H:.1f} {x:.1f},{y + _CHEVRON_H:.1f} "
            f"{x + nd:.1f},{y + _CHEVRON_H / 2:.1f}"
        )
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        if has_any_icon:
            parts.append(
                _icon_badge(
                    node, cx=x + (chevron_w - _CHEVRON_NOTCH) / 2, cy=y - icon_offset / 2,
                    theme=theme, color=stroke,
                )
            )
        parts.append(f'<polygon class="diagram-box" points="{points}" fill="{fill}" stroke="{stroke}" stroke-width="2"/>')
        parts.append(
            _fit_boxed_text(
                x + chevron_w / 2, y + _CHEVRON_H / 2, node.label,
                width=chevron_w - _CHEVRON_NOTCH - 20.0, height=_CHEVRON_H * 0.7,
                color=label_color, theme=theme, base_size=CHEVRON_LABEL_SIZE, min_size=10.0,
            )
        )
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        key_entries.append((str(index + 1), node.label, node.detail))

    bottom = y + _CHEVRON_H
    key_gap = 30.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, canvas_w, (bottom + key_gap + key_h - top)


# --- chevron_process: a second visual style, "diagonal" --------------------
#
# Diagram-variety fix (same client complaint the flow_chart/smart_art/
# layered_diagram/staircase_process style rotations above already
# address): a chevron_process always drew as `_layout_chevron_process`'s
# own notched-arrow strip. `_render_diagram_svg`'s own dispatch now also
# offers `_layout_chevron_diagonal` - a row of diagonal colour bands, each
# with its label inside and an icon badge straddling its bottom edge -
# picked deterministically per diagram (see `_chevron_process_style`).
def _chevron_process_style(spec_key: str) -> str:
    """"notched" (the original `_layout_chevron_process`) or "diagonal"
    (`_layout_chevron_diagonal`) for a chevron_process - deterministic (a
    sha256 digest of the diagram's own title + node labels, never Python's
    randomized `hash()`)."""
    digest = hashlib.sha256(spec_key.encode("utf-8")).digest()
    return "diagonal" if digest[0] % 2 == 0 else "notched"


_CHEVRON_DIAG_W = 130.0
_CHEVRON_DIAG_H = 340.0
_CHEVRON_DIAG_SLANT = 70.0
_CHEVRON_DIAG_GAP = 10.0
_CHEVRON_DIAG_LABEL_SIZE = 17.0
_CHEVRON_DIAG_BADGE_R = 34.0
_CHEVRON_DIAG_BADGE_COLOR = "#111827"


def _layout_chevron_diagonal(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float, float]:
    """A row of diagonal colour bands (parallelograms, all slanted the same
    direction), each with its own bold white label inside and a dark icon
    badge straddling its bottom edge - the real presentation-software
    "diagonal process strip" SmartArt look, visually distinct from
    `_layout_chevron_process`'s own notched-arrow strip (see this kind's
    own style-rotation comment above).

    Consecutive bands are separated by `_CHEVRON_DIAG_GAP` along x -
    without it, two slanted parallelograms' own AXIS-ALIGNED bounding boxes
    overlap even when the actual shapes just touch edge-to-edge (the slant
    itself widens each band's bbox well past its own visible right edge),
    which would register as a false `node_overlap` - the same reasoning
    `_layout_chevron_process`'s own `_CHEVRON_GAP` already documents for
    its notch, applied here to a slant instead."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0

    w, h, slant = _CHEVRON_DIAG_W, _CHEVRON_DIAG_H, _CHEVRON_DIAG_SLANT
    label_size = _scaled_font_size(_CHEVRON_DIAG_LABEL_SIZE)
    max_fit_lines = max(int((h * 0.6) // (label_size * LINE_HEIGHT)), 1)
    for node in nodes:
        label = node.label.strip() or "—"
        width_budget = w - 24.0
        # Real, confirmed bug (same class `_layout_timeline`'s own
        # docstring already fixed for its cards): measuring at the small
        # fixed default width first force-broke any word too long to fit
        # it on its own line ("Map attributes" -> "Map" / "attribute" /
        # "s", "Deactivate on exit" -> ".../"Deactivat" / "e"/...) - and
        # the resulting line count then satisfied `max_fit_lines` without
        # `width_budget` ever growing to fit the word, since the broken
        # FRAGMENT read as short enough on its own. Flooring the budget at
        # the label's own longest WORD's real rendered width FIRST, before
        # the first wrap call, guarantees no word is ever forced apart.
        longest_word = max((len(word) for word in label.split()), default=0)
        width_budget = max(width_budget, longest_word * label_size * _BOLD_RATIO + 6.0)
        lines = _wrap(label, font_size=label_size, width=width_budget, max_lines=999, bold=True)
        while len(lines) > max_fit_lines and width_budget < 2000.0:
            width_budget += 40.0
            lines = _wrap(label, font_size=label_size, width=width_budget, max_lines=999, bold=True)
        longest = max((len(line) for line in lines), default=0)
        w = max(w, longest * label_size * _BOLD_RATIO + 24.0)

    total_w = count * w + (count - 1) * _CHEVRON_DIAG_GAP
    canvas_w = max(CANVAS_WIDTH, total_w + slant + 2 * MARGIN)
    start_x = (canvas_w - total_w - slant) / 2
    y = top

    elements: list[str] = []
    for index, node in enumerate(nodes):
        x = start_x + index * (w + _CHEVRON_DIAG_GAP)
        _pastel_fill, stroke = _cycling_color(node, theme, index)
        points = f"{x:.1f},{y:.1f} {x + w:.1f},{y:.1f} {x + w + slant:.1f},{y + h:.1f} {x + slant:.1f},{y + h:.1f}"
        label_lines = _wrap(node.label, font_size=label_size, width=w - 24.0, max_lines=999, bold=True) or ["—"]
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        parts.append(f'<polygon class="diagram-box" points="{points}" fill="{stroke}" stroke="{stroke}" stroke-width="1.5"/>')
        mid_x = x + w / 2 + slant / 2
        label_svg, _ = _text(
            mid_x, y + h / 2, label_lines, font_size=label_size, weight=700,
            color="#ffffff", font_family=theme.font_family,
        )
        parts.append(label_svg)
        badge_cx, badge_cy = x + w / 2 + slant, y + h
        parts.append(
            f'<circle cx="{badge_cx:.1f}" cy="{badge_cy:.1f}" r="{_CHEVRON_DIAG_BADGE_R:.1f}" '
            f'fill="{_CHEVRON_DIAG_BADGE_COLOR}" filter="url(#{_SHADOW_FILTER_ID})"/>'
        )
        icon_svg = _draw_icon(node.icon, cx=badge_cx, cy=badge_cy, r=_CHEVRON_DIAG_BADGE_R * 0.52, color="#ffffff")
        if icon_svg:
            parts.append(icon_svg)
        else:
            parts.append(
                f'<text x="{badge_cx:.1f}" y="{badge_cy + 6.0:.1f}" font-size="18" font-weight="800" '
                f'fill="#ffffff" text-anchor="middle" font-family="{escape(theme.font_family)}">{index + 1}</text>'
            )
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')

    bottom = y + h + _CHEVRON_DIAG_BADGE_R
    return elements, canvas_w, (bottom - top)


TIMELINE_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
_TIMELINE_CARD_W = 118.0
_TIMELINE_CARD_H = 70.0
_TIMELINE_STEM = 40.0
_TIMELINE_MARKER_R = 10.0


def _layout_timeline(nodes: list[DiagramNode], *, theme: TemplateTheme, top: float) -> tuple[list[str], float, float]:
    """A horizontal roadmap: an axis line with one evenly-spaced marker per
    node, each connected by a short leader stem to a label card - cards
    alternate above/below the axis (a zigzag) so consecutive cards never
    crowd each other regardless of label length. The classic PowerPoint
    SmartArt timeline/roadmap look, for genuinely chronological content
    (dates/eras/milestones) - distinct from the vertical standard
    flowchart, which already covers an ordinary non-chronological
    procedure. Only the short label lives on a card - the full explanation
    is a Key table row below, same rule as every kind in this module.
    Canvas grows wider to fit more milestones (like the ring/wheel)."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0
    # Real, confirmed regression this per-card sizing fixes: a SHARED
    # `card_w` (one width for every card, sized off the single longest
    # word across the WHOLE row) meant one unusually long milestone word
    # widened EVERY card, multiplying that one outlier's cost by `count` -
    # a realistic 6-milestone timeline ("...comprehensions", "...
    # performance improvements") pushed the canvas wide enough to trip the
    # readability-after-scaling floor, something a single oversized card
    # on its own never would have. Each card now grows only to fit ITS
    # OWN longest word - still never force-broken (see below), but no
    # longer paying for a neighbour's longer label.
    card_w_list: list[float] = []
    lines_list: list[list[str]] = []
    card_h = _TIMELINE_CARD_H
    for node in nodes:
        label = node.label.strip() or "—"
        # Real, confirmed bug: measuring how much width a label NEEDS by
        # wrapping it at the small fixed default width first force-broke
        # any word too long to fit THAT width on its own line ("Registration"
        # -> "Registr"/"ation") - and then sized the card off the length of
        # the resulting broken FRAGMENT, not the whole word, so the card
        # never actually grew enough to stop the break. Widening the wrap
        # budget to the longest word's own real width FIRST - the same
        # fix already applied to network_mesh/spectrum/nested_circles'
        # own label sizing - guarantees no word is ever forced to break.
        width_budget = _TIMELINE_CARD_W - 24.0
        longest_word = max((len(w) for w in label.split()), default=0)
        word_px = longest_word * TIMELINE_LABEL_SIZE * _BOLD_RATIO
        width_budget = max(width_budget, word_px + 6.0)
        lines = _wrap(label, font_size=TIMELINE_LABEL_SIZE, width=width_budget, max_lines=999, bold=True)
        longest = max((len(line) for line in lines), default=0)
        # The real draw call below (`_fit_boxed_text(..., width=card_w -
        # 20.0, ...)`) hands that function a further 2*6px of its own
        # internal padding on top - a real, confirmed gap: sizing only
        # against this loop's own, looser `width_budget` left just
        # enough slack for every word EXCEPT the single longest one
        # (`_fit_boxed_text`'s stricter usable width broke "Registration"
        # by exactly one character). Matching that exact draw-time inset
        # (20 + 2*6 = 32) here guarantees the longest word fits with room
        # to spare at the size it's actually drawn at, not just the size
        # this loop estimated it at.
        this_card_w = max(_TIMELINE_CARD_W, longest * TIMELINE_LABEL_SIZE * _BOLD_RATIO + 24.0, word_px + 32.0 + 6.0)
        card_w_list.append(this_card_w)
        lines_list.append(lines)
        card_h = max(card_h, len(lines) * TIMELINE_LABEL_SIZE * LINE_HEIGHT + 30.0)

    gap = 20.0
    total_w = sum(card_w_list) + gap * (count - 1)
    canvas_w = max(CANVAS_WIDTH, total_w + 2 * MARGIN)
    axis_y = top + card_h + _TIMELINE_STEM + _TIMELINE_MARKER_R + 10.0

    elements = [_arrow_marker("diagram-arrow", theme.accent_color)]
    elements.append(
        f'<line x1="{MARGIN:.1f}" y1="{axis_y:.1f}" x2="{canvas_w - MARGIN:.1f}" y2="{axis_y:.1f}" '
        f'stroke="{theme.border_color}" stroke-width="3" marker-end="url(#diagram-arrow)"/>'
    )
    key_entries: list[tuple[str, str, str]] = []
    running_x = (canvas_w - total_w) / 2
    for index, node in enumerate(nodes):
        card_w = card_w_list[index]
        cx = running_x + card_w / 2
        running_x += card_w + gap
        above = index % 2 == 0
        fill, stroke = _cycling_color_bold(node, theme, index)
        label_color, _detail_color = _readable_text_colors(fill, theme)
        if above:
            card_bottom = axis_y - _TIMELINE_STEM
            card_top = card_bottom - card_h
            stem_y1, stem_y2 = card_bottom, axis_y - _TIMELINE_MARKER_R
        else:
            card_top = axis_y + _TIMELINE_STEM
            card_bottom = card_top + card_h
            stem_y1, stem_y2 = axis_y + _TIMELINE_MARKER_R, card_top
        elements.append(
            f'<line x1="{cx:.1f}" y1="{stem_y1:.1f}" x2="{cx:.1f}" y2="{stem_y2:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="2"/>'
        )
        elements.append(
            f'<circle cx="{cx:.1f}" cy="{axis_y:.1f}" r="{_TIMELINE_MARKER_R:.1f}" '
            f'fill="{stroke}" stroke="{theme.page_background}" stroke-width="2"/>'
        )
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        parts.append(
            f'<rect class="diagram-box" x="{cx - card_w / 2:.1f}" y="{card_top:.1f}" '
            f'width="{card_w:.1f}" height="{card_h:.1f}" rx="8" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )
        parts.append(
            _fit_boxed_text(
                cx, (card_top + card_bottom) / 2, node.label, width=card_w - 20.0, height=card_h - 16.0,
                color=label_color, theme=theme, base_size=TIMELINE_LABEL_SIZE, min_size=10.0,
            )
        )
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        key_entries.append((str(index + 1), node.label, node.detail))

    content_bottom = axis_y + _TIMELINE_STEM + card_h  # the lowest a "below" card ever reaches
    key_gap = 30.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=content_bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, canvas_w, (content_bottom + key_gap + key_h - top)


STAIRCASE_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
_STAIRCASE_BAR_H = 56.0
_STAIRCASE_GAP = 16.0
_STAIRCASE_BADGE_R = 22.0
_STAIRCASE_BASE_W = 220.0
_STAIRCASE_STEP_W = 90.0


def _layout_staircase_process(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A left-aligned column of numbered, ascending bars - each step's own
    bar is visibly LONGER than the one above it, the classic PowerPoint
    SmartArt "ascending/staircase process" look for content that genuinely
    grows or builds in scope/scale step by step (a maturity model, a
    skill-building progression) - distinct from both chevron_process
    (equal-width horizontal arrows) and pyramid (a centred, symmetric
    stack). A bar's own length is the LARGER of its "ascending" target
    width and whatever its own label actually needs (never shrinks text to
    force a shorter bar, never truncates a long label to keep the
    staircase effect) - only the short label lives on a bar; the full
    explanation is a Key table row below, same rule as every kind in this
    module."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0
    x0 = MARGIN + _STAIRCASE_BADGE_R * 2 + 20.0
    y = top
    elements: list[str] = []
    key_entries: list[tuple[str, str, str]] = []
    max_right = x0

    for index, node in enumerate(nodes):
        fill, stroke = _cycling_color_bold(node, theme, index)
        label_color, _detail_color = _readable_text_colors(fill, theme)
        cy = y + _STAIRCASE_BAR_H / 2
        badge_cx = MARGIN + _STAIRCASE_BADGE_R
        elements.append(
            f'<circle cx="{badge_cx:.1f}" cy="{cy:.1f}" r="{_STAIRCASE_BADGE_R:.1f}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )
        elements.append(
            _centered_text(badge_cx, cy, str(index + 1), color=label_color, theme=theme, size=15.0, weight=800)
        )

        # _STAIRCASE_BAR_H is fixed, so - the same real bug already found
        # and fixed in _layout_chevron_process - sizing bar_w from the
        # widest wrapped line alone isn't enough - a long label measured at
        # a narrow fixed budget can wrap into more lines than the fixed
        # bar height actually fits, truncating at draw time. Widen the
        # wrap budget (same technique _circle_node_size/
        # _layout_chevron_process already use) until the line count fits.
        label = node.label.strip() or "—"
        max_fit_lines = max(int((_STAIRCASE_BAR_H * 0.75) // (STAIRCASE_LABEL_SIZE * LINE_HEIGHT)), 1)
        width_budget = _STAIRCASE_BASE_W - 30.0
        # No longest-word floor needed here: this sizing loop only decides
        # the bar's own WIDTH - the label is actually drawn via
        # `_fit_boxed_text` below, which already has its own correct "never
        # accept a mid-word break until min_size is reached" safeguard, so a
        # narrow bar here just means a smaller (not broken) drawn font.
        lines = _wrap(label, font_size=STAIRCASE_LABEL_SIZE, width=width_budget, max_lines=999, bold=True)
        while len(lines) > max_fit_lines and width_budget < 2000.0:
            width_budget += 60.0
            lines = _wrap(label, font_size=STAIRCASE_LABEL_SIZE, width=width_budget, max_lines=999, bold=True)
        longest = max((len(line) for line in lines), default=0)
        text_needed_w = longest * STAIRCASE_LABEL_SIZE * _BOLD_RATIO + 30.0
        bar_w = max(_STAIRCASE_BASE_W + index * _STAIRCASE_STEP_W, text_needed_w)

        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        parts.append(
            f'<rect class="diagram-box" x="{x0:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{_STAIRCASE_BAR_H:.1f}" '
            f'rx="8" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )
        parts.append(
            _fit_boxed_text(
                x0 + bar_w / 2, cy, node.label, width=bar_w - 20.0, height=_STAIRCASE_BAR_H * 0.75,
                color=label_color, theme=theme, base_size=STAIRCASE_LABEL_SIZE, min_size=10.0,
            )
        )
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        key_entries.append((str(index + 1), node.label, node.detail))
        max_right = max(max_right, x0 + bar_w)
        y += _STAIRCASE_BAR_H + _STAIRCASE_GAP

    bottom = y - _STAIRCASE_GAP
    canvas_w = max(CANVAS_WIDTH, max_right + MARGIN)
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, canvas_w, (bottom + key_gap + key_h - top)


# --- staircase_process: a second visual style, "cubes" --------------------
#
# Diagram-variety fix (same client complaint the flow_chart/smart_art/
# layered_diagram style rotations above already address): a staircase_
# process always drew as `_layout_staircase_process`'s own ascending bar
# column. `_render_diagram_svg`'s own dispatch now also offers
# `_layout_staircase_cubes` - a cascade of isometric pseudo-3D cube blocks,
# each lettered A/B/C/..., with its own text row beside it - picked
# deterministically per diagram (see `_staircase_process_style`), so the
# SAME spec always renders the SAME way.
def _staircase_process_style(spec_key: str) -> str:
    """"bars" (the original `_layout_staircase_process`) or "cubes"
    (`_layout_staircase_cubes`) for a staircase_process - deterministic (a
    sha256 digest of the diagram's own title + node labels, never Python's
    randomized `hash()`)."""
    digest = hashlib.sha256(spec_key.encode("utf-8")).digest()
    return "cubes" if digest[0] % 2 == 0 else "bars"


_CUBE_SIZE = 104.0
_CUBE_DEPTH = 32.0
_CUBE_DX = 42.0
_CUBE_CASCADE_MAX = 5
_CUBE_LETTER_SIZE = 34.0
_CUBE_BAND_LABEL_SIZE = 17.0
_CUBE_BAND_DETAIL_SIZE = 15.0
_CUBE_BAND_GAP_X = 36.0


def _layout_staircase_cubes(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float, float]:
    """A cascade of isometric pseudo-3D cubes (front/top/side faces, the
    top/side faces darker than the front - the classic "lit from the front"
    3D-block shading), each stepping diagonally down-right of the one
    before it and lettered A/B/C/... on its own front face, with its own
    text row (bold heading + wrapped detail) to the right - the real
    presentation-software "3D cascading blocks" SmartArt look, visually
    distinct from `_layout_staircase_process`'s own flat ascending bars
    (see this kind's own style-rotation comment above).

    Every cube is drawn entirely INSIDE its own row's vertical span
    (`fy = row_top + _CUBE_DEPTH`, so the top face's own top edge - `_CUBE_
    DEPTH` above the front face's top edge - lands exactly at the row's own
    top, never poking into the row above) - deliberately, so the row's
    invisible `diagram-box` hit-box (spanning the row's full width, the
    same `_layout_smart_art_stems`/`_layout_layered_disks` trick - a cube's
    own front/top/side faces have no single rectangle app.services.
    diagram_render_qa's text-overflow check could key the text row's own
    overflow test off) never has to grow taller than the text actually
    needs to also fit an oddly-placed cube."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0

    s, d = _CUBE_SIZE, _CUBE_DEPTH
    # The cascade's own rightward drift is capped at _CUBE_CASCADE_MAX
    # steps (cubes beyond that stack directly above one another, same x) -
    # otherwise a long staircase_process (this kind's own ceiling is 14
    # steps - see max_nodes_for) would keep widening canvas_w without
    # bound, and app.services.diagram_render_qa's readability floor is
    # checked against THIS canvas's own width once scaled to the page's
    # fixed real display width: a wide-enough canvas shrinks every font on
    # it below readable, a confirmed real failure at 9+ steps before this
    # cap existed.
    cascade_steps = min(count - 1, _CUBE_CASCADE_MAX)
    canvas_w = max(CANVAS_WIDTH, MARGIN + cascade_steps * _CUBE_DX + s + d + 420.0)
    band_x = MARGIN + cascade_steps * _CUBE_DX + s + d + _CUBE_BAND_GAP_X
    band_w = canvas_w - band_x - MARGIN
    label_size = _scaled_font_size(_CUBE_BAND_LABEL_SIZE)
    detail_size = _scaled_font_size(_CUBE_BAND_DETAIL_SIZE)

    elements: list[str] = []
    y = top + d
    for index, node in enumerate(nodes):
        fx = MARGIN + min(index, _CUBE_CASCADE_MAX) * _CUBE_DX
        fy = y + d
        _pastel_fill, stroke = _cycling_color(node, theme, index)
        fill = stroke
        top_fill, side_fill = _shade(fill, toward_black=0.1), _shade(fill, toward_black=0.3)

        label_lines = _wrap(node.label, font_size=label_size, width=band_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=band_w, max_lines=999)
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        row_h = max(s + d, text_h + 24.0)

        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"]
        # Inset by 1px top/bottom - same reason `_layout_layered_disks`'s
        # own invisible hit-box is (see its comment): consecutive rows sit
        # perfectly flush, and app.services.diagram_render_qa's node_
        # overlap check has no float-rounding tolerance of its own, so two
        # flush rows' y-boundaries (computed via repeated `y += row_h`
        # float addition) can land a hair apart instead of exactly
        # touching, a confirmed real false positive.
        parts.append(
            f'<rect class="diagram-box" x="{MARGIN:.1f}" y="{y + 1.0:.1f}" width="{canvas_w - 2 * MARGIN:.1f}" '
            f'height="{row_h - 2.0:.1f}" fill="{theme.surface_color}" opacity="0"/>'
        )
        top_pts = f"{fx:.1f},{fy:.1f} {fx + d:.1f},{fy - d:.1f} {fx + s + d:.1f},{fy - d:.1f} {fx + s:.1f},{fy:.1f}"
        side_pts = (
            f"{fx + s:.1f},{fy:.1f} {fx + s + d:.1f},{fy - d:.1f} "
            f"{fx + s + d:.1f},{fy + s - d:.1f} {fx + s:.1f},{fy + s:.1f}"
        )
        parts.append(f'<polygon points="{top_pts}" fill="{top_fill}"/>')
        parts.append(f'<polygon points="{side_pts}" fill="{side_fill}"/>')
        parts.append(
            f'<rect x="{fx:.1f}" y="{fy:.1f}" width="{s:.1f}" height="{s:.1f}" fill="{fill}" '
            f'filter="url(#{_SHADOW_FILTER_ID})"/>'
        )
        letter = chr(ord("A") + index) if index < 26 else str(index + 1)
        parts.append(
            f'<text x="{fx + s / 2:.1f}" y="{fy + s / 2 + _CUBE_LETTER_SIZE * 0.35:.1f}" '
            f'font-size="{_CUBE_LETTER_SIZE:.1f}" font-weight="800" fill="#ffffff" text-anchor="middle" '
            f'font-family="{escape(theme.font_family)}">{escape(letter)}</text>'
        )
        text_top = y + (row_h - text_h) / 2
        label_svg, label_h = _text(
            band_x, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
            color=theme.text_color, font_family=theme.font_family, anchor="start",
        )
        parts.append(label_svg)
        if detail_lines:
            detail_svg, _ = _text(
                band_x, text_top + label_h + 6.0 + detail_size * 0.85, detail_lines, font_size=detail_size,
                weight=400, color=theme.muted_color, font_family=theme.font_family, anchor="start",
            )
            parts.append(detail_svg)
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        y += row_h

    return elements, canvas_w, (y - top)


BALANCE_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
_BALANCE_DETAIL_SIZE = 12.5
_BALANCE_ROW_PAD = 14.0
_BALANCE_GAP = 10.0
_BALANCE_COL_W = 340.0
_BALANCE_GUTTER = 50.0
# Fixed semantic colours (not theme-derived, same convention every other
# fixed palette in this module uses) - red/rose reads as "cost"/"con"
# universally, green as "value"/"pro", regardless of which literal labels
# a particular brief uses for the two columns.
_BALANCE_LEFT_COLORS = ("#fecaca", "#b91c1c")
_BALANCE_RIGHT_COLORS = ("#bbf7d0", "#16a34a")


def _balance_row(
    node: DiagramNode, *, x: float, y: float, width: float, fill: str, stroke: str, theme: TemplateTheme
) -> tuple[str, float]:
    """One row of a balance_comparison column: label (bold) + detail
    (muted), both wrapped with NO max_lines cap - the box grows to fit
    however much text is there (never `_node_block`'s fixed 2/3-line caps,
    which truncate with "…" - the exact bug class this whole session has
    repeatedly found and fixed elsewhere; this kind's own rows show their
    real explanatory text directly, not deferred to a Key table, since a
    growable left-aligned row already has the room a circle/diamond
    doesn't)."""
    inner_w = width - 2 * _BALANCE_ROW_PAD
    label_lines = _wrap(node.label.strip() or "—", font_size=BALANCE_LABEL_SIZE, width=inner_w, max_lines=999, bold=True)
    detail_lines = (
        _wrap(node.detail, font_size=_BALANCE_DETAIL_SIZE, width=inner_w, max_lines=999) if node.detail.strip() else []
    )
    label_h = len(label_lines) * BALANCE_LABEL_SIZE * LINE_HEIGHT
    detail_h = (len(detail_lines) * _BALANCE_DETAIL_SIZE * LINE_HEIGHT + 4.0) if detail_lines else 0.0
    box_h = 2 * _BALANCE_ROW_PAD + label_h + detail_h

    tooltip = node.label.strip()
    if node.detail.strip():
        tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
    parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
    parts.append(
        f'<rect class="diagram-box" x="{x:.1f}" y="{y:.1f}" width="{width:.1f}" height="{box_h:.1f}" '
        f'rx="8" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
    )
    label_svg, _label_h = _text(
        x + _BALANCE_ROW_PAD, y + _BALANCE_ROW_PAD + BALANCE_LABEL_SIZE * 0.85, label_lines,
        font_size=BALANCE_LABEL_SIZE, weight=700, color=theme.text_color, font_family=theme.font_family,
        anchor="start",
    )
    parts.append(label_svg)
    if detail_lines:
        detail_svg, _detail_h = _text(
            x + _BALANCE_ROW_PAD, y + _BALANCE_ROW_PAD + label_h + _BALANCE_DETAIL_SIZE * 0.85 + 4.0, detail_lines,
            font_size=_BALANCE_DETAIL_SIZE, weight=400, color=theme.muted_color, font_family=theme.font_family,
            anchor="start",
        )
        parts.append(detail_svg)
    return f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>', box_h


def _layout_balance_comparison(spec: DiagramSpec, *, theme: TemplateTheme, top: float) -> tuple[list[str], float]:
    """Two colour-coded columns (fixed red/rose "cost"/"con" side, fixed
    green "value"/"pro" side), split by `node.shape_role` ("left"/"right")
    when the model set it, otherwise by position (first half left, rest
    right) - the classic PowerPoint SmartArt "cost vs. value"/pros-and-cons
    comparison. Each row grows to fit its own real text (see
    _balance_row's own docstring) rather than deferring to a Key table -
    distinct from `comparison` (plain side-by-side columns, one per thing
    being compared, no colour framing) in both visual treatment and intent
    (a two-SIDED judgement, not a flat N-way comparison)."""
    nodes = spec.nodes
    if not nodes:
        return [], 0.0
    has_explicit = any(n.shape_role.strip().lower() in ("left", "right") for n in nodes)
    if has_explicit:
        left = [n for n in nodes if n.shape_role.strip().lower() != "right"]
        right = [n for n in nodes if n.shape_role.strip().lower() == "right"]
    else:
        split = math.ceil(len(nodes) / 2)
        left, right = nodes[:split], nodes[split:]

    col_w = _BALANCE_COL_W
    left_x = CANVAS_WIDTH / 2 - _BALANCE_GUTTER / 2 - col_w
    right_x = CANVAS_WIDTH / 2 + _BALANCE_GUTTER / 2
    y = top
    elements: list[str] = []
    if spec.balance_left_label.strip() or spec.balance_right_label.strip():
        if spec.balance_left_label.strip():
            elements.append(_centered_text(
                left_x + col_w / 2, y + 18, spec.balance_left_label,
                color=_BALANCE_LEFT_COLORS[1], theme=theme, size=16.0, weight=800,
            ))
        if spec.balance_right_label.strip():
            elements.append(_centered_text(
                right_x + col_w / 2, y + 18, spec.balance_right_label,
                color=_BALANCE_RIGHT_COLORS[1], theme=theme, size=16.0, weight=800,
            ))
        y += 34.0

    rows_top = y
    ly = y
    for node in left:
        svg, h = _balance_row(
            node, x=left_x, y=ly, width=col_w, fill=_BALANCE_LEFT_COLORS[0], stroke=_BALANCE_LEFT_COLORS[1],
            theme=theme,
        )
        elements.append(svg)
        ly += h + _BALANCE_GAP

    ry = y
    for node in right:
        svg, h = _balance_row(
            node, x=right_x, y=ry, width=col_w, fill=_BALANCE_RIGHT_COLORS[0], stroke=_BALANCE_RIGHT_COLORS[1],
            theme=theme,
        )
        elements.append(svg)
        ry += h + _BALANCE_GAP

    bottom = max(ly, ry, rows_top) - _BALANCE_GAP
    if left and right:
        elements.append(
            f'<line x1="{CANVAS_WIDTH / 2:.1f}" y1="{rows_top:.1f}" x2="{CANVAS_WIDTH / 2:.1f}" y2="{bottom:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="2" stroke-dasharray="4 4"/>'
        )
    return elements, (bottom - top)


NESTED_CIRCLES_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
_NESTED_MIN_RADIUS = 50.0
_NESTED_RADIUS_STEP = 60.0


def _layout_nested_circles(nodes: list[DiagramNode], *, theme: TemplateTheme, top: float) -> tuple[list[str], float]:
    """Concentric rings, outermost first - `nodes[0]` is the broadest/
    outermost ring, `nodes[-1]` the narrowest/innermost - the classic
    PowerPoint SmartArt "scope/containment" look (Vision > Mission >
    Strategy > Tactics; Global > Regional > Local). Each ring is drawn
    outermost-to-innermost so inner circles paint on top, automatically
    showing every outer ring as a coloured band around it - no manual
    annulus/donut math needed. A ring's own short label sits near the top
    of its own band; the full explanation is a Key table row below, same
    rule as every kind in this module. Deliberately NOT exempt from the
    rest of this module's geometry conventions except node_overlap (every
    ring legitimately contains the next - see validate_rendered_svg's own
    `if kind != "venn"` guard, extended to this kind too)."""
    count = len(nodes)
    if count == 0:
        return [], 0.0
    cx = CANVAS_WIDTH / 2
    outer_r = _NESTED_MIN_RADIUS + (count - 1) * _NESTED_RADIUS_STEP
    cy = top + outer_r + 10.0

    elements: list[str] = []
    key_entries: list[tuple[str, str, str]] = []
    for index, node in enumerate(nodes):
        r = outer_r - index * _NESTED_RADIUS_STEP
        fill, stroke = _cycling_color_bold(node, theme, index)
        label_color, _detail_color = _readable_text_colors(fill, theme)
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        parts.append(
            f'<circle class="diagram-box" cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" '
            f'fill="{fill}" fill-opacity="0.88" stroke="{stroke}" stroke-width="2"/>'
        )
        # A ring's own RADIUS is fixed by its position in the nesting
        # order (never grown to fit text - the whole point of this kind is
        # a monotonically decreasing sequence of radii), so unlike every
        # size-from-content shape elsewhere in this module, the label here
        # can't grow its own container. _fit_boxed_text's shrink-then-
        # truncate fallback was a real, confirmed bug for exactly this
        # reason (a long label on a modest-radius ring hit the truncate
        # path) - wrapping directly with an UNBOUNDED max_lines instead
        # (same philosophy _circle_node/_key_table_rows already use) and
        # just letting the label run an extra line down into the ring's
        # own band is what makes this never truncate; the band widens
        # once, modestly, only if that still isn't enough room.
        label = node.label.strip() or "—"
        band_w = max(min(2 * r * 0.75, 260.0), 70.0)
        # Diagram-correctness/visual-quality audit: a real, confirmed bug -
        # "widen if more than 3 lines" never caught a single SHORT word
        # (no space to break on) that simply didn't fit `band_w` on its
        # own line at the innermost, narrowest ring - it force-broke
        # mid-syllable ("Tactics" -> "Tactic"/"s") while still reporting
        # only 2 lines total, under the >3 threshold that would have
        # widened the band. Widening ahead of time whenever the longest
        # single WORD can't fit `band_w` closes this the same way the
        # analogous puzzle_pieces fix does, reusing this function's own
        # already-established widen cap (2*r*0.92) rather than a new one.
        longest_word = max(label.split(), key=len, default="")
        word_w = len(longest_word) * NESTED_CIRCLES_LABEL_SIZE * _BOLD_RATIO
        if word_w > band_w:
            band_w = min(max(band_w, word_w + 4.0), 2 * r * 0.92)
        label_lines = _wrap(label, font_size=NESTED_CIRCLES_LABEL_SIZE, width=band_w, max_lines=999, bold=True)
        if len(label_lines) > 3:
            band_w = min(band_w * 1.4, 2 * r * 0.92)
            label_lines = _wrap(label, font_size=NESTED_CIRCLES_LABEL_SIZE, width=band_w, max_lines=999, bold=True)
        label_top_y = cy - r + 22.0
        label_svg, _label_h = _text(
            cx, label_top_y + NESTED_CIRCLES_LABEL_SIZE * 0.8, label_lines,
            font_size=NESTED_CIRCLES_LABEL_SIZE, weight=700, color=label_color, font_family=theme.font_family,
            anchor="middle",
        )
        parts.append(label_svg)
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        key_entries.append((str(index + 1), node.label, node.detail))

    bottom = cy + outer_r + 20.0
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=bottom + key_gap, width=CANVAS_WIDTH - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, (bottom + key_gap + key_h - top)


NETWORK_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
# Mirrors app.services.diagram_render_qa.MIN_READABLE_PX - that module
# already imports several label-size constants FROM this one (RING_LABEL_
# SIZE, _SPECTRUM_LABEL_SIZE, ...), so this module importing its
# MIN_READABLE_PX back would be circular; kept in lockstep here
# deliberately instead.
_MIN_READABLE_PX = 11.0
_RING_MIN_LABEL_SIZE = 10.0


def _layout_network_mesh(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A genuine many-to-many network - nodes evenly spaced on a circle
    (same trigonometry _layout_cycle already uses), with a straight,
    unlabelled line for every real edge, however many a node actually
    has - distinct from radial_mindmap (exactly one hub, every other node
    a leaf) and from cycle (only ADJACENT ring nodes ever connect). Best
    for content whose whole point is that many things connect to many
    others (a microservice topology, a social/organisational network) -
    not a hub-and-spoke or a strict hierarchy, which have their own,
    clearer dedicated kinds. Edge lines are drawn BEFORE the node circles
    (so a line's own endpoint is cleanly covered by the circle it connects
    to, never visibly poking past it) - only the short label lives on a
    node; the full explanation is a Key table row below, same rule as
    every kind in this module."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0

    def _size_at(font_size: float) -> tuple[list[tuple[list[str], float]], float, float, float]:
        sizings = [_circle_node_size(n.label, min_radius=55.0, font_size=font_size) for n in nodes]
        max_r = max((r for _, r in sizings), default=55.0)
        radius = (
            (2 * max_r + 60.0) / (2 * math.sin(math.pi / count)) * math.sqrt(2) if count >= 2 else 0.0
        )
        radius = max(170.0, radius)
        cx = max(CANVAS_WIDTH / 2, radius + max_r + MARGIN)
        return sizings, max_r, radius, 2 * cx

    # Every node shares ONE ring radius sized by whichever node's own label
    # is widest (unlike a non-ring kind like data_flow_diagram, where one
    # node's own growth never affects any other) - so a single outlier
    # label (e.g. "Notification Service" among five shorter peers) can
    # inflate the WHOLE canvas just to keep its own longest word from
    # force-breaking (see `_circle_node_size`'s own force-break-avoidance
    # comment), a real, confirmed case where that pushed a 6-node mesh's
    # canvas past its own safe-readability width. Shrinking the shared
    # label font a little, for every node (not just the outlier), brings
    # the ring - and so the whole canvas - back down without re-introducing
    # a mid-word break anywhere: `_circle_node_size`'s own radius is driven
    # by `text_w`, which scales directly with `font_size`, so a smaller
    # font needs a smaller radius to hold the exact same (still unbroken)
    # wrapped lines. The stopping condition is the SAME inequality
    # diagram_render_qa.readability_issues checks after the fact
    # (`font_size * CONTENT_WIDTH / canvas_w >= MIN_READABLE_PX`, rearranged
    # to avoid a division), evaluated against whatever font_size THIS loop
    # iteration actually ends up using - not the original fixed
    # NETWORK_LABEL_SIZE - so it can never converge on a canvas that's
    # "safe" only for a bigger font than what actually got drawn.
    font_size = NETWORK_LABEL_SIZE
    sizings, max_r, radius, canvas_w = _size_at(font_size)
    while canvas_w * _MIN_READABLE_PX > font_size * CONTENT_WIDTH and font_size > _RING_MIN_LABEL_SIZE:
        font_size = max(_RING_MIN_LABEL_SIZE, font_size * 0.92)
        sizings, max_r, radius, canvas_w = _size_at(font_size)
    cx = canvas_w / 2
    cy = top + radius + max_r + 20.0

    positions: list[tuple[float, float]] = []
    for index in range(count):
        angle = 2 * math.pi * index / count - math.pi / 2
        positions.append((cx + radius * math.cos(angle), cy + radius * math.sin(angle)))

    def _pulled_back(px: float, py: float, toward_x: float, toward_y: float, pull: float) -> tuple[float, float]:
        """A point `pull` px from (px, py) along the direction toward
        (toward_x, toward_y) - used to start/end an edge at a node's own
        BOUNDARY instead of its centre. A real, confirmed bug: every edge
        here used to start/end at `positions[i]` directly (the node's own
        CENTRE) - the first several pixels of any edge were then, by
        construction, inside its own source/target node's circle (a
        56px-radius node starting a line from its exact centre has no
        chance of escaping a 6px endpoint-trim margin), which
        edge_crosses_node correctly flagged as crossing that very node."""
        dx, dy = toward_x - px, toward_y - py
        dist = max(math.hypot(dx, dy), 1.0)
        return px + dx / dist * pull, py + dy / dist * pull

    elements: list[str] = []
    by_id = {n.id: i for i, n in enumerate(nodes) if n.id}
    for edge in edges:
        si, ti = by_id.get(edge.source), by_id.get(edge.target)
        if si is None or ti is None or si == ti:
            continue
        cx1, cy1 = positions[si]
        cx2, cy2 = positions[ti]
        r1, r2 = sizings[si][1], sizings[ti][1]
        hop = min(abs(si - ti), count - abs(si - ti))
        if hop <= 1:
            # Directly adjacent on the circle - a straight chord between
            # them never passes near any OTHER node (there's nothing
            # positioned between two neighbours), so this is always safe.
            x1, y1 = _pulled_back(cx1, cy1, cx2, cy2, r1)
            x2, y2 = _pulled_back(cx2, cy2, cx1, cy1, r2)
            elements.append(
                f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                f'stroke="{theme.border_color}" stroke-width="1.5" opacity="0.65"/>'
            )
        else:
            # A real, confirmed bug: a straight chord between two NON-
            # adjacent nodes on the circle cuts across the interior and
            # can pass directly through one or more nodes positioned
            # between them (a dense real topology measured 200+
            # edge_crosses_node hits). Bowing the chord's own midpoint
            # radially OUTWARD, past the whole node ring, routes it around
            # the OUTSIDE of whatever sits between the two endpoints
            # instead - the curve only ever touches the ring's own radius
            # at its two connected endpoints, nowhere else, so it can
            # never cross a third node regardless of hop distance.
            mx, my = (cx1 + cx2) / 2, (cy1 + cy2) / 2
            dx, dy = mx - cx, my - cy
            dist = max(math.hypot(dx, dy), 1.0)
            bow = max_r + 50.0
            ctrl = (mx + dx / dist * bow, my + dy / dist * bow)
            x1, y1 = _pulled_back(cx1, cy1, ctrl[0], ctrl[1], r1)
            x2, y2 = _pulled_back(cx2, cy2, ctrl[0], ctrl[1], r2)
            elements.append(
                f'<path d="M{x1:.1f},{y1:.1f} Q{ctrl[0]:.1f},{ctrl[1]:.1f} {x2:.1f},{y2:.1f}" '
                f'fill="none" stroke="{theme.border_color}" stroke-width="1.5" opacity="0.65"/>'
            )

    key_entries: list[tuple[str, str, str]] = []
    for index, node in enumerate(nodes):
        nx, ny = positions[index]
        fill, stroke = _cycling_color_bold(node, theme, index)
        svg, _r = _circle_node(
            node.label, cx=nx, cy=ny, theme=theme, number=str(index + 1), fill=fill, stroke=stroke,
            min_radius=55.0, font_size=font_size, detail=node.detail, sizing=sizings[index],
        )
        elements.append(svg)
        key_entries.append((str(index + 1), node.label, node.detail))

    bottom = cy + radius + max_r + 30.0
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, canvas_w, (bottom + key_gap + key_h - top)


# ---------------------------------------------------------------------------
# flow_network / radial_flow - the real, structural fix for a genuine gap:
# a data_flow_diagram whose real connections branch, merge or loop back
# (see DiagramService._dfd_branching_issue) had exactly ONE escape hatch
# before these existed - retry into `swimlane`, which needs 2+ distinct
# lanes/actors. Content with no natural actor/role grouping at all (a pure
# algorithm, a decision cascade, a state machine with no "who does this"
# dimension) could still fail that too, leaving withholding as the only
# outcome even though the content's own connections were perfectly real
# and drawable. Both kinds below are UNCONSTRAINED by topology or lane
# count (see DiagramSpec.is_usable()'s generic `bool(self.edges)`
# requirement for them), researched against real-world precedent rather
# than invented from scratch: flow_network is the universal leveled-DAG
# layout CI/CD and data-pipeline tools use for exactly this shape (Jenkins,
# Airflow, Mermaid's own default `graph` layout); radial_flow is
# Microsoft's own "Radial Cluster"/circular-flowchart SmartArt convention
# for an interconnected web with no implied top-to-bottom narrative.
# ---------------------------------------------------------------------------


def _dag_levels_and_back_edges(
    node_ids: list[str], edges: list[DiagramEdge]
) -> tuple[dict[str, int], set[tuple[str, str]]]:
    """Assigns each node a column/level by its real dependency DEPTH
    (longest path from a source, 0-based), and separately identifies which
    edges are genuine LOOP-BACKS (an edge that would close a cycle) rather
    than forward progress. A back edge is found via a standard DFS white/
    gray/black cycle-detection walk (gray = currently on the recursion
    stack - an edge INTO a gray node is, by definition, a cycle closing,
    not forward progress); levels are then assigned by Kahn's algorithm
    (longest-path relaxation in topological order) over the REMAINING (now
    acyclic) edges only, so a loop-back never distorts the depth of
    everything after it. A node with no path from any source (every edge
    into it is itself a loop-back, e.g. a pure cycle with no entry point)
    defaults to level 0, same as a real source - still drawn, never
    dropped. Recursion depth is bounded by max_nodes_for's own ceiling for
    this kind (well under Python's default recursion limit), so the plain
    recursive DFS here is safe."""
    id_set = set(node_ids)
    real_edges = [
        (e.source, e.target) for e in edges
        if e.source in id_set and e.target in id_set and e.source != e.target
    ]
    forward: dict[str, list[str]] = {i: [] for i in node_ids}
    for s, t in real_edges:
        forward[s].append(t)

    WHITE, GRAY, BLACK = 0, 1, 2
    color = {i: WHITE for i in node_ids}
    back_edges: set[tuple[str, str]] = set()

    def _visit(u: str) -> None:
        color[u] = GRAY
        for v in forward[u]:
            if color[v] == WHITE:
                _visit(v)
            elif color[v] == GRAY:
                back_edges.add((u, v))
        color[u] = BLACK

    for node_id in node_ids:
        if color[node_id] == WHITE:
            _visit(node_id)

    dag_forward: dict[str, list[str]] = {i: [] for i in node_ids}
    in_degree = {i: 0 for i in node_ids}
    for s, t in real_edges:
        if (s, t) in back_edges:
            continue
        dag_forward[s].append(t)
        in_degree[t] += 1

    level = {i: 0 for i in node_ids}
    queue = [i for i in node_ids if in_degree[i] == 0]
    remaining = dict(in_degree)
    qi = 0
    while qi < len(queue):
        u = queue[qi]
        qi += 1
        for v in dag_forward[u]:
            if level[u] + 1 > level[v]:
                level[v] = level[u] + 1
            remaining[v] -= 1
            if remaining[v] == 0:
                queue.append(v)
    return level, back_edges


_FLOW_NETWORK_BOX_W = 190.0
_FLOW_NETWORK_ROW_GAP = 70.0
_FLOW_NETWORK_COL_GAP = 28.0
_FLOW_NETWORK_RAIL_GAP = 60.0
# A muted amber, not the module's ordinary accent colour - the same
# "revisit/return" semantic amber real UX convention already uses, so a
# loop-back reads as visually distinct from a normal forward connection at
# a glance, never confusable with one even when both are on screen at once.
_LOOPBACK_COLOR = "#b45309"


def _layout_flow_network(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A leveled/layered DAG - nodes grouped into columns by their real
    dependency DEPTH, computed from the actual edges given (never a
    model-set `level`, so this stays correct even when the model's own
    level numbering would be wrong or missing - see
    `_dag_levels_and_back_edges`). A forward edge (its target's depth is
    strictly greater than its source's) draws as a smooth curve straight
    down, same convention `_layout_hierarchy` already uses. A genuine
    LOOP-BACK is never drawn through the normal flow at all: it is
    rerouted around the right margin as its own distinctly muted, dashed
    return arrow (reusing the exact "side rail" routing
    `_layout_feedback_loop_process` already uses for its own return edges,
    stacked outward so more than one loop-back never overlaps another), so
    a reader can tell "normal progress" and "this revisits an earlier
    stage" apart at a glance. Every edge's own label lives in the Key
    table below, same convention network_mesh/feedback_loop_process
    already use, keeping the diagram itself uncluttered regardless of how
    many connections it has."""
    node_ids = [n.id for n in nodes if n.id]
    if not node_ids:
        return [], CANVAS_WIDTH, 0.0
    by_id = {n.id: n for n in nodes if n.id}

    level, back_edges = _dag_levels_and_back_edges(node_ids, edges)
    rows: dict[int, list[str]] = {}
    for node_id in node_ids:
        rows.setdefault(level[node_id], []).append(node_id)
    row_levels = sorted(rows)
    # Position in `row_levels`, not the raw depth number itself: depth
    # numbers can legitimately skip values with no node at all (e.g. no
    # node ever lands at depth 2), in which case a "depth 0 -> depth 3"
    # edge is still only crossing ONE populated row in between, not two -
    # it's the count of real, populated rows an edge crosses that decides
    # whether it's safe to draw as the normal two-point curve below.
    row_index = {lv: i for i, lv in enumerate(row_levels)}
    # A forward edge that skips over one or more populated rows in between
    # (its target's row is 2+ positions deeper than its source's, e.g. a
    # dependency straight from an early trigger to a late-stage job) can
    # never safely use that adjacent-row curve: the curve's x only ever
    # travels between the source and target's own x, but y-wise it must
    # pass straight through every row level IN BETWEEN - rows that
    # genuinely have nodes in them. A real, confirmed case: a GitHub
    # Actions workflow diagram where `continue-on-error` connected
    # straight to a late job, skipping 2 populated rows, and the resulting
    # curve ran directly through two unrelated boxes' own text. These
    # route through the row-gap clear bands and the margin rail instead -
    # the exact same "never touches a node" mechanism genuine loop-backs
    # already use below - drawn as a normal solid, undashed forward arrow
    # rather than loop-back's dashed/muted one, since this IS a normal
    # forward dependency, not a cycle.
    skip_forward_pairs = {
        (edge.source, edge.target)
        for edge in edges
        if edge.source in by_id
        and edge.target in by_id
        and edge.source != edge.target
        and (edge.source, edge.target) not in back_edges
        and row_index[level[edge.target]] - row_index[level[edge.source]] >= 2
    }

    box_w = _FLOW_NETWORK_BOX_W
    gap_x = _FLOW_NETWORK_COL_GAP
    row_widths = {lv: len(rows[lv]) * box_w + (len(rows[lv]) - 1) * gap_x for lv in row_levels}
    max_row_width = max(row_widths.values(), default=0.0)
    special_edge_count = len(back_edges) + len(skip_forward_pairs)
    rail_margin = (_FLOW_NETWORK_RAIL_GAP + 36.0 * max(0, special_edge_count - 1)) if special_edge_count else 0.0
    canvas_w = max(max_row_width + 2 * MARGIN + rail_margin, CANVAS_WIDTH)

    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    positions: dict[str, tuple[float, float, float]] = {}  # id -> (cx, top_y, bottom_y)
    row_bounds: dict[int, tuple[float, float]] = {}  # level -> (row's own top_y, bottom_y)
    y = top
    for lv in row_levels:
        row_ids = rows[lv]
        row_width = row_widths[lv]
        x = (canvas_w - rail_margin - row_width) / 2
        row_top, row_height = y, 0.0
        for node_id in row_ids:
            node = by_id[node_id]
            role = _process_role(node)
            colors = (
                _node_colors(node, role) if role in ("start", "end")
                else _cycling_color_bold(node, theme, node_ids.index(node_id))
            )
            svg, height = _node_block(node, x=x, y=y, width=box_w, theme=theme, colors=colors)
            elements.append(svg)
            positions[node_id] = (x + box_w / 2, y, y + height)
            row_height = max(row_height, height)
            x += box_w + gap_x
        row_bounds[lv] = (row_top, row_top + row_height)
        y += row_height + _FLOW_NETWORK_ROW_GAP

    bottom = y - _FLOW_NETWORK_ROW_GAP
    key_entries: list[tuple[str, str, str]] = []
    # Every edge that lands on a given target - whether drawn by the plain
    # curve below, the loop-back rail, or the skip-forward rail - shares
    # ONE landing-point budget for that node, so 2+ of them never land
    # within `duplicate_arrowhead_issues`' own tolerance of each other (a
    # real, confirmed case: a late-stage job fed by both a normal upstream
    # curve AND a separately-routed skip-forward edge, both landing dead
    # center on its top edge). A node with only ONE real incoming edge
    # keeps landing at its exact centre, unchanged from before - this only
    # spreads things out once there is genuinely more than one to space.
    landing_count: dict[str, int] = {}
    for edge in edges:
        if edge.source in positions and edge.target in positions and edge.source != edge.target:
            landing_count[edge.target] = landing_count.get(edge.target, 0) + 1
    landing_seen: dict[str, int] = {}

    def _landing_x(target_id: str, base_cx: float) -> float:
        total = landing_count.get(target_id, 1)
        if total <= 1:
            return base_cx
        n = landing_seen.get(target_id, 0)
        landing_seen[target_id] = n + 1
        return base_cx + (n - (total - 1) / 2.0) * _DUPLICATE_LANDING_SPACING

    for edge in edges:
        if edge.source not in positions or edge.target not in positions or edge.source == edge.target:
            continue
        if (edge.source, edge.target) in back_edges or (edge.source, edge.target) in skip_forward_pairs:
            continue
        parent, child = positions[edge.source], positions[edge.target]
        landing_x = _landing_x(edge.target, child[0])
        elements.append(
            f'<path d="M{parent[0]:.1f},{parent[2]:.1f} '
            f'C{parent[0]:.1f},{(parent[2] + child[1]) / 2:.1f} '
            f'{landing_x:.1f},{(parent[2] + child[1]) / 2:.1f} {landing_x:.1f},{child[1] - 2:.1f}" '
            f'fill="none" stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
        )
        if edge.label.strip():
            key_entries.append(("", f"{by_id[edge.source].label} → {by_id[edge.target].label}", edge.label.strip()))

    if back_edges or skip_forward_pairs:
        # Every row's own top edge sits directly against the row_gap "clear
        # band" above it (no node from ANY row ever occupies that
        # strip) - routing a loop-back's own horizontal travel ONLY
        # through these clear bands (plus the reserved right-margin rail,
        # equally clear of every row) is what guarantees this path can
        # never cross a sibling node, however many nodes share its source's
        # or target's own row (the bug a same-row-as-sibling-nodes first
        # attempt hit: a straight line at the node's own vertical CENTRE
        # ploughs straight through any sibling positioned between it and
        # the rail). The two SHORT stubs connecting a box to its own clear
        # band are vertical and directly above/at that box's own column,
        # so they never sweep sideways past a sibling either.
        gap_above: dict[int, float] = {}
        for index, lv in enumerate(row_levels):
            row_top, _row_bottom = row_bounds[lv]
            if index == 0:
                gap_above[lv] = row_top - 24.0
            else:
                prev_bottom = row_bounds[row_levels[index - 1]][1]
                gap_above[lv] = (prev_bottom + row_top) / 2
        base_rail_x = canvas_w - MARGIN - 20.0
        elements.append(_arrow_marker("diagram-loopback-arrow", _LOOPBACK_COLOR))
        # Diagram-correctness: 2+ loop-backs sharing the exact same source
        # used to all EXIT that one box's identical centre point - spacing
        # each one's own exit x out along its box's top edge keeps them
        # visibly distinct even when several share a source. The matching
        # LANDING-side spread (2+ edges, of any kind, converging on the
        # same target) is handled once, above, by the shared `_landing_x` -
        # every edge that lands anywhere in this function draws from that
        # one budget, not a second, separate counter here.
        exit_offsets: dict[str, int] = {}
        back_edge_list = [
            edge for edge in edges
            if (edge.source, edge.target) in back_edges
            and edge.source in positions and edge.target in positions
        ]
        for index, edge in enumerate(back_edge_list):
            src, tgt = positions[edge.source], positions[edge.target]
            src_n = exit_offsets.get(edge.source, 0)
            exit_offsets[edge.source] = src_n + 1
            sx = src[0] + (src_n - 0.5) * _DUPLICATE_LANDING_SPACING
            tx = _landing_x(edge.target, tgt[0])
            # A small per-edge stagger on top of the shared gap-band y (not
            # just on `rail_x` below) - two loop-backs whose source AND
            # target share the exact same two rows would otherwise travel
            # the identical horizontal y the whole way between their own
            # (different) rail_x values, with genuinely overlapping x-spans
            # - a real, confirmed "shared_edge_segment" QA hit. Comfortably
            # inside the row_gap's own clear band either way.
            g1 = gap_above[level[edge.source]] - index * 8.0
            g2 = gap_above[level[edge.target]] - index * 8.0
            rail_x = base_rail_x - index * 36.0
            elements.append(
                f'<path d="M{sx:.1f},{src[1]:.1f} L{sx:.1f},{g1:.1f} L{rail_x:.1f},{g1:.1f} '
                f'L{rail_x:.1f},{g2:.1f} L{tx:.1f},{g2:.1f} L{tx:.1f},{tgt[1]:.1f}" '
                f'fill="none" stroke="{_LOOPBACK_COLOR}" stroke-width="2" stroke-dasharray="6 5" '
                f'stroke-linejoin="round" marker-end="url(#diagram-loopback-arrow)"/>'
            )
            key_entries.append((
                "", f"{by_id[edge.source].label} ↺ {by_id[edge.target].label} (loops back)",
                edge.label.strip() or "Returns to an earlier stage.",
            ))

        # Skip-forward edges (see `skip_forward_pairs`' own comment above)
        # share this exact rail mechanism, continuing the same
        # `exit_offsets` counter so a node with both a loop-back AND a
        # skip-forward edge still gets two visibly distinct EXIT points
        # (landing-side spacing is the shared `_landing_x` above, same as
        # every other edge in this function). The only real difference
        # from a loop-back: this travels forward (exits the source's
        # BOTTOM, not its top, and the first clear band it uses is the one
        # directly BELOW the source's own row, found via `row_index`
        # rather than a raw depth-number lookup - gap_above is only ever
        # keyed by depth numbers that genuinely have a row, so looking up
        # "depth + 1" directly would KeyError whenever a depth number is
        # unused), and it draws as a normal solid line with the ordinary
        # forward arrowhead, since it's a real dependency, not a cycle.
        skip_forward_list = [
            edge for edge in edges
            if (edge.source, edge.target) in skip_forward_pairs
            and edge.source in positions and edge.target in positions
        ]
        for offset, edge in enumerate(skip_forward_list):
            index = len(back_edge_list) + offset
            src, tgt = positions[edge.source], positions[edge.target]
            src_n = exit_offsets.get(edge.source, 0)
            exit_offsets[edge.source] = src_n + 1
            sx = src[0] + (src_n - 0.5) * _DUPLICATE_LANDING_SPACING
            tx = _landing_x(edge.target, tgt[0])
            next_row_lv = row_levels[row_index[level[edge.source]] + 1]
            g1 = gap_above[next_row_lv] - index * 8.0
            g2 = gap_above[level[edge.target]] - index * 8.0
            rail_x = base_rail_x - index * 36.0
            elements.append(
                f'<path d="M{sx:.1f},{src[2]:.1f} L{sx:.1f},{g1:.1f} L{rail_x:.1f},{g1:.1f} '
                f'L{rail_x:.1f},{g2:.1f} L{tx:.1f},{g2:.1f} L{tx:.1f},{tgt[1]:.1f}" '
                f'fill="none" stroke="{theme.accent_color}" stroke-width="2" '
                f'stroke-linejoin="round" marker-end="url(#diagram-arrow)"/>'
            )
            if edge.label.strip():
                key_entries.append(
                    ("", f"{by_id[edge.source].label} → {by_id[edge.target].label}", edge.label.strip())
                )

    if key_entries:
        key_rows, key_h = _key_table_rows(key_entries, top=bottom + 28.0, width=canvas_w - 2 * MARGIN, theme=theme)
        elements.extend(key_rows)
        bottom += 28.0 + key_h

    return elements, canvas_w, (bottom - top)


# How far apart (in radians, around a target node's own circle) two edges
# landing on the same node get spread, when 2+ of them converge on it - see
# `_layout_radial_flow`'s own `target_landing_total` comment.
_RADIAL_FLOW_LANDING_ANGLE_STEP = 0.4


def _layout_radial_flow(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float, title: str = ""
) -> tuple[list[str], float, float]:
    """An interconnection map with no natural top-to-bottom order (Microsoft's
    own "Radial Cluster"/circular-flowchart SmartArt convention) - numbered
    circles evenly spaced on a ring around a decorative centre hub, with soft
    "petal" wedges behind them (the exact same visual vocabulary
    `_layout_ring_process` uses for `cycle`/flow_chart's own "ring" alt
    style - a real, confirmed complaint that this kind's OLD plain
    rectangle-boxes-on-a-ring look was visually flat/"bekar" next to that
    style), joined by DIRECTED curved arrows showing which one feeds which.
    Distinct from network_mesh (undirected, unlabelled lines - for "many
    things relate to many others" with no notion of direction) and from
    flow_network (leveled columns by real dependency depth - for content
    WITH a clear forward-progress shape, even if it branches/merges/loops):
    this kind is specifically the escape hatch for content that is neither -
    an arbitrary directed graph with shared targets, bidirectional pairs and
    non-adjacent (hop>1) connections, which `_layout_ring_process` itself
    has NO notion of (it only ever draws i -> i+1 in list order, closing the
    loop at most once). So unlike that sibling, every edge here - adjacent
    or not - routes through the SAME general "bow on a circle concentric
    with the ring" arc construction below: a real, confirmed bug fix kept
    from the old box version (a fixed bow-from-midpoint could land a
    hop>1 chord's control point almost on the very node it curves around;
    a constant-radius arc around the whole ring never can, regardless of
    hop length), extended to cover hop<=1 edges too, which is what gives
    even directly-adjacent connections the same gentle outward curve the
    reference design shows instead of a flat straight line. Grow-to-fit
    circles (`_circle_node`/`_circle_node_size`, not fixed-size boxes) are
    correct here now that each node is positioned purely by angle on the
    ring (not a box whose own half-height had to be known up front)."""
    labelled = [n for n in nodes if n.id and n.label.strip()]
    count = len(labelled)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0

    node_radius = 62.0
    max_node_radius = max(
        (_circle_node_size(n.label, min_radius=node_radius, font_size=RING_LABEL_SIZE)[1] for n in labelled),
        default=node_radius,
    )
    neighbour_clearance_radius = (
        (2 * max_node_radius + 80.0) / (2 * math.sin(math.pi / count)) if count >= 2 else 0.0
    )
    center_sizing = _circle_node_size(title.strip(), min_radius=54.0, font_size=13.5) if title.strip() else ([], 0.0)
    radius = max(200.0, neighbour_clearance_radius, center_sizing[1] + max_node_radius + 40.0)
    cx = max(CANVAS_WIDTH / 2, radius + max_node_radius + MARGIN)
    canvas_w = 2 * cx
    cy = top + radius + max_node_radius + 50.0

    positions: list[tuple[float, float]] = []
    for index in range(count):
        angle = 2 * math.pi * index / count - math.pi / 2
        positions.append((cx + radius * math.cos(angle), cy + radius * math.sin(angle)))

    by_id = {n.id: i for i, n in enumerate(labelled)}
    # Real, confirmed design complaint: the old flower/pinwheel "petal"
    # shapes (translucent, overlapping colour blobs behind every node) read
    # as a dated, cluttered PowerPoint-2007-era look next to the clean,
    # flat, generous-whitespace style real circular-process templates use
    # (SlideModel/Venngage-style "N-step circular process" infographics: a
    # single thin track ring, no overlapping fills). Replaced with ONE
    # subtle, non-overlapping guide ring at the node radius - purely
    # decorative and zero-risk-to-geometry exactly like the petals were (no
    # `diagram-box`/`diagram-icon` class, drawn first so everything layers
    # on top), but reads as a clean "steps on a track" composition instead
    # of a busy flower.
    track_ring_svg = (
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{radius:.1f}" fill="none" '
        f'stroke="{theme.border_color}" stroke-width="1.5" stroke-dasharray="3,6" opacity="0.6"/>'
    )
    elements: list[str] = [track_ring_svg, _arrow_marker("diagram-arrow", theme.accent_color)]
    key_entries: list[tuple[str, str, str]] = []
    node_sizing = [_circle_node_size(n.label, min_radius=node_radius, font_size=RING_LABEL_SIZE) for n in labelled]
    node_radii = [s[1] for s in node_sizing]

    # Real, confirmed bug: two edges between the SAME pair of nodes (e.g. a
    # mutual/bidirectional relationship, A feeds B and B feeds back to A)
    # computed byte-for-byte identical geometry in both directions - one
    # arrowhead simply drawn on top of the other, reading as a single line
    # with an arrow missing from one end rather than two distinct
    # relationships. Tracking how many of this pair have already been
    # drawn lets each one fan out to its own concentric arc radius below.
    pair_seen: dict[tuple[int, int], int] = {}

    # Second, DIFFERENT real bug this joins (only visible once the
    # edge_crosses_node fix above actually started looking at these edges
    # at all): several DISTINCT sources (not the same pair - `pair_seen`
    # above only catches literal A<->B duplicates) converging on the same
    # target can still each independently compute the identical landing
    # point on that node's circle (a real, confirmed case: a 5-node ring
    # where 4 different sources all fed node 2). Spreading every landing
    # angle on a node with 2+ incoming edges keeps them visibly distinct,
    # the same "only touch what's actually shared" rule `_landing_x` in
    # `_layout_flow_network` already follows - a node with only one real
    # incoming edge lands exactly where it always did, unchanged.
    target_landing_total: dict[int, int] = {}
    for edge in edges:
        si, ti = by_id.get(edge.source), by_id.get(edge.target)
        if si is not None and ti is not None and si != ti:
            target_landing_total[ti] = target_landing_total.get(ti, 0) + 1
    target_landing_seen: dict[int, int] = {}

    for edge in edges:
        si, ti = by_id.get(edge.source), by_id.get(edge.target)
        if si is None or ti is None or si == ti:
            continue
        cx1, cy1 = positions[si]
        cx2, cy2 = positions[ti]
        r1, r2 = node_radii[si], node_radii[ti]
        pair_key = (min(si, ti), max(si, ti))
        parallel_index = pair_seen.get(pair_key, 0)
        pair_seen[pair_key] = parallel_index + 1
        # Real, confirmed bug (kept from the old box version, now extended
        # to EVERY edge, not only hop>1 ones - see this function's own
        # docstring): bowing a single quadratic control point a fixed
        # distance out from the chord's own MIDPOINT sized the bow relative
        # to the wrong reference - a chord's midpoint can sit anywhere
        # between the ring's centre and its circumference depending how
        # many nodes it skips, so the bowed curve's own legs (not just its
        # peak) could sweep back in close to a skipped node partway along.
        # Instead, follow the ring's own true circular shape: control
        # points sat on a circle CONCENTRIC with the ring, at a constant
        # radius comfortably outside every node's outer edge.
        #
        # Second root-cause fix (only visible once diagram_render_qa's own
        # `_walk_path` gained real cubic-bezier support - see its
        # docstring, which is what let `edge_crosses_node` finally SEE
        # these curves at all): a SINGLE cubic bezier is only a good
        # approximation of a circular arc for a SMALL sweep angle - a real,
        # confirmed case was a 4-node ring's opposite-corner (180 degree
        # sweep) edge, whose one-piece "curve" cut a straight-ish chord
        # clean through the ring's interior, landing almost on the ring's
        # OWN centre at its midpoint - nowhere near the arc_radius circle
        # its own control points sat on. Chaining one cubic segment PER
        # ring-slot crossed (never more than one slot's worth of sweep per
        # segment, plenty shallow for a cubic to track a true circle
        # closely) fixes this for any hop length, any ring size - verified
        # empirically against every hop/ring-size combination in this
        # file's own TestRadialFlowStyle, not just asserted.
        angle_si = 2 * math.pi * si / count - math.pi / 2
        forward_steps = (ti - si) % count
        backward_steps = count - forward_steps
        if forward_steps <= backward_steps:
            hops, direction = forward_steps, 1
        else:
            hops, direction = backward_steps, -1
        hops = max(hops, 1)
        slot_sweep = direction * (2 * math.pi / count)
        # Duplicate pairs (bidirectional, or several edges into one shared
        # target) fan out to their own concentric arc radius so they read
        # as clearly separate relationships instead of one overlapping
        # stroke.
        #
        # Real, confirmed design complaint (researched against how real
        # circular/network diagrams route edges - directed-graph layouts
        # universally keep an adjacent, single-hop connection as a short,
        # gentle curve, reserving a big, visibly distinct sweep for the
        # genuinely longer-range connections that have to clear nodes in
        # between): giving EVERY edge, including a plain adjacent A->B
        # connection with nothing between them to clear, the SAME large
        # outward bow as a multi-hop skip-edge made the whole diagram read
        # as uniformly "loopy"/busy regardless of how simple its content
        # actually was - there was no visual distinction between "these two
        # are directly connected" and "this connection skips over several
        # others". A hop=1 edge needs only enough clearance to read as a
        # deliberate curve, not to clear any intermediate node (there is
        # none), so it gets a small, tight margin; hop>=2 keeps the larger
        # margin this kind's own multi-segment arc-tracking already relies
        # on being safely outside every node it must clear.
        arc_margin = 18.0 if hops == 1 else 40.0
        arc_radius = radius + max_node_radius + arc_margin + 16.0 * parallel_index
        path_cmds: list[str] = []
        start_x = start_y = 0.0
        for hop in range(hops):
            angle_from = angle_si + hop * slot_sweep
            angle_to = angle_si + (hop + 1) * slot_sweep
            angle_c1 = angle_from + slot_sweep / 3
            angle_c2 = angle_from + slot_sweep * 2 / 3
            ctrl1 = (cx + arc_radius * math.cos(angle_c1), cy + arc_radius * math.sin(angle_c1))
            ctrl2 = (cx + arc_radius * math.cos(angle_c2), cy + arc_radius * math.sin(angle_c2))
            if hop == 0:
                # Project from the SOURCE node's own centre toward this
                # first segment's control point, landing exactly on that
                # node's own circle boundary at the angle the curve
                # actually leaves it from - same technique the single-
                # segment version always used.
                d1x, d1y = ctrl1[0] - cx1, ctrl1[1] - cy1
                dd1 = max(math.hypot(d1x, d1y), 1.0)
                seg_start_x, seg_start_y = cx1 + (d1x / dd1) * r1, cy1 + (d1y / dd1) * r1
                start_x, start_y = seg_start_x, seg_start_y
            else:
                seg_start_x, seg_start_y = prev_end_x, prev_end_y
            if hop == hops - 1:
                # Mirror that same projection for the TARGET node, nudged
                # by a per-edge landing angle whenever 2+ edges converge on
                # it (see `target_landing_total`'s own comment above).
                base_angle2 = math.atan2(ctrl2[1] - cy2, ctrl2[0] - cx2)
                total_t = target_landing_total.get(ti, 1)
                if total_t > 1:
                    seen_t = target_landing_seen.get(ti, 0)
                    target_landing_seen[ti] = seen_t + 1
                    base_angle2 += (seen_t - (total_t - 1) / 2.0) * _RADIAL_FLOW_LANDING_ANGLE_STEP
                seg_end_x = cx2 + r2 * math.cos(base_angle2)
                seg_end_y = cy2 + r2 * math.sin(base_angle2)
            else:
                # An intermediate waypoint between two ring-slots: placed
                # exactly ON the arc_radius circle, far outside every
                # node's own outer edge - never mistakable for a node.
                seg_end_x = cx + arc_radius * math.cos(angle_to)
                seg_end_y = cy + arc_radius * math.sin(angle_to)
            path_cmds.append(
                f"C{ctrl1[0]:.1f},{ctrl1[1]:.1f} {ctrl2[0]:.1f},{ctrl2[1]:.1f} {seg_end_x:.1f},{seg_end_y:.1f} "
            )
            prev_end_x, prev_end_y = seg_end_x, seg_end_y
        elements.append(
            f'<path d="M{start_x:.1f},{start_y:.1f} {"".join(path_cmds)}" '
            f'fill="none" stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
        )
        if edge.label.strip():
            key_entries.append(("", f"{labelled[si].label} → {labelled[ti].label}", edge.label.strip()))

    circle_svgs: list[str] = []
    for index, node in enumerate(labelled):
        nx, ny = positions[index]
        role = _process_role(node)
        colors = (
            _node_colors(node, role) if role in ("start", "end") else _cycling_color_bold(node, theme, index)
        )
        fill, stroke = colors
        svg, _used_radius = _circle_node(
            node.label, cx=nx, cy=ny, theme=theme, number=str(index + 1),
            fill=fill, stroke=stroke, min_radius=node_radius, font_size=RING_LABEL_SIZE,
            detail=node.detail, sizing=node_sizing[index],
        )
        circle_svgs.append(svg)
    elements.extend(circle_svgs)

    center_label = title.strip()
    if center_label:
        center_svg, _ = _circle_node(
            center_label, cx=cx, cy=cy, theme=theme, number="",
            fill=theme.surface_color, stroke=theme.border_color, min_radius=54.0, font_size=13.5,
            sizing=center_sizing,
        )
        elements.append(center_svg)

    bottom = cy + radius + max_node_radius + 40.0
    key_gap = 30.0
    numbered_entries = [(str(i + 1), n.label, n.detail) for i, n in enumerate(labelled)]
    key_elements, key_h = _key_table_rows(
        numbered_entries + key_entries, top=bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme,
    )
    elements.extend(key_elements)
    bottom += key_gap + key_h

    return elements, canvas_w, (bottom - top)


_DECISION_TREE_ROW_GAP = 70.0
_DECISION_TREE_COL_GAP = 24.0
# Clearly more than diagram_render_qa's own _DUPLICATE_LANDING_TOLERANCE
# (20px) - two convergent landings spaced this far apart read as visually
# distinct, never as one ambiguous overlapping arrowhead.
_DUPLICATE_LANDING_SPACING = 24.0


def _layout_decision_tree(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A cascading branching tree of decisions - each DECISION node (has
    outgoing edges) a diamond, each OUTCOME/leaf node (no outgoing edges) a
    rounded box - distinct from both `hierarchy` (a flat parent/child
    CATEGORISATION with no decision semantics, every node the same shape)
    and flow_chart's own single inline decision diamond (one branch point
    inside an otherwise linear procedure, not a whole cascading TREE of
    them). Reuses the exact same diamond/box drawing and sizing
    (_draw_diamond/_draw_process_box/_ideal_decision_box_size/
    _ideal_process_box_size) flow_chart already relies on - same "grow to
    fit, never truncate" guarantee, already proven. Rows are grouped by
    `level` (0 = root decision) and centred with the same two-pass
    "measure every row's real width first, THEN centre each row" fix
    _layout_hierarchy needed (a real, confirmed bug there: rows used to
    start flush-left instead of centred - this kind is built with that fix
    already in place, not needing it added later). A branch's own
    condition (edge.label - "Yes"/"No", a threshold) is never drawn on the
    connector line itself (this module's "no text on arrows" rule, kept
    consistent here) - it's a Key table row below instead: "If {label}:
    leads to {child}"."""
    if not nodes:
        return [], CANVAS_WIDTH, 0.0
    _, out_edges = _flow_degrees(nodes, edges)
    by_id = {n.id: n for n in nodes if n.id}

    def role_of(node: DiagramNode) -> str:
        override = node.role.strip().lower()
        if override in ("decision", "outcome"):
            return override
        return "decision" if out_edges.get(node.id) else "outcome"

    def size_of(node: DiagramNode, font_size: float) -> tuple[float, float]:
        return (
            _ideal_decision_box_size(node, font_size=font_size)
            if role_of(node) == "decision"
            else _ideal_process_box_size(node, font_size=font_size)
        )

    # The elbow routing below (trunk down, bus across, drop down per child)
    # draws each child's drop as ONE STRAIGHT LINE from the row right below
    # its source down to the child's own row, with zero awareness of
    # whatever else lives in any row it passes through on the way. That is
    # harmless when every edge steps exactly one level down, but an authored
    # `level` that SKIPS a row (a model-drawn tree with uneven branch depth
    # naturally does this - a shallow branch's outcome and a deep branch's
    # outcome often land on the same author-chosen row) makes that drop run
    # straight through an unrelated sibling's box in the skipped row, full
    # height - a real, confirmed `edge_crosses_node` bug (fuzz-tested: 79% of
    # randomized uneven-depth trees with a skipped level hit it; zero clean
    # trees that never skip a level did). Recomputing every node's level as
    # its longest path from a root - rather than trusting the author-supplied
    # value - guarantees a direct parent never has more than one empty row
    # between it and that child, the same "treat `level` as advisory, not
    # literal" philosophy the sibling-column sort just below already uses.
    _incoming: dict[str, list[str]] = {}
    for edge in edges:
        if edge.source and edge.target and edge.source != edge.target:
            _incoming.setdefault(edge.target, []).append(edge.source)
    _depth_cache: dict[str, int] = {}

    def _longest_path_depth(node_id: str, _path: frozenset[str] = frozenset()) -> int:
        if node_id in _depth_cache:
            return _depth_cache[node_id]
        parents = _incoming.get(node_id) or []
        if not parents or node_id in _path:
            depth = 0
        else:
            depth = 1 + max(_longest_path_depth(p, _path | {node_id}) for p in parents)
        _depth_cache[node_id] = depth
        return depth

    rows: dict[int, list[DiagramNode]] = {}
    for node in nodes:
        level = _longest_path_depth(node.id) if node.id else max(node.level, 0)
        rows.setdefault(level, []).append(node)
    levels = sorted(rows)

    # Group every row's nodes so each parent's own children sit in
    # CONTIGUOUS columns, ordered to match that parent's own left-to-right
    # position in the row above - a real, confirmed bug (PDF/visual-pipeline
    # audit, doc_81d0b1d44cae): `node.level` is author-supplied and this
    # function used to position a row purely in `spec.nodes`' own list
    # order, with no regard for which parent a node actually belongs to. An
    # authored spec that lists a level's nodes in narrative order rather
    # than per-subtree order (e.g. two sibling decisions' "first" outcomes
    # listed together, then both "second" outcomes) interleaves unrelated
    # hubs' children into the same row. The elbow-routing below draws one
    # shared horizontal "bus" per hub spanning from its own leftmost to
    # rightmost CHILD COLUMN - a bus that spans across a different hub's
    # children (sitting between them purely because of list order) either
    # overlaps that other hub's own bus (`shared_edge_segment`) or visually
    # crosses its trunk/drop line - reproduced directly: two sibling hubs
    # each with 2 children, listed interleaved, draws two buses that run
    # collinear and overlap for a real stretch. Sorting every level by
    # (parent's own column index in the level above, original relative
    # order among true siblings - a stable sort preserves this) before any
    # sizing/position math runs guarantees every hub's children are
    # adjacent columns, so its bus only ever spans its own family.
    parent_of: dict[str, str] = {}
    for edge in edges:
        if edge.target not in parent_of:
            parent_of[edge.target] = edge.source
    for level in levels[1:]:
        prior_index = {n.id: i for i, n in enumerate(rows[level - 1]) if n.id}
        fallback = len(prior_index)
        rows[level] = sorted(
            rows[level],
            key=lambda n: prior_index.get(parent_of.get(n.id, ""), fallback),
        )

    def _size_at(font_size: float) -> tuple[dict[int, list[tuple[float, float]]], dict[int, float], float]:
        row_sizes = {level: [size_of(n, font_size) for n in rows[level]] for level in levels}
        row_widths = {
            level: sum(w for w, _h in sizes) + _DECISION_TREE_COL_GAP * (len(sizes) - 1)
            for level, sizes in row_sizes.items()
        }
        max_row_width = max(row_widths.values(), default=0.0)
        canvas_w = max(max_row_width + 2 * MARGIN, CANVAS_WIDTH)
        return row_sizes, row_widths, canvas_w

    # Proactive shrink-to-fit, same stopping condition and loop shape as
    # _layout_network_mesh's own font-size loop (see its comment for the
    # full reasoning): an unbounded branching row (several sibling
    # decisions/outcomes at the same level, each already capped at
    # _MAX_DECISION_BOX_W/_MAX_PROCESS_BOX_W individually) can still sum to
    # a canvas wider than what stays readable once the page scales it down
    # to CONTENT_WIDTH - a real, confirmed case: a 3-way physics method
    # split pushed canvas_w to ~1005-1038px, scaling its 15px label text
    # down to ~9.6-9.9px, under the 11px floor, and this kind had no
    # mitigation at all (every OTHER wide-growing kind in this module -
    # network_mesh, hierarchy's row fan-out, concept_map's spoke placement -
    # already does this; decision_tree was the one gap). Shrinking every
    # row's font together (not just the offending row) keeps every level
    # visually consistent, exactly as network_mesh shrinks every node's
    # label together rather than just the outlier.
    font_size = STANDARD_FLOWCHART_LABEL_SIZE
    row_sizes, row_widths, canvas_w = _size_at(font_size)
    while canvas_w * _MIN_READABLE_PX > font_size * CONTENT_WIDTH and font_size > _RING_MIN_LABEL_SIZE:
        font_size = max(_RING_MIN_LABEL_SIZE, font_size * 0.92)
        row_sizes, row_widths, canvas_w = _size_at(font_size)

    outcome_palette = _cycling_palette(theme)
    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    # id -> (cx, top_y, bottom_y, own_box_width)
    positions: dict[str, tuple[float, float, float, float]] = {}
    key_entries: list[tuple[str, str, str]] = []
    outcome_index = 0
    y = top
    for level in levels:
        row_nodes = rows[level]
        sizes = row_sizes[level]
        row_w = row_widths[level]
        x = (canvas_w - row_w) / 2
        row_height = max((h for _w, h in sizes), default=0.0)
        for node, (w, h) in zip(row_nodes, sizes):
            role = role_of(node)
            node_cx = x + w / 2
            node_cy = y + h / 2
            if role == "decision":
                colors = _node_colors(node, "decision")
                svg = _draw_diamond(
                    node, cx=node_cx, cy=node_cy, width=w, height=h, theme=theme, colors=colors,
                    base_size=font_size, min_size=font_size,
                )
            else:
                if _HEX_RE.match(node.color.strip()):
                    stroke = node.color.strip()
                    colors = (_tint(stroke), stroke)
                else:
                    colors = outcome_palette[outcome_index % len(outcome_palette)]
                    outcome_index += 1
                svg = _draw_process_box(
                    node, cx=node_cx, cy=node_cy, width=w, height=h, theme=theme, colors=colors,
                    base_size=font_size, min_size=font_size,
                )
            elements.append(svg)
            if node.id:
                positions[node.id] = (node_cx, y, y + h, w)
            key_entries.append((str(len(key_entries) + 1), node.label, node.detail))
            x += w + _DECISION_TREE_COL_GAP
        y += row_height + _DECISION_TREE_ROW_GAP

    # Straight elbow routing (trunk down, bus across, drop down into each
    # child) - the standard decision-tree/org-chart connector. A curved
    # Bezier per edge used to bow into a wavy S-curve whenever a child sat
    # off-centre from its parent. Drawing one trunk+drop PER EDGE (rather
    # than grouped per parent) also used to draw the exact same vertical
    # segment twice whenever a decision had more than one child (both
    # edges share the same parent-bottom-to-mid_y run) - a real, confirmed
    # shared_edge_segment regression. Grouping by source draws that shared
    # trunk once, then a single horizontal bus to each child's own column,
    # then one unique drop per child - nothing ever retraced.
    edges_by_source: dict[str, list[DiagramEdge]] = {}
    for edge in edges:
        if edge.source in positions and edge.target in positions:
            edges_by_source.setdefault(edge.source, []).append(edge)

    # Two DIFFERENT decisions converging on the same shared outcome (a
    # legitimate, common pattern - "otherwise, see the fallback") is grouped
    # by SOURCE above, so each converging edge is drawn by a separate loop
    # iteration that has no idea another source ALSO lands on this exact
    # target - both ending up with an identical `child[0]` x, they drew the
    # exact same final drop segment (`shared_edge_segment`) landing at the
    # exact same point (`duplicate_arrowhead_side`, confirmed 0px apart).
    # Counting incoming edges per target up front and giving each one past
    # the first a distinct, symmetric x-offset along the target's own top
    # border - capped so it can never land outside the box - keeps every
    # convergent arrow visually distinct while still clearly entering the
    # same shared node, the standard flowchart convention for a merge.
    landing_total: dict[str, int] = {}
    for child_edges in edges_by_source.values():
        for edge in child_edges:
            landing_total[edge.target] = landing_total.get(edge.target, 0) + 1
    landing_seen: dict[str, int] = {}

    for source_id, child_edges in edges_by_source.items():
        parent = positions[source_id]
        children = [(edge, positions[edge.target]) for edge in child_edges]
        mid_y = (parent[2] + min(child[1] for _, child in children)) / 2
        trunk_x = parent[0]
        elements.append(
            f'<line x1="{trunk_x:.1f}" y1="{parent[2]:.1f}" x2="{trunk_x:.1f}" y2="{mid_y:.1f}" '
            f'stroke="{theme.accent_color}" stroke-width="2"/>'
        )
        if len(children) > 1:
            xs = [trunk_x] + [child[0] for _, child in children]
            elements.append(
                f'<line x1="{min(xs):.1f}" y1="{mid_y:.1f}" x2="{max(xs):.1f}" y2="{mid_y:.1f}" '
                f'stroke="{theme.accent_color}" stroke-width="2"/>'
            )
        for edge, child in children:
            total = landing_total.get(edge.target, 1)
            land_x = child[0]
            if total > 1:
                idx = landing_seen.get(edge.target, 0)
                landing_seen[edge.target] = idx + 1
                spacing = min(_DUPLICATE_LANDING_SPACING, child[3] / total)
                land_x += (idx - (total - 1) / 2) * spacing
            elements.append(
                f'<path d="M{child[0]:.1f},{mid_y:.1f} L{land_x:.1f},{mid_y:.1f} '
                f'L{land_x:.1f},{child[1] - 2:.1f}" '
                f'fill="none" stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
            )
            if edge.label.strip() and edge.target in by_id:
                child_label = by_id[edge.target].label.strip()
                key_entries.append(
                    ("", f"If {edge.label.strip()}", f"leads to “{child_label}”", edge.label.strip())
                )

    bottom = y - _DECISION_TREE_ROW_GAP
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, canvas_w, (bottom + key_gap + key_h - top)


_FISHBONE_BONE_RISE = 85.0
_FISHBONE_BONE_LEAN = 45.0
_FISHBONE_MIN_CAUSE_W = 140.0
_FISHBONE_MIN_CAUSE_H = 60.0


def _ideal_fishbone_cause_size(node: DiagramNode) -> tuple[float, float]:
    """Same grow-to-fit, never-truncate wrap logic as
    _ideal_process_box_size, but with a SMALLER minimum width - a cause
    CATEGORY name ("People", "Process", "Equipment") is conventionally
    much shorter than a flow_chart action step's own label, and a
    fishbone's own canvas grows wider per category (more categories need
    more spine length - see _layout_fishbone's own docstring on why), so
    reusing the generic 220px floor tuned for longer step phrases made a
    realistic 4-6 category "6M" fishbone (the standard template - Man,
    Machine, Material, Method, Measurement, Environment) shrink past the
    page's own readability floor sooner than it needed to."""
    label = node.label.strip() or "—"
    font_size = _scaled_font_size(STANDARD_FLOWCHART_LABEL_SIZE)
    lines = _wrap(label, font_size=font_size, width=220.0, max_lines=999, bold=True) or [label]
    longest = max(len(line) for line in lines)
    line_w = longest * font_size * _BOLD_RATIO
    text_h = len(lines) * font_size * LINE_HEIGHT
    width = max(_FISHBONE_MIN_CAUSE_W, (line_w + 28.0) / 0.85)
    height = max(_FISHBONE_MIN_CAUSE_H, (text_h + 20.0) / 0.7)
    return width, height


def _layout_fishbone(nodes: list[DiagramNode], *, theme: TemplateTheme, top: float) -> tuple[list[str], float, float]:
    """A root-cause-analysis ("Ishikawa"/fishbone) diagram: a horizontal
    spine pointing at the EFFECT box on the right (`nodes[0]`), with one
    diagonal "bone" per CAUSE CATEGORY (every other node), alternating
    above/below the spine, each leaning toward the tail (the classic
    fishbone silhouette). A category's own sub-causes are never crammed
    into its small label box - they're `node.detail` (a comma/semicolon-
    separated list reads well), shown in full in the Key table below,
    same rule as every kind in this module. Reuses _draw_process_box/
    _ideal_process_box_size - the exact same grow-to-fit, never-truncate
    box flow_chart/decision_tree already rely on - for both the head and
    every category box.

    Consecutive SAME-ROW category boxes (index i and i+2, both above or
    both below) are only 2 attach-slots apart, not 1 - a real, confirmed
    bug: evenly dividing a FIXED spine length by node count let two
    same-row boxes' real widths (which grow past the 220px minimum for a
    longer category name) overlap each other, since the fixed division
    never checked against the boxes' own actual size. The spine's own
    length now grows (same "grow the canvas, don't shrink the content"
    rule every other kind in this module follows) to guarantee each
    slot's own width clears the widest category box, however many
    categories or however long their names are."""
    if len(nodes) < 2:
        return [], CANVAS_WIDTH, 0.0
    head, causes = nodes[0], nodes[1:]
    count = len(causes)

    head_w, head_h = _ideal_process_box_size(head)
    cause_sizes = [_ideal_fishbone_cause_size(n) for n in causes]
    max_cause_w = max((w for w, _h in cause_sizes), default=0.0)
    max_cause_h = max((h for _, h in cause_sizes), default=0.0)

    # Two same-row boxes sit 2 slots apart - for their real widths to
    # clear each other (plus a visible gap), each slot needs at least
    # half that combined width.
    slot_spacing = max_cause_w / 2 + 30.0
    spine_span = slot_spacing * (count + 1)
    canvas_w = max(CANVAS_WIDTH, spine_span + head_w + 2 * MARGIN + 40.0)

    spine_y = top + _FISHBONE_BONE_RISE + max_cause_h / 2 + 10.0
    head_cx = canvas_w - MARGIN - head_w / 2
    spine_right = head_cx - head_w / 2
    spine_left = spine_right - spine_span
    attach_xs = [spine_left + slot_spacing * (i + 1) for i in range(count)]

    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    elements.append(
        f'<line x1="{spine_left:.1f}" y1="{spine_y:.1f}" x2="{spine_right:.1f}" y2="{spine_y:.1f}" '
        f'stroke="{theme.accent_color}" stroke-width="2.5" marker-end="url(#diagram-arrow)"/>'
    )

    palette = _cycling_palette(theme)
    key_entries: list[tuple[str, str, str]] = [("", head.label, head.detail)]
    for index, (node, (w, h)) in enumerate(zip(causes, cause_sizes)):
        above = index % 2 == 0
        attach_x = attach_xs[index]
        box_cx = max(attach_x - _FISHBONE_BONE_LEAN, MARGIN + w / 2)
        box_cy = spine_y - _FISHBONE_BONE_RISE if above else spine_y + _FISHBONE_BONE_RISE
        # A real, confirmed bug (the same class already found and fixed in
        # _layout_network_mesh): the bone line used to start at the box's
        # own CENTRE, not its edge - its first several sample points were
        # then, by construction, inside the box it was drawn from.
        # _ray_box_exit finds the box's real boundary along the direction
        # toward the attach point instead.
        dx, dy = attach_x - box_cx, spine_y - box_cy
        dist = max(math.hypot(dx, dy), 1.0)
        start_x, start_y = _ray_box_exit(box_cx, box_cy, dx / dist, dy / dist, w / 2, h / 2)
        elements.append(
            f'<line x1="{start_x:.1f}" y1="{start_y:.1f}" x2="{attach_x:.1f}" y2="{spine_y:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="2"/>'
        )
        fill, stroke = palette[index % len(palette)]
        elements.append(_draw_process_box(node, cx=box_cx, cy=box_cy, width=w, height=h, theme=theme, colors=(fill, stroke)))
        key_entries.append((str(index + 1), node.label, node.detail))

    elements.append(_draw_process_box(head, cx=head_cx, cy=spine_y, width=head_w, height=head_h, theme=theme, colors=_flow_role_colors("end")))

    bottom = spine_y + _FISHBONE_BONE_RISE + max_cause_h / 2 + 20.0
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, canvas_w, (bottom + key_gap + key_h - top)


# --- layered_diagram: two visual styles -----------------------------------
#
# Diagram-variety fix (client-confirmed complaint, same one that already
# gave flow_chart/smart_art their own alternate styles): a `layered_diagram`
# always drew as `_layout_layered_bands`'s full-width flat rectangles.
# `_render_diagram_svg`'s own dispatch now also offers `_layout_layered_
# disks` - a vertical tower of flattened "disc" layers with side captions,
# the real presentation-software "layered stack" SmartArt look - picked
# deterministically per diagram (see `_layered_diagram_style`), so the SAME
# spec always renders the SAME way while DIFFERENT diagrams across a course
# naturally land on different looks.
def _layered_diagram_style(spec_key: str) -> str:
    """"bands" (the original `_layout_layered_bands`), "disks" (the
    stacked-cylinder `_layout_layered_disks`) or "rings" (the concentric-
    ring `_layout_layered_rings`) for a `layered_diagram` - deterministic
    (a sha256 digest of the diagram's own title + node labels, never
    Python's randomized `hash()`, which differs between process restarts
    and would make the SAME content's look flicker across re-renders)."""
    digest = hashlib.sha256(spec_key.encode("utf-8")).digest()
    return ("disks", "bands", "rings")[digest[0] % 3]


_DISK_W = 170.0
_DISK_ELLIPSE_RATIO = 0.26
_DISK_MIN_H = 64.0
_DISK_CAPTION_GAP = 56.0
_DISK_LABEL_SIZE = 17.0
_DISK_DETAIL_SIZE = 15.0
_DISK_BULLET_R = 6.0


def _layout_layered_disks(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """A vertical tower of flattened "disc" layers (a rounded body + a
    flattened ellipse "lid", the standard flattened-cylinder SVG trick) down
    the left side, each layer's own caption (a colour-matched bullet, bold
    heading, wrapped detail) lined up beside it on the right and joined by a
    short leader line - the real presentation-software "layered stack"
    SmartArt look, visually distinct from `_layout_layered_bands`'s own
    full-width flat rectangles (see this kind's own style-rotation comment
    above). Every disc shares the SAME height - the tallest caption's own
    needed height, plus padding - a uniform stack of blocks, the same "every
    row/tile shares the tallest one's size" rule this module's own grid
    styles (`_layout_icon_grid`/`_layout_process_step_cards`) already
    follow, rather than a disc per layer sized to its own (possibly much
    shorter) caption, which would make the tower's own pucks visibly uneven.

    The lid ellipses are bare decorative shapes (no `diagram-box`/`diagram-
    icon` class, needing neither - see `_edge_segments`'s own docstring: a
    bare `<ellipse>` is never read by any geometry scan in app.services.
    diagram_render_qa, the same reason this module leaves a bare `<circle>`
    sheen overlay unclassed elsewhere) that deliberately straddle the seam
    between consecutive discs, exactly like a real stack of pucks; only each
    disc's own body `rect` carries `class="diagram-box"`, so this never
    confuses the node_overlap check into comparing a lid against its own
    neighbour's body."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    label_size = _scaled_font_size(_DISK_LABEL_SIZE)
    detail_size = _scaled_font_size(_DISK_DETAIL_SIZE)
    caption_x = MARGIN + _DISK_W + _DISK_CAPTION_GAP
    caption_w = CANVAS_WIDTH - MARGIN - caption_x
    palette = _cycling_palette(theme)

    # Measure every caption's own text height up front (same "measure, then
    # place" order every other variable-height stack in this module
    # follows) so the uniform disc height can be set to fit the TALLEST one.
    item_lines: list[tuple[list[str], list[str]]] = []
    item_text_h: list[float] = []
    for node in nodes:
        label_lines = _wrap(node.label, font_size=label_size, width=caption_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=caption_w, max_lines=999)
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        item_lines.append((label_lines, detail_lines))
        item_text_h.append(text_h)

    disc_h = max(_DISK_MIN_H, max(item_text_h, default=0.0) + 28.0)
    ellipse_ry = disc_h * _DISK_ELLIPSE_RATIO
    disc_cx = MARGIN + _DISK_W / 2

    elements: list[str] = []
    y = top
    for index, node in enumerate(nodes):
        label_lines, detail_lines = item_lines[index]
        own_text_h = item_text_h[index]
        _pastel_fill, stroke = palette[index % len(palette)]
        fill = stroke
        cy = y + disc_h / 2
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}"
        parts = [f"<title>{escape(tooltip)}</title>"]
        # The node's real `diagram-box` hit-box spans this whole row - disc
        # AND its caption both - rather than just the disc shape: the
        # caption sits well to the disc's right (the "leader line to a
        # side caption" look this style is going for), and app.services.
        # diagram_render_qa's text_overflow_issues checks every text
        # element in this `diagram-node` group against ITS OWN `diagram-
        # box` shape's right edge - keying that box to only the disc (170px
        # wide) would flag the caption text hundreds of px past a "right
        # edge" that was never meant to contain it. Invisible (opacity 0,
        # the same `_layout_gauge_chart`/`_layout_smart_art_stems` hit-box
        # trick) because the VISIBLE disc shape below is deliberately only
        # as wide as the disc itself.
        # Inset by 1px top/bottom - consecutive discs sit perfectly flush
        # (the real stacked-cylinder look), and app.services.diagram_
        # render_qa's own node_overlap check has no float-rounding
        # tolerance of its own (a confirmed real false positive: two
        # flush rows' own y-boundaries, computed via repeated `y +=
        # disc_h` float addition, landed 0.1px apart instead of exactly
        # touching) - this keeps every row's real hit-box a hair short of
        # its neighbour's instead.
        parts.append(
            f'<rect class="diagram-box" x="{MARGIN:.1f}" y="{y + 1.0:.1f}" width="{CANVAS_WIDTH - 2 * MARGIN:.1f}" '
            f'height="{disc_h - 2.0:.1f}" fill="{theme.surface_color}" opacity="0"/>'
        )
        parts.append(
            f'<rect x="{MARGIN:.1f}" y="{y:.1f}" width="{_DISK_W:.1f}" height="{disc_h:.1f}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )
        parts.append(
            f'<ellipse cx="{disc_cx:.1f}" cy="{y:.1f}" rx="{_DISK_W / 2:.1f}" ry="{ellipse_ry:.1f}" '
            f'fill="{_tint(fill, toward_white=0.3)}" stroke="{stroke}" stroke-width="2"/>'
        )
        if index == count - 1:
            parts.append(
                f'<ellipse cx="{disc_cx:.1f}" cy="{y + disc_h:.1f}" rx="{_DISK_W / 2:.1f}" ry="{ellipse_ry:.1f}" '
                f'fill="{_tint(fill, toward_white=0.12)}" stroke="{stroke}" stroke-width="2"/>'
            )
        # class="diagram-icon" (not a real connector): it runs from this
        # SAME item's disc to this SAME item's own caption, entirely inside
        # the invisible hit-box rect above - without this class, app.
        # services.diagram_render_qa's edge-vs-node scan (which treats any
        # bare <line> as a connector) flags every leader line as "crossing"
        # its own item's box, the same confirmed false positive already
        # solved for `_layout_smart_art_stems`'s own stem line (see its
        # comment above).
        parts.append(
            f'<line class="diagram-icon" x1="{MARGIN + _DISK_W:.1f}" y1="{cy:.1f}" x2="{caption_x - 14.0:.1f}" y2="{cy:.1f}" '
            f'stroke="{stroke}" stroke-width="2"/>'
        )
        parts.append(f'<circle cx="{MARGIN + _DISK_W:.1f}" cy="{cy:.1f}" r="4" fill="{stroke}"/>')

        text_top = cy - own_text_h / 2
        bullet_cy = text_top + label_size * 0.4
        parts.append(f'<circle cx="{caption_x + _DISK_BULLET_R:.1f}" cy="{bullet_cy:.1f}" r="{_DISK_BULLET_R:.1f}" fill="{stroke}"/>')
        text_x = caption_x + 2 * _DISK_BULLET_R + 10.0
        label_svg, label_h = _text(
            text_x, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
            color=theme.text_color, font_family=theme.font_family, anchor="start",
        )
        parts.append(label_svg)
        if detail_lines:
            detail_svg, _ = _text(
                caption_x, text_top + label_h + 6.0 + detail_size * 0.85, detail_lines, font_size=detail_size,
                weight=400, color=theme.muted_color, font_family=theme.font_family, anchor="start",
            )
            parts.append(detail_svg)
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        y += disc_h

    return elements, (y - top)


_RING_MIN_RADIUS = 48.0
_RING_RADIUS_STEP = 26.0
_RING_CAPTION_GAP = 40.0
_RING_MIN_ROW_H = 60.0
_RING_LABEL_SIZE = 17.0
_RING_DETAIL_SIZE = 15.0
_RING_FAN_SPREAD = 65.0  # leader lines fan across +/- this many degrees of "due right" (90deg in _polar's convention)


def _layout_layered_rings(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """A concentric-ring "onion" stack - `nodes[0]` the outermost/largest
    ring, `nodes[-1]` the innermost/smallest - painted back-to-front
    exactly like `_layout_nested_circles` (a later, smaller, differently-
    coloured circle drawn fully on top of the previous one automatically
    reads as a ring around it), but with THIS module's "leader line to an
    external caption" presentation (see `_layout_layered_disks`'s own
    caption convention) instead of nested_circles' own in-band label +
    Key table - a third, visually distinct way to present the same
    layered_diagram content (see `_layered_diagram_style`).

    The ring circles themselves are deliberately bare decoration (no
    `diagram-box` class - same reasoning `_layout_layered_disks`'s own lid
    ellipses already document: a later ring is SUPPOSED to cover most of
    the previous one, by design, not a layout bug). Each item's real hit-
    box is instead its own non-overlapping caption ROW (full canvas width,
    1px-inset top/bottom against float-rounding, same convention
    `_layout_layered_disks` already uses) - this sidesteps the concentric
    shapes' own unavoidable bounding-box overlap entirely, rather than
    needing a kind-level `_OVERLAP_EXEMPT_KINDS` entry (which would also
    blind the overlap check for this kind's other two, genuinely-
    non-overlapping styles)."""
    count = len(nodes)
    if count == 0:
        return [], 0.0

    label_size = _scaled_font_size(_RING_LABEL_SIZE)
    detail_size = _scaled_font_size(_RING_DETAIL_SIZE)
    outer_r = _RING_MIN_RADIUS + (count - 1) * _RING_RADIUS_STEP
    circle_cx = MARGIN + outer_r
    caption_x = MARGIN + 2 * outer_r + _RING_CAPTION_GAP
    caption_w = CANVAS_WIDTH - MARGIN - caption_x
    palette = _cycling_palette(theme)

    item_lines: list[tuple[list[str], list[str]]] = []
    item_text_h: list[float] = []
    for node in nodes:
        label_lines = _wrap(node.label, font_size=label_size, width=caption_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=caption_w, max_lines=999)
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        item_lines.append((label_lines, detail_lines))
        item_text_h.append(text_h)

    row_h = max(_RING_MIN_ROW_H, max(item_text_h, default=0.0) + 24.0)
    content_h = max(count * row_h, 2 * outer_r)
    circle_cy = top + content_h / 2
    rows_top = top + (content_h - count * row_h) / 2

    elements: list[str] = []
    for index, node in enumerate(nodes):
        r = outer_r - index * _RING_RADIUS_STEP
        _pastel_fill, stroke = palette[index % len(palette)]
        elements.append(f'<circle cx="{circle_cx:.1f}" cy="{circle_cy:.1f}" r="{r:.1f}" fill="{stroke}" stroke="{theme.surface_color}" stroke-width="2"/>')

    for index, node in enumerate(nodes):
        label_lines, detail_lines = item_lines[index]
        own_text_h = item_text_h[index]
        _pastel_fill, stroke = palette[index % len(palette)]
        row_y = rows_top + index * row_h
        row_cy = row_y + row_h / 2
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}"
        parts = [f"<title>{escape(tooltip)}</title>"]
        parts.append(
            f'<rect class="diagram-box" x="{MARGIN:.1f}" y="{row_y + 1.0:.1f}" width="{CANVAS_WIDTH - 2 * MARGIN:.1f}" '
            f'height="{row_h - 2.0:.1f}" fill="{theme.surface_color}" opacity="0"/>'
        )
        r_mid = max(outer_r - (index + 0.5) * _RING_RADIUS_STEP, 4.0)
        angle = 90.0 if count == 1 else 90.0 - _RING_FAN_SPREAD + index * (2 * _RING_FAN_SPREAD / (count - 1))
        lx, ly = _polar(circle_cx, circle_cy, r_mid, angle)
        # class="diagram-icon" (not a real connector): see
        # `_layout_layered_disks`'s own identical leader-line comment above
        # - this runs from this item's own ring band to this item's own
        # caption row, inside this item's own invisible hit-box.
        parts.append(
            f'<line class="diagram-icon" x1="{lx:.1f}" y1="{ly:.1f}" x2="{caption_x - 14.0:.1f}" y2="{row_cy:.1f}" '
            f'stroke="{stroke}" stroke-width="2"/>'
        )
        parts.append(f'<circle cx="{caption_x - 14.0:.1f}" cy="{row_cy:.1f}" r="4" fill="{stroke}"/>')

        text_top = row_cy - own_text_h / 2
        label_svg, label_h = _text(
            caption_x, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
            color=stroke, font_family=theme.font_family, anchor="start",
        )
        parts.append(label_svg)
        if detail_lines:
            detail_svg, _ = _text(
                caption_x, text_top + label_h + 6.0 + detail_size * 0.85, detail_lines, font_size=detail_size,
                weight=400, color=theme.muted_color, font_family=theme.font_family, anchor="start",
            )
            parts.append(detail_svg)
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')

    return elements, content_h


_LAYERED_BAND_MIN_H = 60.0
_LAYERED_BAND_GAP = 6.0


def _layout_layered_bands(nodes: list[DiagramNode], *, theme: TemplateTheme, top: float) -> tuple[list[str], float]:
    """A flat stack of EQUAL-width horizontal layers (the OSI networking
    model, geological strata, "layers of a system architecture") - deliberately
    distinct from `pyramid`, which TAPERS (narrow apex to wide base,
    showing a hierarchy of IMPORTANCE/scale). Every band here is the same
    full width - the only thing that matters is stacking ORDER, not size.
    Each band's own height grows to fit its label (never truncates, same
    rule as every kind in this module); `node.detail`, when set, is a Key
    table row below rather than crammed into the band itself."""
    count = len(nodes)
    if count == 0:
        return [], 0.0
    band_w = CANVAS_WIDTH - 2 * MARGIN
    palette = _cycling_palette(theme)
    elements: list[str] = []
    key_entries: list[tuple[str, str, str]] = []
    y = top
    for index, node in enumerate(nodes):
        label = node.label.strip() or "—"
        lines = _wrap(label, font_size=STANDARD_FLOWCHART_LABEL_SIZE, width=band_w * 0.85, max_lines=999, bold=True)
        text_h = len(lines) * STANDARD_FLOWCHART_LABEL_SIZE * LINE_HEIGHT
        band_h = max(_LAYERED_BAND_MIN_H, (text_h + 24.0) / 0.7)
        fill, stroke = palette[index % len(palette)]
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        parts.append(
            f'<rect class="diagram-box" x="{MARGIN:.1f}" y="{y:.1f}" width="{band_w:.1f}" height="{band_h:.1f}" '
            f'rx="6" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )
        parts.append(
            _fit_boxed_text(
                CANVAS_WIDTH / 2, y + band_h / 2, node.label, width=band_w * 0.85, height=band_h * 0.7,
                color=theme.text_color, theme=theme, base_size=STANDARD_FLOWCHART_LABEL_SIZE, min_size=10.0,
            )
        )
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        key_entries.append((str(index + 1), node.label, node.detail))
        y += band_h + _LAYERED_BAND_GAP

    bottom = y - _LAYERED_BAND_GAP
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(key_entries, top=bottom + key_gap, width=band_w, theme=theme)
    elements.extend(key_elements)
    return elements, (bottom + key_gap + key_h - top)


_GANTT_LABEL_COL_W = 190.0
_GANTT_ROW_H = 44.0
_GANTT_ROW_GAP = 10.0
GANTT_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
_GANTT_AXIS_LABEL_SIZE = 16.0  # diagram-correctness audit: raised to clear this module's own >=12px post-scale detail-line target (raw >=15.9)


def _layout_gantt_chart(nodes: list[DiagramNode], *, theme: TemplateTheme, top: float) -> tuple[list[str], float]:
    """A project-schedule chart - one row per task, a task NAME in the
    left column and a DURATION BAR in the chart area to the right,
    positioned and sized by `node.gantt_start`/`node.gantt_duration` (a
    relative time unit - day/week/sprint - never a literal calendar date).
    Distinct from `timeline` (single POINT-IN-TIME milestones on an axis)
    - this kind's whole point is showing tasks that span a RANGE, often
    overlapping with each other, the standard project-management view.
    Tick gridlines mark every whole time unit across the full
    start..(start+duration) range actually used, auto-scaled to fit."""
    count = len(nodes)
    if count == 0:
        return [], 0.0
    starts = [max(n.gantt_start, 0.0) for n in nodes]
    durations = [max(n.gantt_duration, 0.1) for n in nodes]
    ends = [s + d for s, d in zip(starts, durations)]
    span = max(max(ends, default=1.0), 1.0)

    chart_left = MARGIN + _GANTT_LABEL_COL_W + 16.0
    chart_right = CANVAS_WIDTH - MARGIN
    chart_w = max(chart_right - chart_left, 100.0)
    unit_w = chart_w / span

    # Each row's own height grows to fit its task label (never a fixed
    # height a long name could overflow into the row below - the same
    # "measure every real line count before laying anything out" rule
    # fishbone/chevron/staircase already needed after a confirmed bug) -
    # the bar itself stays a fixed, modest height regardless, vertically
    # centred within whatever its own row ends up being.
    label_lines_per_row: list[list[str]] = []
    row_heights: list[float] = []
    for node in nodes:
        lines = _wrap(
            node.label.strip() or "—", font_size=GANTT_LABEL_SIZE, width=_GANTT_LABEL_COL_W, max_lines=999,
            bold=True,
        )
        label_lines_per_row.append(lines)
        text_h = len(lines) * GANTT_LABEL_SIZE * LINE_HEIGHT
        row_heights.append(max(_GANTT_ROW_H, text_h + 16.0))

    axis_top = top + 6.0
    rows_top = axis_top + _GANTT_AXIS_LABEL_SIZE + 14.0
    rows_bottom = rows_top + sum(row_heights) + _GANTT_ROW_GAP * (count - 1)
    elements: list[str] = []
    # One gridline per whole time unit - a plain, recessive reference grid,
    # the standard Gantt convention, never a label-bearing element itself.
    tick_count = math.ceil(span) + 1
    for tick in range(tick_count):
        tx = chart_left + tick * unit_w
        if tx > chart_right + 1.0:
            break
        elements.append(
            f'<line x1="{tx:.1f}" y1="{rows_top:.1f}" x2="{tx:.1f}" y2="{rows_bottom:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="1" opacity="0.6"/>'
        )
        elements.append(_centered_text(
            tx, axis_top + _GANTT_AXIS_LABEL_SIZE, str(tick), color=theme.muted_color, theme=theme,
            size=_GANTT_AXIS_LABEL_SIZE, weight=500,
        ))

    palette = _cycling_palette(theme)
    key_entries: list[tuple[str, str, str]] = []
    y = rows_top
    for index, node in enumerate(nodes):
        row_h = row_heights[index]
        row_cy = y + row_h / 2
        label_lines = label_lines_per_row[index]
        label_svg, _h = _text(
            MARGIN, row_cy - (len(label_lines) - 1) * GANTT_LABEL_SIZE * LINE_HEIGHT / 2 + GANTT_LABEL_SIZE * 0.3,
            label_lines, font_size=GANTT_LABEL_SIZE, weight=600, color=theme.text_color,
            font_family=theme.font_family, anchor="start",
        )
        elements.append(label_svg)

        bar_x = chart_left + starts[index] * unit_w
        bar_w = max(durations[index] * unit_w, 6.0)
        bar_h = min(_GANTT_ROW_H - 12.0, row_h - 12.0)
        fill, stroke = palette[index % len(palette)]
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        title = f"<title>{escape(tooltip)}</title>" if tooltip else ""
        elements.append(
            f'<g class="diagram-node" tabindex="0" role="group">{title}'
            f'<rect class="diagram-box" x="{bar_x:.1f}" y="{row_cy - bar_h / 2:.1f}" width="{bar_w:.1f}" '
            f'height="{bar_h:.1f}" rx="6" fill="{fill}" stroke="{stroke}" stroke-width="2"/></g>'
        )
        key_entries.append((str(index + 1), node.label, node.detail))
        y += row_h + _GANTT_ROW_GAP

    bottom = y - _GANTT_ROW_GAP
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=bottom + key_gap, width=CANVAS_WIDTH - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, (bottom + key_gap + key_h - top)


# ---------------------------------------------------------------------------
# 10 new kinds (reference-deck additions) - each confirmed as a recurring,
# structurally distinct pattern in Infographics_template.pptx with no
# existing-kind duplicate; see the approved plan's own evidence table.
# ---------------------------------------------------------------------------

_DONUT_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)


def _layout_donut_segments(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    """A thick ring cut into one equal-width coloured arc band per node,
    with the label on a short leader line outside the ring - categories
    that together make up one whole (a framework's pillars, a budget's
    categories), never a sequence (see RELATIONSHIP_KINDS). Unlike `cycle`
    (nodes-on-a-ring connected by arrows), this fills the ring itself as a
    proportional band - the deck's own recurring "doughnut" motif."""
    count = len(nodes)
    if count == 0:
        return [], 0.0
    radius_outer = 190.0
    radius_inner = 112.0
    cx = CANVAS_WIDTH / 2
    cy = top + radius_outer + 20.0
    palette = _cycling_palette(theme)
    elements: list[str] = []
    sweep = 360.0 / count
    for index, node in enumerate(nodes):
        start = index * sweep
        end = start + sweep
        fill, stroke = palette[index % len(palette)]
        path = _donut_wedge_path(cx, cy, radius_inner, radius_outer, start, end)
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        title = f"<title>{escape(tooltip)}</title>" if tooltip else ""
        elements.append(
            f'<g class="diagram-node" tabindex="0" role="group">{title}'
            f'<path class="diagram-box" d="{path}" fill="{fill}" stroke="{stroke}" stroke-width="2"/></g>'
        )
        mid_angle = start + sweep / 2
        lx, ly = _polar(cx, cy, radius_outer + 32.0, mid_angle)
        ex, ey = _polar(cx, cy, radius_outer + 2.0, mid_angle)
        elements.append(
            f'<line x1="{ex:.1f}" y1="{ey:.1f}" x2="{lx:.1f}" y2="{ly:.1f}" stroke="{stroke}" stroke-width="1.5"/>'
        )
        anchor = "start" if math.sin(math.radians(mid_angle)) >= 0 else "end"
        label_x = lx + (8.0 if anchor == "start" else -8.0)
        elements.append(
            _anchored_label(
                label_x, ly + 5.0, node.label, width=170.0, color=theme.text_color, theme=theme,
                size=_DONUT_LABEL_SIZE, weight=700, max_lines=2, anchor=anchor,
            )
        )
    bottom = cy + radius_outer + 60.0
    return elements, bottom - top


_PIE_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)


def _layout_pie_wedge(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    """A full circle cut into one wedge per node - the classic "parts of a
    whole" pie chart, with no existing equivalent (`cycle` is nodes on a
    ring, not a filled sector; `donut_segments` keeps an open centre, this
    doesn't). Reuses `_donut_wedge_path` with `r_inner=0`."""
    count = len(nodes)
    if count == 0:
        return [], 0.0
    radius = 190.0
    cx = CANVAS_WIDTH / 2
    cy = top + radius + 20.0
    palette = _cycling_palette(theme)
    elements: list[str] = []
    sweep = 360.0 / count
    for index, node in enumerate(nodes):
        start = index * sweep
        end = start + sweep
        fill, stroke = palette[index % len(palette)]
        path = _donut_wedge_path(cx, cy, 0.0, radius, start, end)
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        title = f"<title>{escape(tooltip)}</title>" if tooltip else ""
        elements.append(
            f'<g class="diagram-node" tabindex="0" role="group">{title}'
            f'<path class="diagram-box" d="{path}" fill="{fill}" stroke="{stroke}" stroke-width="2"/></g>'
        )
        mid_angle = start + sweep / 2
        lx, ly = _polar(cx, cy, radius * 0.62, mid_angle)
        chord = 2 * radius * 0.62 * math.sin(math.radians(min(sweep, 180.0) / 2))
        elements.append(
            _fit_boxed_text(
                lx, ly, node.label, width=max(chord * 0.92, 50.0), height=90.0,
                color=theme.text_color, theme=theme, base_size=_PIE_LABEL_SIZE, min_size=10.5, weight=700,
            )
        )
    bottom = cy + radius + 40.0
    return elements, bottom - top


_ORBIT_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)


def _layout_orbit_diagram(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    """Concentric ring outlines around a central hub, one node "docked" on
    each ring - a central concept with layers of increasingly distant
    related ideas/categories. Unlike `radial_mindmap` (plain spokes, no
    ring/distance meaning), the ring itself carries the "how far from the
    centre" meaning here."""
    count = len(nodes)
    if count == 0:
        return [], 0.0
    hub_radius = 70.0
    ring_gap = 55.0
    node_r = 27.0
    cx = CANVAS_WIDTH / 2
    max_ring = hub_radius + ring_gap * count
    cy = top + max_ring + node_r + 20.0
    elements: list[str] = []
    for i in range(1, count + 1):
        r = hub_radius + ring_gap * i
        elements.append(
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="none" '
            f'stroke="{theme.border_color}" stroke-width="1.5" stroke-dasharray="4 5"/>'
        )
    elements.append(
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{hub_radius:.1f}" fill="{theme.accent_soft}" '
        f'stroke="{theme.accent_color}" stroke-width="2.5"/>'
    )
    palette = _cycling_palette(theme)
    golden_angle = 137.5  # spreads nodes around their own rings so no two share an angle
    for index, node in enumerate(nodes):
        r = hub_radius + ring_gap * (index + 1)
        angle = (index * golden_angle) % 360
        nx, ny = _polar(cx, cy, r, angle)
        fill, stroke = palette[index % len(palette)]
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        title = f"<title>{escape(tooltip)}</title>" if tooltip else ""
        # Stopped at the hub's own edge and the node's own edge (radius r -
        # node_r, along the same angle) rather than running all the way to
        # either centre - a spoke ending AT a node's centre necessarily
        # samples points INSIDE that node's own circle, which app.services.
        # diagram_render_qa's edge_crosses_node check (correctly) reads as
        # a connector straying into a node, not as "reaching" it.
        spoke_x1, spoke_y1 = _polar(cx, cy, hub_radius, angle)
        spoke_x2, spoke_y2 = _polar(cx, cy, r - node_r, angle)
        elements.append(
            f'<line x1="{spoke_x1:.1f}" y1="{spoke_y1:.1f}" x2="{spoke_x2:.1f}" y2="{spoke_y2:.1f}" '
            f'stroke="{stroke}" stroke-width="1.5" stroke-dasharray="2 4" opacity="0.6"/>'
        )
        elements.append(
            f'<g class="diagram-node" tabindex="0" role="group">{title}'
            f'<circle class="diagram-box" cx="{nx:.1f}" cy="{ny:.1f}" r="{node_r:.1f}" fill="{stroke}" '
            f'stroke="#ffffff" stroke-width="2.5"/>'
            + _fit_boxed_text(
                nx, ny, str(index + 1), width=node_r * 1.3, height=node_r * 1.3,
                color="#ffffff", theme=theme, base_size=15.0, min_size=11.0, weight=800,
            )
            + "</g>"
        )
        label_r = r + node_r + 16.0
        lx, ly = _polar(cx, cy, label_r, angle)
        anchor = "start" if math.sin(math.radians(angle)) >= -0.05 else "end"
        elements.append(
            _anchored_label(
                lx, ly + 5.0, node.label, width=150.0, color=theme.text_color, theme=theme,
                size=_ORBIT_LABEL_SIZE, weight=700, max_lines=2, anchor=anchor,
            )
        )
    bottom = cy + max_ring + 50.0
    return elements, bottom - top


_PROGRESS_RING_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
_PROGRESS_RING_RADIUS = 56.0


def _layout_progress_rings(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    """A row of partial-arc "gauge" rings, one per node, each showing its
    own `value_pct` (0-100) - the one kind in this module that visualises
    a genuine per-item STAT rather than a qualitative relationship. A node
    with no `value_pct` draws an EMPTY ring and an em-dash rather than a
    guessed number - never a confident-looking fabricated stat."""
    count = len(nodes)
    if count == 0:
        return [], 0.0
    gap = 46.0
    cell_w = 2 * _PROGRESS_RING_RADIUS + gap
    total_w = count * cell_w - gap
    start_x = CANVAS_WIDTH / 2 - total_w / 2
    cy = top + _PROGRESS_RING_RADIUS + 10.0
    palette = _cycling_palette(theme)
    stroke_w = 14.0
    r = _PROGRESS_RING_RADIUS - stroke_w / 2
    circumference = 2 * math.pi * r
    elements: list[str] = []
    label_bottom = cy + _PROGRESS_RING_RADIUS
    for index, node in enumerate(nodes):
        cx = start_x + index * cell_w + _PROGRESS_RING_RADIUS
        fill, stroke = palette[index % len(palette)]
        has_value = node.value_pct is not None
        pct = max(0.0, min(100.0, node.value_pct if has_value else 0.0))
        dash = circumference * pct / 100.0
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        title = f"<title>{escape(tooltip)}</title>" if tooltip else ""
        elements.append(
            f'<g class="diagram-node" tabindex="0" role="group">{title}'
            f'<circle class="diagram-box" cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="none" '
            f'stroke="{theme.border_color}" stroke-width="{stroke_w:.1f}"/>'
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="none" stroke="{stroke}" '
            f'stroke-width="{stroke_w:.1f}" stroke-linecap="round" '
            f'stroke-dasharray="{dash:.1f} {circumference:.1f}" '
            f'transform="rotate(-90 {cx:.1f} {cy:.1f})"/>'
            + _fit_boxed_text(
                cx, cy, (f"{pct:.0f}%" if has_value else "—"), width=_PROGRESS_RING_RADIUS * 1.3,
                height=_PROGRESS_RING_RADIUS * 1.3, color=theme.text_color, theme=theme,
                base_size=20.0, min_size=13.0, weight=800,
            )
            + "</g>"
        )
        elements.append(
            _anchored_label(
                cx, label_bottom + 26.0, node.label, width=cell_w - 10.0, color=theme.text_color, theme=theme,
                size=_PROGRESS_RING_LABEL_SIZE, weight=700, max_lines=2, anchor="middle",
            )
        )
    bottom = label_bottom + 60.0
    return elements, bottom - top


_BRIDGE_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)


def _layout_bridge_process(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A short bounded sequence framed as "bridging a gap" - numbered step
    circles seated along an arched band over the top of a circle, with a
    pillar support at each end (the deck's own "bridge" motif). Unlike
    chevron_process/staircase_process (both straight), this is for content
    explicitly framed as crossing FROM one state TO another. Angles are
    measured from the LEFT end of the arch (-90deg in `_polar` terms)
    through the top (0deg) to the RIGHT end (+90deg) - the one kind here
    that needs angles on both sides of `_polar`'s own 0/360 wraparound, so
    it parametrises directly in that [-90, 90] range rather than reusing
    a 0-360 sweep the way donut_segments/pie_wedge do."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0
    step_r = 34.0
    gap_deg = 16.0
    half_span = 90.0 - gap_deg
    radius = max(230.0, (count - 1) * 75.0)
    cx = CANVAS_WIDTH / 2
    cy = top + radius + step_r + 10.0
    band_outer = radius + 22.0
    band_inner = radius - 22.0
    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    band_path = _donut_wedge_path(cx, cy, band_inner, band_outer, -half_span, half_span)
    elements.append(
        f'<path d="{band_path}" fill="{theme.accent_soft}" stroke="{theme.accent_color}" stroke-width="2"/>'
    )

    palette = _cycling_palette(theme)
    key_entries: list[tuple[str, str, str]] = []
    end_positions: list[tuple[float, float, str]] = []
    for index, node in enumerate(nodes):
        angle = (-half_span + (2 * half_span) * index / (count - 1)) if count > 1 else 0.0
        nx, ny = _polar(cx, cy, radius, angle)
        fill, stroke = palette[index % len(palette)]
        if index == 0 or index == count - 1:
            end_positions.append((nx, ny, stroke))
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        title = f"<title>{escape(tooltip)}</title>" if tooltip else ""
        elements.append(
            f'<g class="diagram-node" tabindex="0" role="group">{title}'
            f'<circle class="diagram-box" cx="{nx:.1f}" cy="{ny:.1f}" r="{step_r:.1f}" fill="{stroke}" '
            f'stroke="#ffffff" stroke-width="2.5"/>'
            + _fit_boxed_text(
                nx, ny, str(index + 1), width=step_r * 1.3, height=step_r * 1.3,
                color="#ffffff", theme=theme, base_size=18.0, min_size=12.0, weight=800,
            )
            + "</g>"
        )
        elements.append(
            _anchored_label(
                nx, ny - step_r - 16.0, node.label, width=150.0, color=theme.text_color, theme=theme,
                size=_BRIDGE_LABEL_SIZE, weight=700, max_lines=2, anchor="middle",
            )
        )
        key_entries.append((str(index + 1), node.label, node.detail))

    # Pillars hang straight down from the FIRST and LAST step's own
    # position (clear of that step's own circle, not the band's outer
    # radius) - anchoring to band_outer put a pillar's top edge only
    # ~22px past a step centred at `radius`, well inside that step's own
    # 34px-radius circle, so it visibly clipped through it instead of
    # standing clear below it (a real, confirmed case caught by screenshot
    # review, not something the geometry QA checks for). A plain
    # surface-coloured rect with no visible link to the step above it (a
    # real, confirmed complaint: it read as a stray empty box, not a
    # bridge support) now gets a connector line down from the step circle,
    # a light tint of that same step's own colour, and a simple X-brace -
    # the standard truss-pillar silhouette - so it unmistakably reads as
    # "this step's own support", plus a ground line joining both pillars'
    # feet so the whole arch visibly stands on something.
    pillar_w, pillar_h = 56.0, 46.0
    pillar_gap = 14.0
    pillar_y = max(y for _x, y, _stroke in end_positions) + step_r + pillar_gap
    for px, py, stroke in end_positions:
        elements.append(
            f'<line x1="{px:.1f}" y1="{py + step_r:.1f}" x2="{px:.1f}" y2="{pillar_y:.1f}" '
            f'stroke="{stroke}" stroke-width="2.5"/>'
            f'<rect x="{px - pillar_w / 2:.1f}" y="{pillar_y:.1f}" width="{pillar_w:.1f}" height="{pillar_h:.1f}" '
            f'fill="{_tint(stroke)}" stroke="{stroke}" stroke-width="2"/>'
            f'<line x1="{px - pillar_w / 2 + 6:.1f}" y1="{pillar_y + 6:.1f}" '
            f'x2="{px + pillar_w / 2 - 6:.1f}" y2="{pillar_y + pillar_h - 6:.1f}" '
            f'stroke="{stroke}" stroke-width="1.5" opacity="0.5"/>'
            f'<line x1="{px + pillar_w / 2 - 6:.1f}" y1="{pillar_y + 6:.1f}" '
            f'x2="{px - pillar_w / 2 + 6:.1f}" y2="{pillar_y + pillar_h - 6:.1f}" '
            f'stroke="{stroke}" stroke-width="1.5" opacity="0.5"/>'
        )
    if len(end_positions) >= 2:
        left_x = min(px for px, _py, _s in end_positions) - pillar_w / 2
        right_x = max(px for px, _py, _s in end_positions) + pillar_w / 2
        ground_y = pillar_y + pillar_h
        elements.append(
            f'<line x1="{left_x:.1f}" y1="{ground_y:.1f}" x2="{right_x:.1f}" y2="{ground_y:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="2"/>'
        )
    bottom = pillar_y + pillar_h + 20.0
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=bottom + key_gap, width=CANVAS_WIDTH - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, CANVAS_WIDTH, (bottom + key_gap + key_h - top)


_CHAIN_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)


def _layout_chain_links(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A row of overlapping, interlocking oval "link" shapes - a sequence
    where each step depends on/follows the one before it (unlike
    puzzle_pieces, which interlocks via a tab/notch and carries no inherent
    order). Simple left-to-right paint order already gives each later link
    the "on top of" look a real chain link has at its own overlap point -
    no extra z-order bookkeeping needed."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0
    link_w, link_h = 190.0, 110.0
    overlap = 46.0
    step = link_w - overlap
    total_w = link_w + step * (count - 1)
    canvas_w = max(total_w + 2 * MARGIN, CANVAS_WIDTH)
    start_x = (canvas_w - total_w) / 2
    cy = top + link_h / 2 + 10.0
    palette = _cycling_palette(theme)
    elements: list[str] = []
    key_entries: list[tuple[str, str, str]] = []
    for index, node in enumerate(nodes):
        cx = start_x + link_w / 2 + step * index
        fill, stroke = palette[index % len(palette)]
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        title = f"<title>{escape(tooltip)}</title>" if tooltip else ""
        elements.append(
            f'<g class="diagram-node" tabindex="0" role="group">{title}'
            f'<rect class="diagram-box" x="{cx - link_w / 2:.1f}" y="{cy - link_h / 2:.1f}" '
            f'width="{link_w:.1f}" height="{link_h:.1f}" rx="{link_h / 2:.1f}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="3"/>'
            + _fit_boxed_text(
                cx, cy, node.label, width=link_w - overlap - 24.0, height=link_h - 24.0,
                color=theme.text_color, theme=theme, base_size=_CHAIN_LABEL_SIZE, min_size=10.5, weight=700,
            )
            + "</g>"
        )
        key_entries.append((str(index + 1), node.label, node.detail))
    bottom = cy + link_h / 2 + 20.0
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(key_entries, top=bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme)
    elements.extend(key_elements)
    return elements, canvas_w, (bottom + key_gap + key_h - top)


_PETAL_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
_PETAL_DETAIL_SIZE = 16.0
_PETAL_LABEL_WIDTH = 190.0
_PETAL_ICON_R = 19.0


def _layout_flower_petal(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    """5-7 teardrop petal shapes radiating from a small central hub - a
    more decorative alternative to `radial_mindmap` for a set of related
    sub-topics orbiting one central theme. Each petal is a `<path>` of two
    symmetric cubic-bezier arcs from the hub out to a tip, with its control
    points computed directly in ABSOLUTE canvas coordinates (plain
    rotation trigonometry) - deliberately NOT an SVG `transform` (an
    earlier version used `rotate()` on a local-space `<ellipse>` and hit
    the exact class of bug `_edge_segments`'s own docstring already warns
    about for icons: every geometry check in app.services.diagram_render_
    qa reads raw element coordinates with no notion of `transform`, so a
    rotated local-space shape is read as if its LOCAL coordinates were
    absolute ones - confirmed here as `excessive_whitespace` plus several
    identical-looking `node_overlap` findings, all five petals' raw local
    bounding boxes being the same rectangle before rotation). Every other
    layout in this module draws directly in absolute coordinates for
    exactly this reason; this rewrite brings flower_petal into line with
    that same rule instead of adding a new exemption for it.

    Each petal also carries its own white pictogram (via `_draw_icon`,
    which already draws under `class="diagram-icon"` in LOCAL coordinates
    - exempt from the same geometry scan by the convention that class name
    already establishes, so this is not a repeat of the bug above) and,
    below its heading, a short wrapped description when `node.detail` is
    set - the reference "petal" infographic layout this was matched
    against always pairs a coloured heading with a body sentence, never a
    bare one-word label. The heading/description block's own real wrapped
    height is measured PER NODE up front (never a flat guess) so the hub's
    vertical placement reserves exactly the room the tallest node's own
    block needs below the flower - too little clips the longest
    description, too much reads as `excessive_whitespace` on a diagram
    whose nodes have no detail at all."""
    count = len(nodes)
    if count == 0:
        return [], 0.0
    hub_r = 54.0
    petal_len = 150.0
    petal_w = 86.0
    cx = CANVAS_WIDTH / 2
    heading_size = _scaled_font_size(_PETAL_LABEL_SIZE)
    detail_size = _scaled_font_size(_PETAL_DETAIL_SIZE)
    label_gap = 8.0

    label_blocks: list[tuple[list[str], list[str]]] = []
    max_label_h = 0.0
    for node in nodes:
        heading_lines = _wrap(node.label, font_size=heading_size, width=_PETAL_LABEL_WIDTH, max_lines=2, bold=True)
        heading_h = heading_size * LINE_HEIGHT * len(heading_lines)
        detail_lines: list[str] = []
        block_h = heading_h
        if node.detail.strip():
            detail_lines = _wrap(node.detail, font_size=detail_size, width=_PETAL_LABEL_WIDTH, max_lines=4, bold=False)
            if detail_lines:
                block_h += label_gap + detail_size * LINE_HEIGHT * len(detail_lines)
        label_blocks.append((heading_lines, detail_lines))
        max_label_h = max(max_label_h, block_h)

    # Real, confirmed bug: for an EVEN petal count (6 is the only one in
    # this style's supported 5-7 range), two petals always land at the
    # exact same height - e.g. at count=6, the upper-left and upper-right
    # petals both have identical `uy`, so their label blocks sit on
    # exactly the same horizontal band with no vertical offset to hide
    # even a small overrun of `_PETAL_LABEL_WIDTH` (text-width estimation
    # is approximate, not exact glyph metrics - see this module's other
    # `_wrap` callers). A label_r chosen only from the petal geometry (hub
    # + petal length) left that pair's real horizontal gap only a hair
    # wider than two full-width label blocks placed centre-to-centre,
    # which read as merged text the instant either block rendered even
    # slightly wider than its nominal width. Rather than narrow the text
    # (which would read as inconsistently cramped only for that one pair),
    # push every label out to whatever radius makes the WORST such
    # same-height pair's real gap comfortably exceed two full label blocks
    # plus a visible margin - symmetric, so the flower still reads as one
    # consistent ring of captions, just a touch further from the hub.
    thetas = [math.radians(i * 360.0 / count) for i in range(count)]
    min_gap_at_r1 = min(
        (
            abs(math.cos(thetas[i]) - math.cos(thetas[j])) * 1.0
            for i in range(count)
            for j in range(count)
            if i != j and abs(math.sin(thetas[i]) - math.sin(thetas[j])) * (hub_r + petal_len + 36.0) < max_label_h + 20.0
        ),
        default=10.0,  # no at-risk pair at all (e.g. every odd count in this style's range) - leaves label_r untouched
    )
    required_full_gap = _PETAL_LABEL_WIDTH + 70.0  # two full-width blocks plus a clearly visible margin either side
    label_r = hub_r + petal_len + 36.0
    if min_gap_at_r1 * label_r < required_full_gap:
        label_r = required_full_gap / min_gap_at_r1

    cy = top + hub_r + petal_len + 30.0
    elements: list[str] = []
    for index, node in enumerate(nodes):
        angle_deg = index * 360.0 / count
        theta = math.radians(angle_deg)
        ux, uy = math.cos(theta), math.sin(theta)  # along the petal's own axis
        px, py = -math.sin(theta), math.cos(theta)  # perpendicular to it
        # Real, confirmed "looks dull" complaint: `_cycling_palette` hands
        # back a PALE pastel tint (meant for a soft background wedge, e.g.
        # `wheel`'s own leader-line style) - fine for a thin ring segment,
        # but a whole petal filled that pale read as washed-out next to the
        # bold, saturated fills `segment_wheel`/`cluster` already use for
        # their own solid shapes. `_cycling_color_bold` gives the SAME
        # already-validated solid hue those kinds draw, with a darker
        # shade of it for the border - never a new, unvetted colour.
        fill, stroke = _cycling_color_bold(node, theme, index)
        tip_x, tip_y = cx + petal_len * ux, cy + petal_len * uy
        bulge = petal_w / 2
        c1 = (cx + 0.35 * petal_len * ux + bulge * px, cy + 0.35 * petal_len * uy + bulge * py)
        c2 = (cx + 0.80 * petal_len * ux + bulge * 0.35 * px, cy + 0.80 * petal_len * uy + bulge * 0.35 * py)
        c3 = (cx + 0.80 * petal_len * ux - bulge * 0.35 * px, cy + 0.80 * petal_len * uy - bulge * 0.35 * py)
        c4 = (cx + 0.35 * petal_len * ux - bulge * px, cy + 0.35 * petal_len * uy - bulge * py)
        path = (
            f"M{cx:.1f},{cy:.1f} "
            f"C{c1[0]:.1f},{c1[1]:.1f} {c2[0]:.1f},{c2[1]:.1f} {tip_x:.1f},{tip_y:.1f} "
            f"C{c3[0]:.1f},{c3[1]:.1f} {c4[0]:.1f},{c4[1]:.1f} {cx:.1f},{cy:.1f} Z"
        )
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        title = f"<title>{escape(tooltip)}</title>" if tooltip else ""
        elements.append(
            f'<g class="diagram-node" tabindex="0" role="group">{title}'
            f'<path class="diagram-box" d="{path}" fill="{fill}" stroke="{stroke}" stroke-width="2.5"/></g>'
        )
        # Centred partway out along the petal's own axis (never past where
        # the bulge has already narrowed back toward the tip) so the icon
        # sits inside the coloured petal body, not poking past its edge.
        elements.append(
            _draw_icon(
                node.icon, cx=cx + petal_len * 0.5 * ux, cy=cy + petal_len * 0.5 * uy,
                r=_PETAL_ICON_R, color="#ffffff",
            )
        )
        lx = cx + label_r * ux
        ly = cy + label_r * uy
        heading_lines, detail_lines = label_blocks[index]
        heading_svg, heading_h = _text(
            lx, ly, heading_lines, font_size=heading_size, weight=700, color=stroke, font_family=theme.font_family,
        )
        elements.append(heading_svg)
        if detail_lines:
            detail_svg, _ = _text(
                lx, ly + heading_h + label_gap, detail_lines, font_size=detail_size, weight=400,
                color=theme.muted_color, font_family=theme.font_family,
            )
            elements.append(detail_svg)
    elements.append(
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{hub_r:.1f}" fill="{theme.accent_soft}" '
        f'stroke="{theme.accent_color}" stroke-width="2.5"/>'
    )
    bottom = cy + label_r + 8.0 + max_label_h
    return elements, bottom - top


_HOURGLASS_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
_HOURGLASS_WIDE_W = 520.0
_HOURGLASS_WAIST_W = 60.0


def _layout_hourglass_diagram(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    """Two mirrored trapezoid stacks meeting at a narrow waist - framing
    TWO OPPOSING categorisations (cost vs value, before vs after), unlike
    `funnel` (one-directional) or `pyramid` (one direction, importance not
    opposition). Reuses the exact trapezoid-polygon technique
    `_layout_pyramid` already draws, just computed twice (once narrowing,
    once widening) and stacked. The node list splits into a top half
    (narrowing DOWN to the waist) and a bottom half (widening DOWN from
    it) by position - the first ceil(n/2) nodes are the top half, matching
    the order the writer guidance for this kind asks for."""
    count = len(nodes)
    if count == 0:
        return [], 0.0
    top_n = (count + 1) // 2
    top_nodes = nodes[:top_n]
    bottom_nodes = nodes[top_n:]
    cx = CANVAS_WIDTH / 2
    layer_h = 70.0
    palette = _cycling_palette(theme)
    elements: list[str] = []
    key_entries: list[tuple[str, str, str]] = []

    def _draw_half(half_nodes: list[DiagramNode], *, widening: bool, y_start: float, palette_offset: int) -> float:
        n = len(half_nodes)
        yy = y_start
        for index, node in enumerate(half_nodes):
            if widening:
                w_top = _HOURGLASS_WAIST_W + (_HOURGLASS_WIDE_W - _HOURGLASS_WAIST_W) * index / n
                w_bottom = _HOURGLASS_WAIST_W + (_HOURGLASS_WIDE_W - _HOURGLASS_WAIST_W) * (index + 1) / n
            else:
                w_top = _HOURGLASS_WIDE_W - (_HOURGLASS_WIDE_W - _HOURGLASS_WAIST_W) * index / n
                w_bottom = _HOURGLASS_WIDE_W - (_HOURGLASS_WIDE_W - _HOURGLASS_WAIST_W) * (index + 1) / n
            fill, stroke = palette[(palette_offset + index) % len(palette)]
            points = (
                f"{cx - w_top / 2:.1f},{yy:.1f} {cx + w_top / 2:.1f},{yy:.1f} "
                f"{cx + w_bottom / 2:.1f},{yy + layer_h:.1f} {cx - w_bottom / 2:.1f},{yy + layer_h:.1f}"
            )
            tooltip = node.label.strip()
            if node.detail.strip():
                tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
            title = f"<title>{escape(tooltip)}</title>" if tooltip else ""
            elements.append(
                f'<g class="diagram-node" tabindex="0" role="group">{title}'
                f'<polygon class="diagram-box" points="{points}" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
                + _fit_boxed_text(
                    cx, yy + layer_h / 2, node.label, width=max(min(w_top, w_bottom) * 0.9, 60.0),
                    height=layer_h * 0.75, color=theme.text_color, theme=theme,
                    base_size=_HOURGLASS_LABEL_SIZE, min_size=10.0,
                )
                + "</g>"
            )
            key_entries.append((str(len(key_entries) + 1), node.label, node.detail))
            yy += layer_h
        return yy

    y = top
    if top_nodes:
        y = _draw_half(top_nodes, widening=False, y_start=y, palette_offset=0)
    if bottom_nodes:
        y = _draw_half(bottom_nodes, widening=True, y_start=y, palette_offset=len(top_nodes))

    key_gap = 28.0
    key_elements, key_h = _key_table_rows(key_entries, top=y + key_gap, width=CANVAS_WIDTH - 2 * MARGIN, theme=theme)
    elements.extend(key_elements)
    return elements, (y + key_gap + key_h - top)


_ORG_CHART_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)


def _layout_org_chart(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A top-down organisational tree - role/title card nodes (a bold
    title line + a lighter role/detail line, divided by a hairline) joined
    by orthogonal (right-angle) connectors, the literal "org chart"
    convention - distinct from the generic labelled-box `hierarchy` kind
    this reuses the same row-by-`level` positioning technique from (see
    `_layout_hierarchy`'s own docstring)."""
    rows: dict[int, list[DiagramNode]] = {}
    for node in nodes:
        rows.setdefault(max(node.level, 0), []).append(node)
    levels = sorted(rows)

    box_w = 190.0
    box_h = 72.0
    row_gap = 50.0
    gap_x = 24.0

    row_widths = {level: len(rows[level]) * box_w + (len(rows[level]) - 1) * gap_x for level in levels}
    max_row_width = max(row_widths.values(), default=0.0)
    canvas_w = max(max_row_width + 2 * MARGIN, CANVAS_WIDTH)

    positions: dict[str, tuple[float, float, float]] = {}
    elements: list[str] = []
    y = top
    for level in levels:
        row_nodes = rows[level]
        row_width = row_widths[level]
        x = (canvas_w - row_width) / 2
        # Diagram-correctness/visual-quality audit: a real, confirmed gap -
        # every other box-drawing primitive in this module (`_node_block`,
        # and `_layout_hierarchy` which this kind's own docstring says it
        # mirrors) gives its boxes a soft drop shadow, a glossy sheen, and
        # per-depth colour - this kind's own box was drawn by hand here
        # with none of the three (flat white fill, one fixed accent-colour
        # stroke for every row regardless of depth), reading as visibly
        # unfinished/flat next to every sibling kind. Reuses the SAME
        # row-depth colour convention `_layout_hierarchy` already uses
        # (`_HIERARCHY_LEVEL_COLORS`), rather than inventing a second one,
        # since this kind already borrows that function's row-by-level
        # positioning technique per its own docstring above.
        fill, stroke = _HIERARCHY_LEVEL_COLORS[min(level, len(_HIERARCHY_LEVEL_COLORS) - 1)]
        for node in row_nodes:
            cx = x + box_w / 2
            title_svg = _fit_boxed_text(
                cx, y + box_h * 0.36, node.label, width=box_w - 20.0, height=box_h * 0.5,
                color=theme.text_color, theme=theme, base_size=_ORG_CHART_LABEL_SIZE, min_size=11.0, weight=700,
            )
            role_svg = ""
            if node.detail.strip():
                # Diagram-correctness audit: 12.0 rendered at ~9.08px
                # post-scale, under this module's own >=12px detail-line
                # target (raw >=15.9 - see LABEL_SIZE's docstring).
                role_svg = _fit_boxed_text(
                    cx, y + box_h * 0.76, node.detail, width=box_w - 20.0, height=box_h * 0.38,
                    color=theme.muted_color, theme=theme, base_size=16.0, min_size=11.0, weight=500,
                )
            tooltip = node.label.strip()
            if node.detail.strip():
                tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
            title_tag = f"<title>{escape(tooltip)}</title>" if tooltip else ""
            elements.append(
                # No inner divider line between the title/role lines -
                # app.services.diagram_render_qa's _edge_segments treats
                # EVERY <line> in the tree as a potential connector with no
                # class check at all (same "not every line/path is a real
                # edge" gap _layout_bridge_process's own band hits) - a
                # full-width divider sitting inside this very box would
                # read as an edge crossing its own node on every sample.
                # The bold/muted weight difference between the two text
                # lines already separates them visually without it.
                f'<g class="diagram-node" tabindex="0" role="group">{title_tag}'
                f'<rect class="diagram-box" x="{x:.1f}" y="{y:.1f}" width="{box_w:.1f}" height="{box_h:.1f}" '
                f'rx="8" fill="{fill}" stroke="{stroke}" stroke-width="2" '
                f'filter="url(#{_SHADOW_FILTER_ID})"/>'
                f'{_sheen_overlay_rect(x, y, box_w, box_h, 8)}'
                f'{title_svg}{role_svg}</g>'
            )
            positions[node.id or node.label] = (cx, y, y + box_h)
            x += box_w + gap_x
        y += box_h + row_gap

    for edge in edges:
        parent = positions.get(edge.source)
        child = positions.get(edge.target)
        if not parent or not child:
            continue
        mid_y = (parent[2] + child[1]) / 2
        elements.append(
            f'<path d="M{parent[0]:.1f},{parent[2]:.1f} L{parent[0]:.1f},{mid_y:.1f} '
            f'L{child[0]:.1f},{mid_y:.1f} L{child[0]:.1f},{child[1]:.1f}" '
            f'fill="none" stroke="{theme.accent_color}" stroke-width="2"/>'
        )

    return elements, (y - row_gap - top), canvas_w


_ARCH_LEAF_WIDTH = 190.0
_ARCH_PAD = 18.0
_ARCH_HEADER_H = 30.0
_ARCH_GAP = 30.0
_ARCH_MAX_ROW_WIDTH = 640.0
_ARCH_EMPTY_CONTAINER_W = 220.0
_ARCH_EMPTY_CONTAINER_H = 110.0
_ARCH_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)
# Mirrors diagram_render_qa.border_collinear_issues's own _BORDER_CLEARANCE/
# _BORDER_OVERLAP_MIN exactly - see _polyline_hugs_other_leaf_border's own
# docstring for why the renderer needs the identical geometry, not just a
# "close enough" approximation.
_ARCH_EDGE_BORDER_CLEARANCE = 12.0
_ARCH_EDGE_BORDER_OVERLAP_MIN = 4.0


def _pack_grid(
    sizes: list[tuple[float, float]], *, gap: float, max_width: float
) -> tuple[list[tuple[float, float]], float, float]:
    """Greedy row-wrap packer - same "wrap once the row would overflow its
    own width budget" technique _layout_network_mesh/_layout_honeycomb
    already use for their own grids, just generalised to arbitrary (not
    uniform) box sizes. Returns each box's own (x, y) top-left offset from
    the grid's own origin (0, 0), in the same order `sizes` was given, plus
    the grid's own total (width, height). The first box of a row is always
    placed regardless of its own width (a single box wider than the whole
    budget still has to go SOMEWHERE) - every box after it only starts a
    new row if adding it would overflow."""
    positions: list[tuple[float, float]] = []
    x = y = row_h = 0.0
    max_x = 0.0
    for w, h in sizes:
        if x > 0.0 and x + w > max_width:
            x = 0.0
            y += row_h + gap
            row_h = 0.0
        positions.append((x, y))
        x += w + gap
        row_h = max(row_h, h)
        max_x = max(max_x, x - gap)
    return positions, max_x, y + row_h


def _arch_rect_exit_point(
    cx: float, cy: float, w: float, h: float, toward_x: float, toward_y: float
) -> tuple[float, float]:
    """Where a straight line from (cx, cy) toward (toward_x, toward_y) exits
    this box's own rectangle boundary - never the box's CENTRE, the same
    "an edge starting at a node's own centre is - by construction - already
    inside it" bug `_layout_network_mesh`'s own `_pulled_back` comment
    documents, just solved exactly (a rectangle's real boundary) instead of
    approximated (a circle's radius), since architecture_diagram's leaf
    boxes aren't circles."""
    dx, dy = toward_x - cx, toward_y - cy
    if dx == 0 and dy == 0:
        return cx, cy
    half_w, half_h = w / 2 - 2.0, h / 2 - 2.0
    scales = []
    if dx != 0:
        scales.append(half_w / abs(dx))
    if dy != 0:
        scales.append(half_h / abs(dy))
    scale = max(0.0, min(scales)) if scales else 0.0
    return cx + dx * scale, cy + dy * scale


def _layout_architecture_diagram(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """Nested grouping boxes - an AWS account containing a VPC containing a
    subnet containing its own services, the real "system architecture
    diagram" shape - a genuinely different family from every other kind in
    this module: those draw ONE flat shape per node; this one draws
    CONTAINERS that visually hold their own children, recursively, via
    `DiagramNode.parent_id` (reused from er_diagram's attribute-orbiting
    meaning - see that field's own docstring) and `shape_role == "container"`
    (reused from data_flow_diagram's entity/store meaning - see that
    field's own docstring). A plain node (`shape_role` blank) is a leaf
    component, drawn via `_node_block` - the same icon+label+detail box
    every list-style kind in this module already uses - so it gets that
    primitive's own text-fit/icon-badge/tooltip guarantees for free, rather
    than reinventing them here.

    Sizing is bottom-up (a container's own size is its packed children's
    bounding box, plus padding and a header strip for its own label),
    positioning is top-down (each container hands its own content-area
    origin down to its children) - the standard treemap-style two-pass
    technique, on a 2D grid instead of the single axis this module's own
    hierarchy/decision_tree sizing already splits the same way.

    `edges` connect two LEAF node ids only (a container is a grouping,
    never a thing a connection wires to - an edge naming a container id is
    silently skipped, the same "ignore what doesn't resolve" rule every
    other kind's edge-drawing loop already follows) and are drawn LAST,
    straight from one box's real rectangle BOUNDARY to the other's (see
    `_arch_rect_exit_point`) rather than centre-to-centre, so a long
    cross-container connection can never register as crossing its own
    endpoint.

    Each container's own `<rect>` carries a DIFFERENT CSS class
    ("diagram-container", never "diagram-box") deliberately - every
    `diagram_render_qa` check that treats a `diagram-box` as a real node
    (node_overlap, edge_crosses_node) would otherwise flag a leaf
    legitimately drawn INSIDE its own parent container as "overlapping"
    it, which is the entire point of nesting, not a layout bug. Leaf boxes
    keep the ordinary "diagram-box" class (via `_node_block`, unchanged),
    so two SIBLING leaves that genuinely collide are still caught."""
    if not nodes:
        return [], CANVAS_WIDTH, 0.0

    by_id = {n.id: n for n in nodes if n.id}
    children_of: dict[str, list[DiagramNode]] = {}
    roots: list[DiagramNode] = []
    for node in nodes:
        parent = node.parent_id.strip()
        if parent and parent in by_id and parent != node.id:
            children_of.setdefault(parent, []).append(node)
        else:
            roots.append(node)
    if not roots:
        # Every node's `parent_id` formed a cycle with no real top-level
        # entry point - pathological, never trusted blindly (see
        # `_layout_decision_tree`'s identical "never trust an authored
        # value blindly" fix for a different field). Render every node
        # flatly at the top level instead of silently producing an empty
        # diagram - the same "never a hard failure" contract every other
        # kind's own defensive fallback in this module already keeps.
        roots = list(nodes)
        children_of = {}

    def is_container(node: DiagramNode) -> bool:
        return node.shape_role.strip().lower() == "container"

    size_cache: dict[str, tuple[float, float]] = {}
    grid_cache: dict[str, tuple[list[tuple[float, float]], list[DiagramNode]]] = {}

    def compute_size(node: DiagramNode) -> tuple[float, float]:
        if node.id and node.id in size_cache:
            return size_cache[node.id]
        if is_container(node):
            kids = children_of.get(node.id, []) if node.id else []
            if kids:
                kid_sizes = [compute_size(k) for k in kids]
                positions, content_w, content_h = _pack_grid(
                    kid_sizes, gap=_ARCH_GAP, max_width=_ARCH_MAX_ROW_WIDTH
                )
                grid_cache[node.id] = (positions, kids)
                size = (content_w + 2 * _ARCH_PAD, content_h + _ARCH_HEADER_H + _ARCH_PAD)
            else:
                size = (_ARCH_EMPTY_CONTAINER_W, _ARCH_EMPTY_CONTAINER_H)
        else:
            # Real, confirmed bug: `_node_block` wraps its label/detail at a
            # FIXED inner width (here, `_ARCH_LEAF_WIDTH` minus the icon
            # badge's own reserved space) with no shrink-to-fit or width-
            # growth fallback the way `_fit_boxed_text` callers elsewhere in
            # this module have - unlike those, a leaf here drew its text via
            # `_node_block`'s own raw `_wrap` + `_text`, so a single word
            # that alone doesn't fit this fixed width forced a mid-word
            # break ("Developer" -> "Develope"/"r" - confirmed on a leaf
            # with an icon, whose reserved badge space narrows the already-
            # fixed width further). This kind's own leaf width ISN'T a fixed
            # layout constraint the way a chevron/staircase bar's height is
            # - `_pack_grid` already sizes everything from each leaf's own
            # (width, height), so growing one leaf's width here is exactly
            # as safe as `_layout_chevron_diagonal`/`_layout_value_chain`
            # growing their own box width for the same reason.
            normalized_icon = node.icon.strip().lower().replace(" ", "_").replace("-", "_")
            has_icon = bool(_ICON_DRAWERS.get(normalized_icon))
            reserved_w = (2 * _ICON_BADGE_RADIUS + 14.0) if has_icon else 0.0
            label_size = _scaled_font_size(LABEL_SIZE)
            detail_size = _scaled_font_size(DETAIL_SIZE)
            longest_label_word = max((len(w) for w in node.label.split()), default=0)
            longest_detail_word = max((len(w) for w in node.detail.split()), default=0)
            needed_inner_w = max(
                longest_label_word * label_size * _BOLD_RATIO,
                longest_detail_word * detail_size * _SANS_RATIO,
            )
            leaf_w = max(_ARCH_LEAF_WIDTH, needed_inner_w + 2 * BOX_PADDING + reserved_w + 6.0)
            _, height = _node_block(node, x=0.0, y=0.0, width=leaf_w, theme=theme, icon_badge=True)
            size = (leaf_w, height)
        if node.id:
            size_cache[node.id] = size
        return size

    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    leaf_boxes: dict[str, tuple[float, float, float, float]] = {}  # id -> (cx, cy, w, h)
    # Container header strips - see `place`'s own comment where these are
    # populated for the full reasoning. Kept separate from `leaf_boxes`
    # (never a real edge source/target, and deliberately given WEAKER
    # "never literally cross" protection rather than the full clearance
    # margin a real sibling leaf gets).
    header_boxes: dict[str, tuple[float, float, float, float]] = {}
    label_by_id = {n.id: n.label for n in nodes if n.id}
    parent_of: dict[str, str] = {
        n.id: n.parent_id.strip() for n in nodes if n.id and n.parent_id.strip() and n.parent_id.strip() in by_id
    }

    def _relevant_headers(ids: tuple[str, ...]) -> list[tuple[float, float, float, float]]:
        """Real, confirmed bug this scoping fixes: treating EVERY
        container's header as an obstacle for EVERY edge (not just the ones
        actually entering/leaving it) made an unrelated edge merely passing
        near an ancestor container's title on its way to a deeply-nested
        grandchild ("registry -> pods", nested two levels inside
        "Kubernetes Cluster" -> "Production Namespace") get needlessly
        rerouted - and the resulting detour, with no reason to avoid its
        OWN source/target boxes the way a real third-party obstacle would,
        meandered inside its own source's box before properly exiting (a
        worse, newly-introduced `edge_crosses_node` defect). An edge only
        ever needs to avoid the header of the container it is DIRECTLY
        entering or leaving (its own immediate parent) - never an ancestor
        several levels up that it merely transits near."""
        parent_ids = {parent_of[i] for i in ids if i in parent_of and parent_of[i] in header_boxes}
        return [header_boxes[pid] for pid in parent_ids]
    # Diagram-correctness audit: an edge label used to be drawn directly on
    # or beside its own connector - a real, confirmed complaint (several
    # short annotation labels crowding a cross-container connection read as
    # clutter, not a clean architecture diagram, and the user explicitly
    # said they don't want text on the arrow at all). Every labelled edge's
    # meaning is collected here instead and rendered as a plain numbered Key
    # list below the diagram (the same `_key_table_rows` component the
    # ring/wheel kinds already use) - never drawn on or beside the
    # connector itself.
    key_entries: list[tuple[str, str, str]] = []

    def place(node: DiagramNode, *, origin_x: float, origin_y: float, depth: int, root_stroke: str) -> None:
        width, height = compute_size(node)
        if is_container(node):
            # Real, confirmed complaint: every container used to share the
            # SAME flat grayscale-by-depth palette (_ARCH_CONTAINER_LEVEL_
            # COLORS), so two unrelated top-level groups (e.g. a "Lab
            # protocol" group next to a "LangChain" group, comparing two
            # analogous systems side by side) rendered visually identical -
            # "bhuat simple h abhi" (very plain right now). Each ROOT
            # container now gets its own hue from the shared cycling
            # palette (assigned once, below, before any `place` call) - a
            # nested child container tints that SAME hue progressively
            # lighter per depth (never a different hue), so sibling groups
            # are genuinely colour-distinct while nesting still reads as
            # nesting, not an arbitrary colour change.
            fill = _tint(root_stroke, toward_white=0.78 + 0.05 * min(depth, 3))
            stroke = root_stroke
            elements.append(
                f'<rect class="diagram-container" x="{origin_x:.1f}" y="{origin_y:.1f}" '
                f'width="{width:.1f}" height="{height:.1f}" rx="12" fill="{fill}" '
                f'stroke="{stroke}" stroke-width="1.5"/>'
            )
            # UI/UX polish: a real, confirmed visual complaint - a plain
            # dashed outline with a small same-colour text label in the
            # corner read as "very basic" next to real reference
            # architecture diagrams, which mark each zone with a solid,
            # saturated title BAR (not just an outline) a reader's eye
            # lands on immediately. Two plain `<rect>`s - one full-height
            # `rx`-rounded rect for the header's own top corners, a second,
            # square (rx=0) rect painted over just its bottom half to square
            # off the two corners that would otherwise round where the bar
            # meets the body beneath it - give the same "title bar sitting
            # on a card" look real diagramming tools use, in the
            # container's own root hue with white text. Deliberately never
            # a `<path>` here: `diagram_render_qa._edge_segments` walks
            # EVERY `<path>` as a possible connector regardless of class (it
            # has no "this is decoration" exemption the way `diagram-icon`
            # groups do for `<line>`/`<path>`) - a path this wide, spanning
            # every leaf below it, was read as an edge "running along" each
            # one's own top border, a real, confirmed false-positive storm
            # this plain-rect construction can never trigger.
            header_w, header_h = width, _ARCH_HEADER_H
            hx, hy = origin_x, origin_y
            # Real, confirmed complaint: a nested container's header sitting
            # immediately below its own parent's - the common case right
            # after a parent's header strip, with its first child starting
            # right there - used to paint the EXACT same solid colour as the
            # parent's own header, the two bars touching with no visible
            # seam, reading as one confusing double-height bar rather than
            # two distinct, nested zones. A depth-based darkening (the same
            # "progressively richer per level" idea the body fill already
            # uses, just shade instead of tint) keeps every level clearly
            # the SAME hue family while making each nesting level visually
            # distinct from the one around it.
            header_fill = _shade(stroke, toward_black=0.15 * min(depth, 3)) if depth > 0 else stroke
            elements.append(
                f'<rect x="{hx:.1f}" y="{hy:.1f}" width="{header_w:.1f}" height="{header_h:.1f}" '
                f'rx="12" fill="{header_fill}"/>'
            )
            elements.append(
                f'<rect x="{hx:.1f}" y="{hy + header_h / 2:.1f}" width="{header_w:.1f}" '
                f'height="{header_h / 2:.1f}" fill="{header_fill}"/>'
            )
            label_svg, _ = _text(
                origin_x + _ARCH_PAD * 0.6, origin_y + _ARCH_HEADER_H * 0.68,
                [node.label.strip() or node.id], font_size=_scaled_font_size(_ARCH_LABEL_SIZE),
                weight=700, color="#ffffff", font_family=theme.font_family, anchor="start",
            )
            elements.append(label_svg)
            # Real, confirmed bug: an incoming edge landing on a container's
            # own FIRST child (sitting almost directly below, only
            # `_ARCH_PAD` + this header strip apart) routinely approaches
            # from roughly straight above - and since a container's own
            # rect is deliberately NOT an obstacle (edges must cross freely
            # in and out of it), nothing ever stopped that approach path
            # running straight through the container's own TITLE TEXT
            # (confirmed: "CI/CD Pipeline"'s header label and the Developer
            # -> Git Repository edge shared both the same x AND y range at
            # the text's own draw position). Registered in `header_boxes`
            # (a SEPARATE dict from `leaf_boxes`, not inflated by
            # `_ARCH_EDGE_BORDER_CLEARANCE` in `_grid_route`'s own blocking
            # check the way a real leaf obstacle is - a real, confirmed
            # second bug found fixing the first: a header sits only
            # `_ARCH_PAD` (18px) from its own first child, so inflating its
            # blocked zone by the full clearance margin swallowed that
            # child's own entry point entirely, making `_grid_route` report
            # no path exists and silently fall back to the very crossing
            # line this exists to avoid). A header only needs to never be
            # LITERALLY crossed, not given the same breathing room a real
            # sibling leaf needs - `_polyline_crosses_other_leaf`'s own
            # strict (uninflated) interior check already guarantees that.
            if node.id:
                header_boxes[node.id] = (
                    origin_x + width / 2, origin_y + _ARCH_HEADER_H / 2, width, _ARCH_HEADER_H,
                )
            if node.id and node.id in grid_cache:
                positions, kids = grid_cache[node.id]
                for (rel_x, rel_y), kid in zip(positions, kids):
                    place(
                        kid, origin_x=origin_x + _ARCH_PAD + rel_x, origin_y=origin_y + _ARCH_HEADER_H + rel_y,
                        depth=depth + 1, root_stroke=root_stroke,
                    )
            return
        # A leaf also picks up its own root group's hue (a light tint, dark
        # text on top - the same light-fill/dark-stroke convention every
        # other cycling-palette use in this module already follows) rather
        # than the plain white/gray every leaf used to share regardless of
        # which group it belonged to - ties each box back to its group at
        # a glance, the other half of the same "add colour" fix above.
        leaf_colors = (_tint(root_stroke, toward_white=0.88), root_stroke)
        svg, _ = _node_block(node, x=origin_x, y=origin_y, width=width, theme=theme, icon_badge=True, colors=leaf_colors)
        elements.append(svg)
        if node.id:
            leaf_boxes[node.id] = (origin_x + width / 2, origin_y + height / 2, width, height)

    root_sizes = [compute_size(r) for r in roots]
    root_positions, content_w, content_h = _pack_grid(root_sizes, gap=_ARCH_GAP, max_width=_ARCH_MAX_ROW_WIDTH)
    canvas_w = max(content_w + 2 * MARGIN, CANVAS_WIDTH)
    x_offset = MARGIN + max(0.0, (canvas_w - 2 * MARGIN - content_w) / 2)
    for index, ((rel_x, rel_y), root) in enumerate(zip(root_positions, roots)):
        _, root_stroke = _cycling_color(root, theme, index)
        place(root, origin_x=x_offset + rel_x, origin_y=top + rel_y, depth=0, root_stroke=root_stroke)

    # A direct centre-to-boundary line (below) is only safe when NOTHING
    # else sits between source and target - true for most cross-container
    # links, but architecture content routinely fans ONE hub out to (or in
    # from) several SIBLINGS that share a row (a load balancer to several
    # parallel services, several services into one shared database) -a
    # straight line to/from a sibling that isn't the nearest one runs
    # straight through whichever sibling IS in between, a real, confirmed
    # `edge_crosses_node` case (reproduced directly: 3 siblings packed into
    # one row, the first-to-last connection crossed the middle one on every
    # sample). `_try_bus` below detects exactly this shape (one hub, 2+
    # edges, every member consistently above/below the hub, or sharing its
    # own row) and draws it the same trunk-bus-drop way
    # `_layout_decision_tree`/`_layout_org_chart` already draw one parent's
    # multiple children - the bus always travels through a row's own GAP
    # (guaranteed empty by `_pack_grid`'s own row-wrap construction), never
    # through another box. Only a genuinely mixed/ambiguous direction (some
    # members above, some below, none sharing the hub's own row) falls
    # through to the plain direct line.
    drawn: set[int] = set()
    by_source: dict[str, list[int]] = {}
    by_target: dict[str, list[int]] = {}
    for idx, edge in enumerate(edges):
        if edge.source in leaf_boxes and edge.target in leaf_boxes and edge.source != edge.target:
            by_source.setdefault(edge.source, []).append(idx)
            by_target.setdefault(edge.target, []).append(idx)

    def _point_in_any_leaf(
        x: float, y: float, exclude: tuple[str, ...],
        relevant_headers: list[tuple[float, float, float, float]] = (),
    ) -> bool:
        for node_id, (bcx, bcy, bw, bh) in leaf_boxes.items():
            if node_id in exclude:
                continue
            if bcx - bw / 2 < x < bcx + bw / 2 and bcy - bh / 2 < y < bcy + bh / 2:
                return True
        for bcx, bcy, bw, bh in relevant_headers:
            if bcx - bw / 2 < x < bcx + bw / 2 and bcy - bh / 2 < y < bcy + bh / 2:
                return True
        return False

    def _polyline_crosses_other_leaf(
        points: list[tuple[float, float]], exclude: tuple[str, ...],
        relevant_headers: list[tuple[float, float, float, float]] = (),
    ) -> bool:
        """20-sample probe per segment - cheap and reliable at this
        module's own box sizes (every leaf is at least ~55px tall/190px
        wide, far bigger than the resulting ~5% sampling gap could ever
        skip past undetected)."""
        for (x1, y1), (x2, y2) in zip(points, points[1:]):
            for step in range(21):
                t = step / 20.0
                if _point_in_any_leaf(x1 + (x2 - x1) * t, y1 + (y2 - y1) * t, exclude, relevant_headers):
                    return True
        return False

    def _polyline_hugs_other_leaf_border(points: list[tuple[float, float]], exclude: tuple[str, ...]) -> bool:
        """Real, confirmed bug (production course, "Profile Service:
        bulkhead pools, cache, queue & rate limiting"): a direct line
        between two leaves this grid packs into neat rows/columns often
        comes out perfectly VERTICAL or HORIZONTAL by construction - and
        `_polyline_crosses_other_leaf` above only rejects a line that
        actually enters a box's interior, so a line that happens to run
        axis-aligned RIGHT ALONG a third, unrelated box's edge (never
        technically inside it) sailed straight through this check even
        though it reads as touching that box at normal viewing scale -
        exactly `diagram_render_qa.border_collinear_issues`'s own
        complaint, mirrored here so `_route_edge` can avoid producing it in
        the first place rather than only being caught after the fact.
        Same geometry and the same clearance QA itself uses, so a path
        this accepts can never trip that check."""
        for (x1, y1), (x2, y2) in zip(points, points[1:]):
            vertical = abs(x1 - x2) < 0.5 and abs(y1 - y2) >= 0.5
            horizontal = abs(y1 - y2) < 0.5 and abs(x1 - x2) >= 0.5
            if not (vertical or horizontal):
                continue
            seg_x0, seg_x1 = min(x1, x2), max(x1, x2)
            seg_y0, seg_y1 = min(y1, y2), max(y1, y2)
            for node_id, (bcx, bcy, bw, bh) in leaf_boxes.items():
                if node_id in exclude:
                    continue
                bx0, bx1 = bcx - bw / 2, bcx + bw / 2
                by0, by1 = bcy - bh / 2, bcy + bh / 2
                if vertical:
                    dist = min(abs(x1 - bx0), abs(x1 - bx1))
                    overlap = min(seg_y1, by1) - max(seg_y0, by0)
                else:
                    dist = min(abs(y1 - by0), abs(y1 - by1))
                    overlap = min(seg_x1, bx1) - max(seg_x0, bx0)
                if dist < _ARCH_EDGE_BORDER_CLEARANCE and overlap > _ARCH_EDGE_BORDER_OVERLAP_MIN:
                    return True
        return False

    def _try_bus(hub_id: str, member_idxs: list[int], *, hub_is_source: bool) -> bool:
        if len(member_idxs) < 2:
            return False
        hcx, hcy, _hw, hh = leaf_boxes[hub_id]
        members = [
            (idx, leaf_boxes[edges[idx].target if hub_is_source else edges[idx].source])
            for idx in member_idxs
        ]
        if all(b[1] > hcy + 1.0 for _, b in members):
            hub_edge_y = hcy + hh / 2
            member_edge_y = lambda b: b[1] - b[3] / 2  # noqa: E731
            bus_y = (hub_edge_y + min(member_edge_y(b) for _, b in members)) / 2
        elif all(b[1] < hcy - 1.0 for _, b in members):
            hub_edge_y = hcy - hh / 2
            member_edge_y = lambda b: b[1] + b[3] / 2  # noqa: E731
            bus_y = (hub_edge_y + max(member_edge_y(b) for _, b in members)) / 2
        elif all(abs(b[1] - hcy) < 1.0 for _, b in members):
            # Hub and every member share one visual row - route via the
            # gap just below the whole row (every box's own BOTTOM edge)
            # instead of an above/below split that doesn't exist here.
            hub_edge_y = hcy + hh / 2
            member_edge_y = lambda b: b[1] + b[3] / 2  # noqa: E731
            bus_y = max([hub_edge_y] + [member_edge_y(b) for _, b in members]) + _ARCH_GAP / 2
        else:
            return False  # mixed direction - not a clean fan, use direct lines instead

        # Verify every segment this bus WOULD draw actually clears every
        # OTHER leaf before committing to it - a real, confirmed gap this
        # closes: the bus's own "the row's gap is empty" assumption only
        # holds when the hub's and every member's own y-extents are cleanly
        # separated; a diagonally-staggered layout (common once containers
        # nest with different header heights) can leave them genuinely
        # overlapping, so the midpoint bus_y this function picks can fall
        # INSIDE a member's own box rather than in a real gap - the bus-span
        # line then cuts straight through it on its way to a DIFFERENT
        # member. The trunk and bus-span must clear EVERY member (none of
        # them is the thing being entered YET at that point in the path) -
        # only each member's own final drop segment is allowed to touch
        # that one member, never any of the others. A bus that fails this
        # falls through to the per-edge grid router below instead of
        # silently shipping a crossing.
        xs = [hcx] + [b[0] for _, b in members]
        trunk = [(hcx, hub_edge_y), (hcx, bus_y)]
        if _polyline_crosses_other_leaf(trunk, (hub_id,)) or _polyline_hugs_other_leaf_border(trunk, (hub_id,)):
            return False
        if max(xs) > min(xs):
            span = [(min(xs), bus_y), (max(xs), bus_y)]
            if _polyline_crosses_other_leaf(span, (hub_id,)) or _polyline_hugs_other_leaf_border(span, (hub_id,)):
                return False
        for idx, b in members:
            mcx, m_edge_y = b[0], member_edge_y(b)
            target_id = edges[idx].target if hub_is_source else edges[idx].source
            drop = [(mcx, bus_y), (mcx, m_edge_y)]
            if _polyline_crosses_other_leaf(drop, (hub_id, target_id)) or _polyline_hugs_other_leaf_border(
                drop, (hub_id, target_id)
            ):
                return False

        # Each member gets its OWN complete path from the hub's own edge
        # point all the way to that member's own entry point (the shared
        # trunk/bus portion is simply redrawn per member, harmlessly
        # collinear with the others) rather than one shared trunk/bus
        # `<line>` plus separate per-member drops. This is deliberate, not
        # an oversight: render QA's `border_collinear_issues` only exempts
        # a box an edge's own FIRST or LAST point touches from its "must
        # clear every unrelated border" check - a SHARED bus-span line's
        # own two endpoints sit only at the two EXTREME members' x (and,
        # for a fan-IN, one of those extremes is usually the HUB, not a
        # member at all), so any member that isn't at an extreme is never
        # recognised as "its own" box, regardless of gap size, and gets
        # wrongly flagged for running close to a border it is, in fact,
        # legitimately about to enter. Giving each member its own full path
        # makes that path's real first/last points the hub's edge and THAT
        # member's edge, so both are always correctly recognised - the
        # resulting duplicate/overlapping shared segments across members
        # are the accepted, purely cosmetic trade-off (the same "overlap is
        # legitimate by design" category `_OVERLAP_EXEMPT_KINDS` already
        # covers for venn/honeycomb/chain_links elsewhere in this module).
        for idx, b in members:
            mcx, m_edge_y = b[0], member_edge_y(b)
            if hub_is_source:
                d = f"M{hcx:.1f},{hub_edge_y:.1f} L{hcx:.1f},{bus_y:.1f} L{mcx:.1f},{bus_y:.1f} L{mcx:.1f},{m_edge_y:.1f}"
            else:
                d = f"M{mcx:.1f},{m_edge_y:.1f} L{mcx:.1f},{bus_y:.1f} L{hcx:.1f},{bus_y:.1f} L{hcx:.1f},{hub_edge_y:.1f}"
            elements.append(
                f'<path d="{d}" fill="none" stroke="{theme.accent_color}" stroke-width="2" '
                f'marker-end="url(#diagram-arrow)"/>'
            )
            edge = edges[idx]
            if edge.label.strip():
                key_entries.append((
                    "", f"{label_by_id.get(edge.source, '')} → {label_by_id.get(edge.target, '')}",
                    edge.label.strip(),
                ))
            drawn.add(idx)
        return True

    for source_id, idxs in by_source.items():
        _try_bus(source_id, idxs, hub_is_source=True)
    for target_id, idxs in by_target.items():
        remaining = [i for i in idxs if i not in drawn]
        _try_bus(target_id, remaining, hub_is_source=False)

    def _grid_route(
        x1: float, y1: float, x2: float, y2: float, obstacles: list[tuple[float, float, float, float]],
        strict_obstacles: list[tuple[float, float, float, float]] | None = None,
        own_boxes: list[tuple[float, float, float, float]] | None = None,
    ) -> list[tuple[float, float]] | None:
        """An orthogonal (Manhattan) path from (x1, y1) to (x2, y2) that
        clears every box in `obstacles`, found by BFS over a grid whose
        lines are exactly the obstacles' own edges (inflated by a small
        margin) plus the two endpoints - the standard trapezoidal-
        decomposition technique for rectilinear routing around rectangular
        obstacles: an optimal orthogonal path around axis-aligned
        rectangles only ever needs to bend AT one of those coordinates, so
        this grid (unlike a fixed-step grid) never misses a route that
        exists, however oddly the boxes are scattered, and never needs more
        than a handful of coordinates either side. Returns None (never
        raises) if truly no orthogonal path clears every obstacle - the
        caller falls back to the direct line in that case.

        Real, confirmed bug: `margin` used to be 4.0 - comfortably INSIDE
        `diagram_render_qa`'s own `_BORDER_CLEARANCE` (12.0px), the
        distance it flags a long edge run as "hugging" an unrelated node's
        border. Since every routed waypoint sits EXACTLY `margin` outside
        its nearest obstacle (the grid has no coordinate any further out),
        a tight margin doesn't just risk failing that check - a long
        straight run at only 4px separation reads as touching the box at
        normal viewing scale regardless of what QA says, the "arrow going
        over the box" look on real courses this was fixed for.

        A SECOND real, confirmed bug this same fix must avoid repeating:
        simply setting `margin` to something comfortably above
        `_BORDER_CLEARANCE` in isolation (24.0 was tried first) broke a
        DIFFERENT, denser case - two sibling boxes only `_ARCH_GAP` (30.0)
        apart have their own two inflation lines sitting just
        `_ARCH_GAP - margin` apart; a margin close to or above half of
        `_ARCH_GAP` pushes one box's own "safe" line uncomfortably close to
        the OTHER box on the far side of that same gap (confirmed: margin
        24.0 against a 30.0 gap left only 6.0px on the far side, tripping
        the very check this exists to avoid, just against the neighbour
        instead). Splitting the real gap evenly - half of `_ARCH_GAP`,
        comfortably above `_BORDER_CLEARANCE` since every sibling gap in
        this layout is `_ARCH_GAP` - gives BOTH sides of any gap routing
        actually uses the same safe clearance, with real headroom on each."""
        margin = _ARCH_GAP / 2.0
        strict = strict_obstacles or []
        xs_set = {x1, x2}
        ys_set = {y1, y2}
        for bcx, bcy, bw, bh in obstacles:
            xs_set.add(bcx - bw / 2 - margin)
            xs_set.add(bcx + bw / 2 + margin)
            ys_set.add(bcy - bh / 2 - margin)
            ys_set.add(bcy + bh / 2 + margin)
        for bcx, bcy, bw, bh in strict:
            # No margin for a strict (header) obstacle - see this
            # function's own `strict_obstacles` parameter docstring below:
            # it only ever needs to never be literally entered, never the
            # same breathing room a real sibling leaf gets.
            xs_set.add(bcx - bw / 2)
            xs_set.add(bcx + bw / 2)
            ys_set.add(bcy - bh / 2)
            ys_set.add(bcy + bh / 2)
        # Real, confirmed bug: a candidate generated for some OTHER, nearby
        # obstacle can coincidentally fall inside the edge's OWN source or
        # target box (never itself an obstacle here, since the path must be
        # free to start/end there) - the BFS, having no reason to avoid its
        # own connected box, could then take an early hop that technically
        # satisfies every `_blocked_point` check yet still lands strictly
        # inside that box, reading as the arrow dipping back into its own
        # source/target once rendered (a real, confirmed case: routing
        # around a header pushed a path's very first hop 4px sideways,
        # still inside the source leaf, before properly heading out).
        # Dropping any such candidate - except x1/x2/y1/y2 themselves,
        # the one point each box legitimately touches - removes the
        # pointless waypoint without blocking anything: every other
        # obstacle that candidate also helps route around still has its
        # OWN edge-derived candidates in the set regardless.
        for bcx, bcy, bw, bh in own_boxes or []:
            bx0, bx1 = bcx - bw / 2, bcx + bw / 2
            by0, by1 = bcy - bh / 2, bcy + bh / 2
            xs_set = {x for x in xs_set if x in (x1, x2) or not (bx0 < x < bx1)}
            ys_set = {y for y in ys_set if y in (y1, y2) or not (by0 < y < by1)}
        xs = sorted(xs_set)
        ys = sorted(ys_set)

        # Real, confirmed bug this margin split above doesn't fix on its
        # own: a candidate line is only ever checked for safety against the
        # ONE obstacle it was generated from - nothing stops it coincidentally
        # landing too close to a COMPLETELY DIFFERENT, unrelated obstacle
        # elsewhere on the canvas (confirmed: a candidate placed `margin`
        # right of node A's edge happened to fall only 10.3px from node B's
        # edge, tripping diagram_render_qa's own clearance check against B,
        # even though the route was never near A at all in that region).
        # `_blocked_point` below used to test the obstacle's own TRUE
        # rectangle only, so the BFS had no way to know this - inflating the
        # blocked zone by `_ARCH_EDGE_BORDER_CLEARANCE` here makes the BFS
        # itself refuse to traverse within unsafe distance of ANY obstacle,
        # not just the one a candidate happened to be generated from,
        # exactly diagram_render_qa's own geometry.
        #
        # `strict_obstacles` (a container's own header strip) deliberately
        # gets NO such inflation here - a real, confirmed second bug found
        # fixing the first: a header sits only `_ARCH_PAD` from its own
        # FIRST child, so inflating its blocked zone the same way swallowed
        # that child's own entry point entirely, making this function
        # report no path exists and the caller silently fall back to the
        # very crossing line this whole fix exists to avoid. A header only
        # ever needs to never be literally entered (still guaranteed below,
        # at its true, uninflated rectangle), not the generous clearance a
        # real sibling leaf needs.
        def _blocked_point(x: float, y: float) -> bool:
            for bcx, bcy, bw, bh in obstacles:
                if (
                    bcx - bw / 2 - _ARCH_EDGE_BORDER_CLEARANCE < x < bcx + bw / 2 + _ARCH_EDGE_BORDER_CLEARANCE
                    and bcy - bh / 2 - _ARCH_EDGE_BORDER_CLEARANCE < y < bcy + bh / 2 + _ARCH_EDGE_BORDER_CLEARANCE
                ):
                    return True
            for bcx, bcy, bw, bh in strict:
                if bcx - bw / 2 < x < bcx + bw / 2 and bcy - bh / 2 < y < bcy + bh / 2:
                    return True
            return False

        def _blocked_hop(xa: float, ya: float, xb: float, yb: float) -> bool:
            return (
                _blocked_point((xa + xb) / 2, (ya + yb) / 2)
                or _blocked_point(xa, ya)
                or _blocked_point(xb, yb)
            )

        xi, yi = {x: i for i, x in enumerate(xs)}, {y: i for i, y in enumerate(ys)}
        start, goal = (xi[x1], yi[y1]), (xi[x2], yi[y2])
        prev: dict[tuple[int, int], tuple[int, int] | None] = {start: None}
        queue: deque[tuple[int, int]] = deque([start])
        while queue:
            cx, cy = queue.popleft()
            if (cx, cy) == goal:
                break
            for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                if 0 <= nx < len(xs) and 0 <= ny < len(ys) and (nx, ny) not in prev:
                    if not _blocked_hop(xs[cx], ys[cy], xs[nx], ys[ny]):
                        prev[(nx, ny)] = (cx, cy)
                        queue.append((nx, ny))
        if goal not in prev:
            return None
        raw: list[tuple[float, float]] = []
        node: tuple[int, int] | None = goal
        while node is not None:
            raw.append((xs[node[0]], ys[node[1]]))
            node = prev[node]
        raw.reverse()
        # Collapse consecutive collinear hops into one straight segment -
        # the grid's own coordinate resolution otherwise leaves a straight
        # run broken into several tiny same-direction segments.
        simplified = raw[:1]
        for point in raw[1:]:
            if len(simplified) >= 2 and (
                (simplified[-2][0] == simplified[-1][0] == point[0])
                or (simplified[-2][1] == simplified[-1][1] == point[1])
            ):
                simplified[-1] = point
            else:
                simplified.append(point)
        return simplified

    def _arch_orthogonal_path(
        source: tuple[float, float, float, float], target: tuple[float, float, float, float],
    ) -> list[tuple[float, float]]:
        """A clean, right-angle-only connector between `source` and
        `target` - never a single diagonal line, which is this function's
        entire reason to exist. UI/UX polish, a real, confirmed complaint:
        every real reference architecture diagram (AWS/GCP/Azure's own
        conventions, this module's own research for this kind originally)
        draws connectors as straight horizontal/vertical runs with clean
        right-angle bends, never diagonals cutting across the page - a
        diagonal line is also far more likely to cross a THIRD, unrelated
        edge at a confusing angle (two diagonals crossing reads as visual
        "spaghetti"), where two orthogonal runs sharing a lane at least
        read as deliberately parallel. Exits/enters whichever SIDE faces
        the other box (bottom/top when the vertical separation dominates,
        left/right when the horizontal separation does) - a straight line
        when the two already share an axis, a single clean Z-bend
        (3 segments, bending at the midpoint of whichever axis isn't
        shared) otherwise."""
        sx, sy, sw, sh = source
        tx, ty, tw, th = target
        dx, dy = tx - sx, ty - sy
        if abs(dx) < 1.0 and abs(dy) < 1.0:
            return [(sx, sy), (tx, ty)]
        if abs(dy) >= abs(dx):
            exit_y = sy + sh / 2 if dy > 0 else sy - sh / 2
            entry_y = ty - th / 2 if dy > 0 else ty + th / 2
            if abs(sx - tx) < 1.0:
                return [(sx, exit_y), (tx, entry_y)]
            mid_y = (exit_y + entry_y) / 2
            return [(sx, exit_y), (sx, mid_y), (tx, mid_y), (tx, entry_y)]
        exit_x = sx + sw / 2 if dx > 0 else sx - sw / 2
        entry_x = tx - tw / 2 if dx > 0 else tx + tw / 2
        if abs(sy - ty) < 1.0:
            return [(exit_x, sy), (entry_x, ty)]
        mid_x = (exit_x + entry_x) / 2
        return [(exit_x, sy), (mid_x, sy), (mid_x, ty), (entry_x, ty)]

    def _route_edge(
        source: tuple[float, float, float, float], target: tuple[float, float, float, float],
        exclude: tuple[str, ...],
    ) -> list[tuple[float, float]]:
        """The points of a path from `source` to `target` that clears every
        OTHER leaf box: a clean orthogonal elbow when nothing is in the way
        (the common case - most cross-container links), else the grid-
        routed orthogonal detour above. An elbow that merely HUGS an
        unrelated leaf's border (see `_polyline_hugs_other_leaf_border`'s
        own docstring) is rejected the same as one that actually crosses
        one - both read as "this arrow touches that box" to a reader, even
        though only one of them is a literal interior crossing. Falls back
        to the elbow unverified only if `_grid_route` itself reports no
        path exists at all (should not happen in practice - the grid
        always has a route around any finite set of rectangular obstacles -
        but never leave an edge undrawn over it)."""
        elbow = _arch_orthogonal_path(source, target)
        relevant_headers = _relevant_headers(exclude)
        if (
            not _polyline_crosses_other_leaf(elbow, exclude, relevant_headers)
            and not _polyline_hugs_other_leaf_border(elbow, exclude)
        ):
            return elbow
        # Real, confirmed bug: feeding `_grid_route` the SAME fixed-side
        # entry/exit points the elbow attempt used (always a specific side
        # - e.g. "enter the target's own LEFT edge" - chosen purely from the
        # two boxes' own relative centres) breaks once the grid router
        # actually has to approach from a DIFFERENT direction to clear a
        # real obstacle in between - the BFS, told its goal is a point on
        # the target's left edge while the only clear approach is from the
        # left (i.e. through the box, not around it), produced a path that
        # swept straight across the target's own interior on its way to
        # that fixed point (confirmed: "Container Registry" -> "App Pods",
        # routed around a header, arrived at a goal pinned to App Pods' own
        # right edge while approaching from its left, crossing clean through
        # it). `_arch_rect_exit_point`'s direction-based point - ON whatever
        # side actually faces the OTHER box along the straight line between
        # them - has no such fixed assumption, so it is what the grid
        # router (which, unlike the elbow attempt, already handles any
        # approach angle) is given instead.
        sx, sy, sw, sh = source
        tx, ty, tw, th = target
        x1, y1 = _arch_rect_exit_point(sx, sy, sw, sh, tx, ty)
        x2, y2 = _arch_rect_exit_point(tx, ty, tw, th, sx, sy)
        obstacles = [b for nid, b in leaf_boxes.items() if nid not in exclude]
        routed = _grid_route(x1, y1, x2, y2, obstacles, relevant_headers, [source, target])
        return routed if routed is not None else elbow

    for idx, edge in enumerate(edges):
        if idx in drawn:
            continue
        source = leaf_boxes.get(edge.source)
        target = leaf_boxes.get(edge.target)
        if not source or not target:
            continue
        points = _route_edge(source, target, (edge.source, edge.target))
        if len(points) == 2:
            (x1, y1), (x2, y2) = points
            elements.append(
                f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
            )
        else:
            d = " ".join(f'{"M" if i == 0 else "L"}{x:.1f},{y:.1f}' for i, (x, y) in enumerate(points))
            elements.append(
                f'<path d="{d}" fill="none" stroke="{theme.accent_color}" stroke-width="2" '
                f'marker-end="url(#diagram-arrow)"/>'
            )
        if edge.label.strip():
            key_entries.append((
                "", f"{label_by_id.get(edge.source, '')} → {label_by_id.get(edge.target, '')}",
                edge.label.strip(),
            ))

    if key_entries:
        key_rows, key_h = _key_table_rows(
            key_entries, top=top + content_h + 24.0, width=canvas_w - 2 * MARGIN, theme=theme
        )
        elements.extend(key_rows)
        content_h += 24.0 + key_h

    return elements, canvas_w, content_h


_JOURNEY_LABEL_SIZE = 19.0  # diagram-correctness audit: raised from <19 to clear this module's own >=14px post-scale readability target (raw >=18.5 - see LABEL_SIZE's docstring)


def _layout_wavy_journey_path(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """Numbered milestone nodes along a smooth S-curve path, alternating
    above/below the curve's own centreline - a sequential roadmap/journey
    narrative, distinct from `timeline` (a straight line). Consecutive
    nodes are joined by a cubic bezier whose control points sit at each
    node's own y and halfway between the two x's - the standard technique
    for a smooth wave through a series of points with no separate curve-
    fitting step."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0
    node_r = 32.0
    amplitude = 70.0
    step_x = 190.0
    total_w = max(count - 1, 0) * step_x + 2 * node_r
    canvas_w = max(total_w + 2 * MARGIN, CANVAS_WIDTH)
    start_x = (canvas_w - total_w) / 2 + node_r
    cy = top + amplitude + node_r + 50.0

    points: list[tuple[float, float]] = []
    for index in range(count):
        x = start_x + step_x * index
        y = cy + (amplitude if index % 2 else -amplitude)
        points.append((x, y))

    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    # Root-cause fix (real, confirmed defect, only visible once diagram_
    # render_qa's own `_walk_path` gained real cubic-bezier support - see
    # its docstring): this used to be ONE combined multi-segment path
    # running M{node0 centre}...C...{node1 centre}...C...{node2 centre}...,
    # which means the path's own drawn line passed directly through every
    # node's exact centre by construction, not just skimmed its edge - a
    # connector is only ever supposed to touch a node at its boundary, the
    # same convention `_layout_hierarchy`/`_layout_flow_network`/
    # `_layout_ring_process` already follow. Drawing one independent curve
    # per hop, from each node's own right edge to the next node's left
    # edge, keeps the exact same smooth S-curve look while never entering
    # either circle.
    for i in range(1, count):
        x0, y0 = points[i - 1]
        x1, y1 = points[i]
        x0b, y0b = x0 + node_r, y0
        x1b, y1b = x1 - node_r, y1
        mid = (x1b - x0b) / 2
        cx1, cy1 = x0b + mid, y0b
        cx2, cy2 = x1b - mid, y1b
        elements.append(
            f'<path d="M{x0b:.1f},{y0b:.1f} C{cx1:.1f},{cy1:.1f} {cx2:.1f},{cy2:.1f} {x1b:.1f},{y1b:.1f}" '
            f'fill="none" stroke="{theme.accent_color}" stroke-width="3" marker-end="url(#diagram-arrow)"/>'
        )

    palette = _cycling_palette(theme)
    for index, node in enumerate(nodes):
        x, y = points[index]
        fill, stroke = palette[index % len(palette)]
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        title = f"<title>{escape(tooltip)}</title>" if tooltip else ""
        elements.append(
            f'<g class="diagram-node" tabindex="0" role="group">{title}'
            f'<circle class="diagram-box" cx="{x:.1f}" cy="{y:.1f}" r="{node_r:.1f}" fill="{stroke}" '
            f'stroke="#ffffff" stroke-width="3"/>'
            + _fit_boxed_text(
                x, y, str(index + 1), width=node_r * 1.3, height=node_r * 1.3,
                color="#ffffff", theme=theme, base_size=17.0, min_size=12.0, weight=800,
            )
            + "</g>"
        )
        below = index % 2 == 1
        label_y = y + node_r + 24.0 if below else y - node_r - 16.0
        elements.append(
            _anchored_label(
                x, label_y, node.label, width=step_x - 20.0, color=theme.text_color, theme=theme,
                size=_JOURNEY_LABEL_SIZE, weight=700, max_lines=2, anchor="middle",
            )
        )
    bottom = cy + amplitude + node_r + 50.0
    return elements, canvas_w, (bottom - top)


# ---------------------------------------------------------------------------
# spectrum: a single continuum from matrix_x_low to matrix_x_high, each node
# placed at its own value_pct along it (see DiagramNode.value_pct/DiagramSpec
# .matrix_x_low's own docstrings for the field-reuse reasoning).
# ---------------------------------------------------------------------------

_SPECTRUM_LABEL_SIZE = RING_LABEL_SIZE


def _layout_spectrum(
    spec: DiagramSpec, *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A single horizontal continuum from `matrix_x_low` to `matrix_x_high`
    - a political spectrum, a pH scale, an introvert/extrovert scale - each
    node placed at its own `value_pct` (0-100) along the line. A node with
    no `value_pct` set falls back to an even spread by its own position in
    `nodes` (never guessed from its neighbours' real values, never
    dropped). Labels alternate above/below the line, in the order they
    actually land along it (not `nodes` order), so two positions that
    happen to sit close together never collide label-to-label - the same
    "alternate by drawn position" idea `_layout_wavy_journey_path` already
    uses for its own milestones."""
    nodes = spec.nodes
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0

    canvas_w = CANVAS_WIDTH
    line_x0 = MARGIN + 90.0
    line_x1 = canvas_w - MARGIN - 90.0
    stem_len = 24.0
    card_gap = 8.0
    # The widest a nudge-driven canvas is ever allowed to grow to - past
    # this, RING_LABEL_SIZE text (calibrated for this module's normal
    # 880px canvas) scales down below the 11px readability floor once the
    # page shrinks it back to CONTENT_WIDTH, the exact same class of bug
    # `_layout_radial_mindmap`'s own canvas-width geometry already had to
    # fix. Comfortably under the true ~908px threshold.
    _SPECTRUM_MAX_CANVAS_W = 900.0

    positioned: list[tuple[float, DiagramNode]] = []
    for index, node in enumerate(nodes):
        pct = node.value_pct if node.value_pct is not None else (100.0 * index / max(count - 1, 1))
        pct = min(max(pct, 0.0), 100.0)
        x = line_x0 + (pct / 100.0) * (line_x1 - line_x0)
        positioned.append((x, node))
    positioned.sort(key=lambda item: item[0])

    def _plan(card_w: float):
        """Collision avoidance NUDGES a card sideways (never stacks it
        onto a second row behind an earlier one) - a real, confirmed bug
        with the row-stacking approach tried first: a stem line reaching a
        DEEPER row necessarily passes straight through the shallower
        row's own card along the way, which `edge_crosses_node` correctly
        flags (that stem really does cross that card). A single row per
        side, with each card's centre nudged right of the previous one on
        that side whenever its own x-position would otherwise overlap,
        keeps every stem a single short, unobstructed segment from its
        dot to its own (possibly nudged) card - `positioned` is already
        x-sorted, so nudges only ever push right, never cross an earlier
        card back over."""
        plans: list[tuple[float, float, DiagramNode, bool, float, list[str]]] = []
        above_edge: float | None = None
        below_edge: float | None = None
        max_above_h, max_below_h = 0.0, 0.0
        for draw_index, (x, node) in enumerate(positioned):
            below = draw_index % 2 == 1
            lines = _wrap(node.label, font_size=_SPECTRUM_LABEL_SIZE, width=card_w - 22.0, max_lines=999, bold=True)
            card_h = max(len(lines) * _SPECTRUM_LABEL_SIZE * LINE_HEIGHT + 16.0, 34.0)
            label_x = x
            edge = below_edge if below else above_edge
            # The +3.0 is a deliberate small real gap, not just touching -
            # two cards landing EXACTLY edge-to-edge is one floating-point
            # rounding error away from a sub-pixel overlap that
            # `node_overlap` (correctly) flags, a real, confirmed case at
            # the default card width.
            if edge is not None and label_x - card_w / 2 < edge + 3.0:
                label_x = edge + 3.0 + card_w / 2
            if below:
                below_edge = label_x + card_w / 2
            else:
                above_edge = label_x + card_w / 2
            block_h = stem_len + card_h + card_gap
            if below:
                max_below_h = max(max_below_h, block_h)
            else:
                max_above_h = max(max_above_h, block_h)
            plans.append((x, label_x, node, below, card_h, lines))
        return plans, above_edge, below_edge, max_above_h, max_below_h

    # A card_w that would need more nudging room than the canvas can
    # safely grow to (dense clustering - a real, confirmed case: 8 nodes
    # within a few percentage points of each other) shrinks ONCE to
    # whatever width actually fits that many cards in the safe budget,
    # rather than ever letting the canvas grow past the readable limit -
    # cards sitting a little closer together than the default beats any
    # label shrinking below the readability floor.
    # Diagram-correctness/visual-quality audit: a real, confirmed bug - a
    # fixed 150px card never grew for a longer single WORD (not just a
    # longer label), so an entirely ordinary word that merely exceeded
    # `_wrap`'s own mid-word force-break threshold at that width ("Highly
    # Introverted" -> second line force-broken to "Introverte"/"d")
    # rendered split mid-syllable - the same category of bug already fixed
    # for puzzle_pieces/nested_circles in this same audit. Widening the
    # baseline card to fit the longest single word across every node's
    # label (before the shrink loop below ever runs) closes this the same
    # way, while leaving that loop free to still shrink it back down for a
    # genuinely dense cluster of nodes exactly as before.
    longest_word = max((w for n in nodes for w in n.label.split()), key=len, default="")
    min_card_w_for_word = len(longest_word) * _SPECTRUM_LABEL_SIZE * _BOLD_RATIO + 22.0 + 4.0
    card_w = max(150.0, min_card_w_for_word)
    plans, above_edge, below_edge, max_above_h, max_below_h = _plan(card_w)
    needed = max(above_edge or 0.0, below_edge or 0.0)
    # Shrinks geometrically (never more than a handful of iterations,
    # `max_nodes_for("spectrum")` caps this at 8 nodes total) until the
    # nudge-driven chain fits the safe canvas budget, or hits a floor
    # narrow enough that 4 chained cards (half of the node cap, the worst
    # realistic one-side pile-up) still comfortably fits it.
    while needed + MARGIN > _SPECTRUM_MAX_CANVAS_W and card_w > 85.0:
        card_w = max(card_w * 0.85, 85.0)
        plans, above_edge, below_edge, max_above_h, max_below_h = _plan(card_w)
        needed = max(above_edge or 0.0, below_edge or 0.0)

    canvas_w = min(max(canvas_w, needed + MARGIN), _SPECTRUM_MAX_CANVAS_W)
    # Final safety net, after everything above: a cluster sitting right at
    # the continuum's own far end (value_pct close to 100) has nowhere
    # left to nudge INTO without the shrink loop alone guaranteeing it
    # stays on-canvas, however narrow `card_w` gets. Shifting every card on
    # an overflowing side left by the SAME amount preserves their already-
    # collision-free relative spacing while guaranteeing the rightmost one
    # never draws past `canvas_w`'s own right margin.
    overflow = {
        True: max(0.0, (below_edge or 0.0) - (canvas_w - MARGIN)),
        False: max(0.0, (above_edge or 0.0) - (canvas_w - MARGIN)),
    }
    if overflow[True] or overflow[False]:
        plans = [
            (x, label_x - overflow[below], node, below, card_h, lines)
            for x, label_x, node, below, card_h, lines in plans
        ]

    y = top
    elements: list[str] = []
    title = spec.matrix_x_label.strip()
    if title:
        title_svg, title_h = _text(
            canvas_w / 2, y + 16.0, [title], font_size=16.0, weight=700,
            color=theme.text_color, font_family=theme.font_family,
        )
        elements.append(title_svg)
        y += title_h + 22.0

    # `max_above_h` already accounts for every "above" card's real row
    # depth/height - never a fixed guess that a tall clustered stack could
    # exceed and draw above this layout's own `top`.
    line_y = y + max_above_h + 20.0
    elements.append(
        f'<line x1="{line_x0:.1f}" y1="{line_y:.1f}" x2="{line_x1:.1f}" y2="{line_y:.1f}" '
        f'stroke="{theme.accent_color}" stroke-width="3" stroke-linecap="round"/>'
    )
    for cap_x in (line_x0, line_x1):
        elements.append(
            f'<line x1="{cap_x:.1f}" y1="{line_y - 9.0:.1f}" x2="{cap_x:.1f}" y2="{line_y + 9.0:.1f}" '
            f'stroke="{theme.accent_color}" stroke-width="3" stroke-linecap="round"/>'
        )
    low_label, high_label = spec.matrix_x_low.strip(), spec.matrix_x_high.strip()
    if low_label:
        elements.append(
            _anchored_label(
                line_x0, line_y + 32.0, low_label, width=150.0, color=theme.muted_color, theme=theme,
                size=12.5, weight=700, max_lines=1, anchor="start",
            )
        )
    if high_label:
        elements.append(
            _anchored_label(
                line_x1, line_y + 32.0, high_label, width=150.0, color=theme.muted_color, theme=theme,
                size=12.5, weight=700, max_lines=1, anchor="end",
            )
        )

    # Each position's own marker dot is deliberately plain (not
    # `class="diagram-box"`) and its label lives on a small card instead of
    # bare floating text - the exact same "plain axis marker + leader stem
    # + real diagram-box card" split `_layout_timeline` already uses, for
    # the same two reasons: a bare text label has near-zero measured area,
    # which starved this kind's occupancy_issues check (a real, confirmed
    # case: 3 short labels on an otherwise-wide canvas measured as only 3%
    # occupied); and a stem line touching a `diagram-box`-classed dot at
    # its OWN end was being misread as an edge crossing/running collinear
    # with that same dot's border by `edge_crosses_node`/
    # `edge_collinear_with_node_border`, neither of which happens once the
    # dot itself carries no `diagram-box` class for them to match against.
    palette = _cycling_palette(theme)
    max_below_drawn = 0.0
    for draw_index, (x, label_x, node, below, card_h, lines) in enumerate(plans):
        fill, stroke = palette[draw_index % len(palette)]
        elements.append(f'<circle cx="{x:.1f}" cy="{line_y:.1f}" r="7" fill="{stroke}" stroke="none"/>')
        stem_y1 = line_y + (7.0 if below else -7.0)
        card_top = line_y + stem_len if below else line_y - stem_len - card_h
        stem_y2 = card_top if below else card_top + card_h
        elements.append(
            f'<line x1="{x:.1f}" y1="{stem_y1:.1f}" x2="{label_x:.1f}" y2="{stem_y2:.1f}" '
            f'stroke="{stroke}" stroke-width="1.5"/>'
        )
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        title_tag = f"<title>{escape(tooltip)}</title>" if tooltip else ""
        label_svg, _lh = _text(
            label_x,
            card_top + card_h / 2 + _SPECTRUM_LABEL_SIZE * 0.35
            - (len(lines) - 1) * _SPECTRUM_LABEL_SIZE * LINE_HEIGHT / 2,
            lines, font_size=_SPECTRUM_LABEL_SIZE, weight=700, color=theme.text_color,
            font_family=theme.font_family, anchor="middle",
        )
        elements.append(
            f'<g class="diagram-node" tabindex="0" role="group">{title_tag}'
            f'<rect class="diagram-box" x="{label_x - card_w / 2:.1f}" y="{card_top:.1f}" width="{card_w:.1f}" '
            f'height="{card_h:.1f}" rx="7" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
            f"{label_svg}</g>"
        )
        if below:
            max_below_drawn = max(max_below_drawn, card_top + card_h - line_y)

    bottom = line_y + max_below_drawn + card_gap
    return elements, canvas_w, (bottom - top)


# ---------------------------------------------------------------------------
# iceberg: a visible tip (level 0) above a dashed waterline, a hidden mass
# (level >= 1, each deeper level WIDER) below it.
# ---------------------------------------------------------------------------

_ICEBERG_ROW_GAP = 22.0


def _iceberg_row(
    row_nodes: list[DiagramNode], *, cx: float, y: float, row_w: float, theme: TemplateTheme,
    fill: str, stroke: str,
) -> tuple[str, float]:
    count = len(row_nodes)
    gap = 14.0
    chip_w = max((row_w - (count - 1) * gap) / count, 110.0)
    total_w = count * chip_w + (count - 1) * gap
    x = cx - total_w / 2
    parts: list[str] = []
    max_h = 0.0
    for node in row_nodes:
        svg, h = _node_block(node, x=x, y=y, width=chip_w, theme=theme, colors=(fill, stroke))
        parts.append(svg)
        max_h = max(max_h, h)
        x += chip_w + gap
    return "".join(parts), max_h


def _layout_iceberg(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """The classic "visible tip, hidden mass" shape - level 0 nodes sit
    ABOVE a dashed waterline (the small, visible part of the idea), level
    >= 1 nodes sit below it in rows that grow WIDER with depth (the much
    larger hidden part) - an iceberg of conflict (the visible argument
    above the line, the unspoken needs/fears/history beneath it), a
    culture/competency iceberg (visible skills vs. hidden traits/values).
    Nodes sharing a level share one row, in `nodes` order. `is_usable()`
    already guarantees at least one node at level 0 and at least one at
    level >= 1, so neither zone is ever drawn empty."""
    rows: dict[int, list[DiagramNode]] = {}
    for node in nodes:
        rows.setdefault(max(node.level, 0), []).append(node)
    visible = rows.get(0, [])
    hidden_levels = sorted(lvl for lvl in rows if lvl >= 1)

    canvas_w = CANVAS_WIDTH
    cx = canvas_w / 2
    y = top
    elements: list[str] = []

    if visible:
        row_w = min(len(visible) * 220.0, canvas_w - 2 * MARGIN)
        row_svg, row_h = _iceberg_row(
            visible, cx=cx, y=y, row_w=row_w, theme=theme, fill=theme.surface_color, stroke=theme.accent_color,
        )
        elements.append(row_svg)
        y += row_h + 20.0

    waterline_y = y
    elements.append(
        f'<line x1="{MARGIN:.1f}" y1="{waterline_y:.1f}" x2="{canvas_w - MARGIN:.1f}" y2="{waterline_y:.1f}" '
        f'stroke="{theme.muted_color}" stroke-width="2" stroke-dasharray="6,5"/>'
    )
    elements.append(
        _anchored_label(
            canvas_w - MARGIN, waterline_y - 12.0, "Visible", width=90.0, color=theme.muted_color, theme=theme,
            size=11.0, weight=700, max_lines=1, anchor="end",
        )
    )
    elements.append(
        _anchored_label(
            canvas_w - MARGIN, waterline_y + 24.0, "Hidden", width=90.0, color=theme.muted_color, theme=theme,
            size=11.0, weight=700, max_lines=1, anchor="end",
        )
    )
    y = waterline_y + 30.0

    for depth_index, level in enumerate(hidden_levels):
        row_nodes = rows[level]
        row_w = min(canvas_w - 2 * MARGIN, 260.0 + depth_index * 90.0 + len(row_nodes) * 50.0)
        toward_white = max(0.82 - depth_index * 0.14, 0.15)
        fill = _tint(theme.accent_color, toward_white=toward_white)
        row_svg, row_h = _iceberg_row(
            row_nodes, cx=cx, y=y, row_w=row_w, theme=theme, fill=fill, stroke=theme.accent_color,
        )
        elements.append(row_svg)
        y += row_h + _ICEBERG_ROW_GAP

    bottom = y - (_ICEBERG_ROW_GAP if hidden_levels else 0.0)
    return elements, canvas_w, (bottom - top)


# ---------------------------------------------------------------------------
# feedback_loop_process: a linear chain (like `process`) plus one or more
# explicit backward "revise and go back" edges, drawn as a dashed side rail.
# ---------------------------------------------------------------------------


def _layout_feedback_loop_process(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A linear top-to-bottom chain of steps (same `_node_block` box
    stacking every sequential box-based kind in this module uses) PLUS one
    or more explicit "revise and go back" return edges - the scientific
    method (hypothesize -> test -> [back to hypothesize on failure] ->
    conclude), an Agile sprint (plan -> build -> review -> [back to plan]
    -> ship). Distinct from `cycle` (which always loops back to the very
    FIRST step, every time, by definition, and never also reads as a
    plain finishing sequence) - here the forward chain still reads exactly
    like `process`, and only an edge that explicitly goes backward (its
    target at or before its source in `nodes` order) draws as a dashed
    rail on the LEFT (mirroring `_layout_standard_flowchart`'s own
    right-side rail for a forward skip-ahead branch, so the two read as
    deliberately different conventions - back vs. ahead - at a glance),
    labelled with its own condition (e.g. "if it fails")."""
    if not nodes:
        return [], CANVAS_WIDTH, 0.0
    index_by_id = {n.id: i for i, n in enumerate(nodes) if n.id}
    has_backward = any(
        edge.source in index_by_id and edge.target in index_by_id
        and index_by_id[edge.target] <= index_by_id[edge.source]
        for edge in edges
    )
    box_w = 440.0
    canvas_w = CANVAS_WIDTH + (130.0 if has_backward else 0.0)
    cx = canvas_w / 2 + (65.0 if has_backward else 0.0)
    gap = 60.0
    y = top
    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    positions: list[tuple[float, float, float]] = []
    for node in nodes:
        svg, height = _node_block(node, x=cx - box_w / 2, y=y, width=box_w, theme=theme)
        elements.append(svg)
        positions.append((cx, y, y + height))
        y += height + gap

    for i in range(len(nodes) - 1):
        bottom = positions[i][2]
        next_top = positions[i + 1][1]
        elements.append(
            f'<line x1="{cx:.1f}" y1="{bottom:.1f}" x2="{cx:.1f}" y2="{next_top - 4.0:.1f}" '
            f'stroke="{theme.accent_color}" stroke-width="2.5" marker-end="url(#diagram-arrow)"/>'
        )

    base_rail_x = cx - box_w / 2 - 50.0
    rail_bands: list[tuple[float, float, float]] = []
    label_by_id = {n.id: n.label for n in nodes if n.id}
    # Diagram-correctness audit: a feedback/return edge's own label used to
    # be drawn directly beside its rail - the user explicitly said they
    # don't want text on the arrow at all. Collected here instead and
    # rendered as a plain numbered Key list below the diagram (see
    # _layout_standard_flowchart's identical fix for the same complaint).
    key_entries: list[tuple[str, str, str]] = []
    for edge in edges:
        si, ti = index_by_id.get(edge.source), index_by_id.get(edge.target)
        if si is None or ti is None or ti > si:
            continue  # a forward edge (already drawn above) or an unknown node
        x1, y1 = cx - box_w / 2, (positions[si][1] + positions[si][2]) / 2
        x2, y2 = cx - box_w / 2, (positions[ti][1] + positions[ti][2]) / 2
        y_lo, y_hi = min(y1, y2), max(y1, y2)
        rail_x = base_rail_x
        for lo, hi, used_rail in rail_bands:
            if y_lo < hi and lo < y_hi:
                rail_x = min(rail_x, used_rail - 40.0)
        rail_bands.append((y_lo, y_hi, rail_x))
        elements.append(_flowchart_side_connector(x1, y1, x2, y2, rail_x=rail_x, theme=theme))
        if edge.label.strip():
            key_entries.append((
                "", f"{label_by_id.get(edge.source, '')} → {label_by_id.get(edge.target, '')}",
                edge.label.strip(),
            ))

    bottom = positions[-1][2]
    if key_entries:
        key_rows, key_h = _key_table_rows(key_entries, top=bottom + 24.0, width=canvas_w - 2 * MARGIN, theme=theme)
        elements.extend(key_rows)
        bottom += 24.0 + key_h
    return elements, canvas_w, (bottom - top)


# ---------------------------------------------------------------------------
# causal_loop: factors around a ring, connected by curved, polarity-labelled
# ("+"/"-") arrows - the systems-thinking causal loop diagram notation.
# ---------------------------------------------------------------------------

_CAUSAL_NODE_R = 72.0
_CAUSAL_LABEL_SIZE = RING_LABEL_SIZE


def _parse_polarity(label: str) -> tuple[str, str]:
    """(sign, rest) - `sign` is "+"/"-"/"" (a leading reinforcing/balancing
    marker, see DiagramEdge.label's own docstring), `rest` is the label
    with that leading sign and any following whitespace stripped. A label
    with no leading sign returns ("", the whole trimmed label) - never a
    crash, never a dropped label."""
    text = label.strip()
    if text[:1] in ("+", "-"):
        return text[0], text[1:].strip()
    return "", text


def _layout_causal_loop(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """Factors arranged around a ring (the same even-angle-spacing
    convention `_layout_cycle`/`_layout_ring_process` already use),
    connected by curved, polarity-labelled arrows - a reinforcing link
    ("+": more of the source causes more of the target) or a balancing one
    ("-": more of the source causes LESS of it) - the standard systems-
    thinking "causal loop diagram" notation. Unlike `cycle`, an edge isn't
    limited to consecutive neighbours - any factor can drive any other,
    which is the whole point of a feedback system; each curve bows OUTWARD
    from the ring's own centre so two edges on opposite sides of the ring
    never cross through the middle the way a straight chord would."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0

    # Each node's circle grows past `_CAUSAL_NODE_R` to fit a long label
    # (see `_circle_node_size`'s own "never truncates" contract) - sizing
    # every node FIRST, before any position is chosen, means the ring's
    # own radius can be derived from the REAL largest circle rather than
    # the fixed minimum. A real, confirmed bug when it wasn't: a ring
    # radius picked from node COUNT alone (`count * 50.0`) stayed far too
    # small once several nodes grew past that estimate (long factor
    # labels), so the curved edges between nodes - sized to bow around
    # circles of the OLD, smaller assumed radius - cut straight through
    # neighbouring nodes that had since grown bigger.
    #
    # Unlike `_layout_radial_mindmap` (branch-to-centre only, so a single
    # adjacent-neighbour chord is the only pair that ever matters), an
    # edge here can connect ANY two nodes on the ring, at any angular
    # separation - a real, confirmed bug when this used the plain
    # adjacent-chord formula alone: two nodes ~103 degrees apart (not the
    # ~51 degree adjacent spacing the formula was solved for) still had
    # axis-aligned bounding SQUARES that overlapped even though their true
    # circle-to-circle distance did not, the same bounding-box-vs-true-
    # distance gap `_layout_radial_mindmap`'s own fix already documents -
    # worse here since it's not just the adjacent pair at risk, every
    # pairwise separation is. The flat `sqrt(2)` margin (the true maximum
    # that gap can ever reach, at any angle) covers every pair at once,
    # not just the adjacent one.
    sizings = [
        _circle_node_size(node.label, min_radius=_CAUSAL_NODE_R, font_size=_CAUSAL_LABEL_SIZE) for node in nodes
    ]
    max_node_r = max((r for _lines, r in sizings), default=_CAUSAL_NODE_R)
    radius = max(
        190.0,
        (2 * max_node_r + 30.0) / (2 * math.sin(math.pi / count)) * math.sqrt(2) if count >= 2 else 0.0,
    )
    cx = radius + max_node_r + 30.0
    cy = top + radius + max_node_r + 30.0
    canvas_w = 2 * cx

    centers: dict[str, tuple[float, float]] = {}
    radii: dict[str, float] = {}
    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    palette = _cycling_palette(theme)
    for index, node in enumerate(nodes):
        angle = (2 * math.pi * index / count) - math.pi / 2
        nx = cx + radius * math.cos(angle)
        ny = cy + radius * math.sin(angle)
        if node.id:
            centers[node.id] = (nx, ny)
            radii[node.id] = sizings[index][1]
        fill, stroke = palette[index % len(palette)]
        svg, _radius_used = _circle_node(
            node.label, cx=nx, cy=ny, theme=theme, number="", fill=fill, stroke=stroke,
            min_radius=_CAUSAL_NODE_R, font_size=_CAUSAL_LABEL_SIZE, detail=node.detail, sizing=sizings[index],
        )
        elements.append(svg)

    for edge in edges:
        a, b = centers.get(edge.source), centers.get(edge.target)
        if not a or not b or edge.source == edge.target:
            continue
        # Trimmed by each node's own REAL radius, not the fixed
        # `_CAUSAL_NODE_R` tried first - a real, confirmed bug: a label
        # long enough to grow its circle past that fixed minimum (see
        # `_circle_node_size`'s own "never truncates" contract) left the
        # edge's endpoint still computed from the smaller, stale radius,
        # landing it INSIDE that node's real, bigger circle - precisely
        # the `edge_crosses_node` failure this trim exists to prevent.
        r_source, r_target = radii[edge.source], radii[edge.target]
        sign, rest = _parse_polarity(edge.label)
        x1, y1 = a
        x2, y2 = b
        dist = max(math.hypot(x2 - x1, y2 - y1), 1.0)
        ux, uy = (x2 - x1) / dist, (y2 - y1) / dist
        sx, sy = x1 + ux * r_source, y1 + uy * r_source
        tx, ty = x2 - ux * r_target, y2 - uy * r_target
        mx, my = (sx + tx) / 2, (sy + ty) / 2
        # A bow PERPENDICULAR to the source->target direction, scaled with
        # the chord's own length - not the fixed 34px tried first, and not
        # bowed toward/away from the ring's centre. A real, confirmed bug
        # with both of those: a short, fixed bow cleared the gap between
        # ADJACENT nodes fine, but a longer edge connecting two nodes
        # several positions apart has a chord that cuts much closer to the
        # ring's own middle, where it was passing straight through an
        # UNRELATED node sitting on the arc between the two endpoints - a
        # small, constant bow never grew to route around it. The direction
        # also used to come from (midpoint - centre), which degenerates
        # (near divide-by-noise) for two nearly-diametric nodes, whose
        # midpoint sits almost exactly ON the centre; the chord's own
        # perpendicular is always well-defined instead, from the two real
        # endpoints, however far apart they are.
        perp_x, perp_y = -uy, ux
        side = 1.0 if (perp_x * (mx - cx) + perp_y * (my - cy)) >= 0 else -1.0
        bow = min(max(dist * 0.22, max_node_r * 0.6), radius * 0.9)
        ctrl = (mx + perp_x * side * bow, my + perp_y * side * bow)
        elements.append(
            f'<path d="M{sx:.1f},{sy:.1f} Q{ctrl[0]:.1f},{ctrl[1]:.1f} {tx:.1f},{ty:.1f}" '
            f'fill="none" stroke="{theme.accent_color}" stroke-width="2.5" marker-end="url(#diagram-arrow)"/>'
        )
        label_x, label_y = ctrl
        if sign:
            badge_color = "#16a34a" if sign == "+" else "#dc2626"
            elements.append(
                f'<circle cx="{label_x:.1f}" cy="{label_y:.1f}" r="13" fill="#ffffff" '
                f'stroke="{badge_color}" stroke-width="2.5"/>'
                f'<text x="{label_x:.1f}" y="{label_y + 5.5:.1f}" font-size="16" font-weight="800" '
                f'fill="{badge_color}" text-anchor="middle" '
                f'font-family="{escape(theme.font_family)}">{escape(sign)}</text>'
            )
        if rest:
            text_y = label_y + (28.0 if sign else 6.0)
            elements.append(
                _anchored_label(
                    label_x, text_y, rest, width=140.0, color=theme.muted_color, theme=theme,
                    size=11.5, weight=600, max_lines=2, anchor="middle",
                )
            )

    bottom = cy + radius + max_node_r + 30.0
    return elements, canvas_w, (bottom - top)


# ---------------------------------------------------------------------------
# input_process_output: the classic three-zone "black box" systems diagram.
# ---------------------------------------------------------------------------

_IPO_ZONE_LABELS = {"input": "INPUT", "process": "PROCESS", "output": "OUTPUT"}
_IPO_ZONE_COLORS = {
    "input": ("#dbeafe", "#1d4ed8"),
    "process": ("#fef9c3", "#b45309"),
    "output": ("#dcfce7", "#15803d"),
}


def _layout_ipo(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """Three zones side by side - INPUT, PROCESS, OUTPUT - the classic
    systems/programming "black box" diagram: what goes in, what happens to
    it, what comes out. A node's `shape_role` ("input"/"process"/"output",
    "" defaulting to "process") decides its zone; nodes within a zone
    stack top to bottom in `nodes` order, connected to the next step
    within their own zone, and the LAST node of one zone connects to the
    FIRST node of the next (input -> process -> output) - the one flow
    this kind ever draws between zones. An empty zone (no node used that
    `shape_role`) simply draws its header with nothing under it and no
    connector into/out of it - never a hard failure."""
    zones: dict[str, list[DiagramNode]] = {"input": [], "process": [], "output": []}
    for node in nodes:
        role = node.shape_role.strip().lower()
        zones[role if role in zones else "process"].append(node)

    zone_w = 260.0
    gap_x = 56.0
    canvas_w = max(CANVAS_WIDTH, 3 * zone_w + 2 * gap_x + 2 * MARGIN)
    xs = {
        "input": MARGIN + zone_w / 2,
        "process": canvas_w / 2,
        "output": canvas_w - MARGIN - zone_w / 2,
    }
    header_h = 36.0
    header_gap = 20.0
    node_gap = 26.0
    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    zone_positions: dict[str, list[tuple[float, float, float]]] = {}
    max_bottom = top + header_h
    for role in ("input", "process", "output"):
        fill, stroke = _IPO_ZONE_COLORS[role]
        zx = xs[role]
        elements.append(
            f'<rect x="{zx - zone_w / 2:.1f}" y="{top:.1f}" width="{zone_w:.1f}" height="{header_h:.1f}" '
            f'rx="8" fill="{stroke}"/>'
            f'<text x="{zx:.1f}" y="{top + header_h / 2 + 5.0:.1f}" font-size="13" font-weight="800" '
            f'fill="#ffffff" text-anchor="middle" letter-spacing="1.5" '
            f'font-family="{escape(theme.font_family)}">{_IPO_ZONE_LABELS[role]}</text>'
        )
        y = top + header_h + header_gap
        positions: list[tuple[float, float, float]] = []
        for node in zones[role]:
            svg, height = _node_block(node, x=zx - zone_w / 2, y=y, width=zone_w, theme=theme, colors=(fill, stroke))
            elements.append(svg)
            positions.append((zx, y, y + height))
            y += height + node_gap
        zone_positions[role] = positions
        max_bottom = max(max_bottom, y - node_gap if positions else top + header_h + header_gap)

    for role in ("input", "process", "output"):
        positions = zone_positions[role]
        for i in range(len(positions) - 1):
            x, _top_i, bottom = positions[i]
            _x2, top2, _bottom2 = positions[i + 1]
            elements.append(
                f'<line x1="{x:.1f}" y1="{bottom:.1f}" x2="{x:.1f}" y2="{top2 - 4.0:.1f}" '
                f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
            )

    order = ["input", "process", "output"]
    for zone_a, zone_b in zip(order, order[1:]):
        pos_a, pos_b = zone_positions[zone_a], zone_positions[zone_b]
        if not pos_a or not pos_b:
            continue
        ax, ay = pos_a[-1][0] + zone_w / 2, (pos_a[-1][1] + pos_a[-1][2]) / 2
        bx, by = pos_b[0][0] - zone_w / 2, (pos_b[0][1] + pos_b[0][2]) / 2
        mid_x1, mid_x2 = ax + gap_x / 2, bx - gap_x / 2
        mid_y = (ay + by) / 2
        elements.append(
            f'<path d="M{ax:.1f},{ay:.1f} L{mid_x1:.1f},{ay:.1f} L{mid_x1:.1f},{mid_y:.1f} '
            f'L{mid_x2:.1f},{mid_y:.1f} L{mid_x2:.1f},{by:.1f} L{bx:.1f},{by:.1f}" '
            f'fill="none" stroke="{theme.accent_color}" stroke-width="2.5" stroke-linejoin="round" '
            f'marker-end="url(#diagram-arrow)"/>'
        )

    return elements, canvas_w, (max_bottom - top)


# ---------------------------------------------------------------------------
# ranked_bars: one horizontal bar per node, sorted by value_pct (highest
# first) - "top factors by importance", survey results, a ranked checklist.
# ---------------------------------------------------------------------------

_RANKED_BAR_LABEL_SIZE = RING_LABEL_SIZE


def _layout_ranked_bars(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A horizontal bar per node, sorted by `value_pct` (highest first,
    a node with none set sorts last, drawing a zero-length bar rather than
    guessing a value), bar length proportional to that value - "top
    factors by importance", survey results, a ranked checklist. Distinct
    from `progress_rings` (independent circular gauges with no implied
    ranking between them) and `gantt_chart` (a schedule, not a ranking)."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0
    ordered = sorted(nodes, key=lambda n: n.value_pct if n.value_pct is not None else -1.0, reverse=True)
    canvas_w = CANVAS_WIDTH
    # UI/UX visual-quality pass: a reference infographic deck's own
    # "bar chart with icons" layout (a small coloured icon circle beside
    # each row's label) was the one visual touch this kind was missing
    # next to its sibling kinds, most of which already pair an icon with
    # their text via `_icon_badge`/`_draw_icon` elsewhere in this module.
    # The gutter is reserved for EVERY row regardless of whether that
    # row's own icon actually resolves (`_draw_icon` returns "" for an
    # unrecognised/blank one) - a row with no icon just leaves the gutter
    # empty - so every label wraps against the same width and stays
    # vertically aligned with its neighbours either way.
    _RANKED_BAR_ICON_R = 16.0
    icon_gutter = 2 * _RANKED_BAR_ICON_R + 14.0
    label_w = 220.0
    bar_x0 = MARGIN + label_w + 20.0
    bar_max_w = canvas_w - MARGIN - bar_x0 - 50.0
    bar_h = 28.0
    row_gap = 20.0
    max_value = max((n.value_pct or 0.0 for n in ordered), default=0.0) or 100.0

    y = top
    elements: list[str] = []
    palette = _cycling_palette(theme)
    for index, node in enumerate(ordered):
        value = node.value_pct if node.value_pct is not None else 0.0
        bar_w = max((value / max_value) * bar_max_w, 4.0)
        fill, stroke = palette[index % len(palette)]
        # Unbounded (999, not the 2 first tried) - a real, confirmed
        # truncation: a long label ("Network infrastructure failures
        # across data centers") needed 3 lines and hit `_wrap`'s own
        # ellipsis fallback at a 2-line cap even though `row_h` below
        # already grows to fit however many lines come back, the same
        # "the cap, not the growth logic, was the actual bug" pattern
        # this module's other box-based kinds already learned from.
        label_lines = _wrap(
            node.label, font_size=_RANKED_BAR_LABEL_SIZE, width=label_w - icon_gutter, max_lines=999, bold=True
        )
        label_h = len(label_lines) * _RANKED_BAR_LABEL_SIZE * LINE_HEIGHT
        row_h = max(bar_h, label_h, 2 * _RANKED_BAR_ICON_R)
        label_svg, _lh = _text(
            MARGIN + label_w,
            y + row_h / 2 + _RANKED_BAR_LABEL_SIZE * 0.35 - (len(label_lines) - 1) * _RANKED_BAR_LABEL_SIZE * LINE_HEIGHT / 2,
            label_lines, font_size=_RANKED_BAR_LABEL_SIZE, weight=700, color=theme.text_color,
            font_family=theme.font_family, anchor="end",
        )
        icon_cx = MARGIN + _RANKED_BAR_ICON_R
        icon_cy = y + row_h / 2
        icon_pictogram = _draw_icon(node.icon, cx=icon_cx, cy=icon_cy, r=_RANKED_BAR_ICON_R * 0.56, color="#ffffff")
        icon_svg = (
            f'<circle cx="{icon_cx:.1f}" cy="{icon_cy:.1f}" r="{_RANKED_BAR_ICON_R:.1f}" fill="{stroke}" '
            f'filter="url(#{_SHADOW_FILTER_ID})"/>'
            f"{_sheen_overlay_circle(icon_cx, icon_cy, _RANKED_BAR_ICON_R)}"
            f"{icon_pictogram}"
            if icon_pictogram
            else ""
        )
        bar_y = y + (row_h - bar_h) / 2
        value_text = (
            f'<text x="{bar_x0 + bar_w + 10.0:.1f}" y="{y + row_h / 2 + 5.0:.1f}" font-size="13" '
            f'font-weight="700" fill="{theme.muted_color}" '
            f'font-family="{escape(theme.font_family)}">{int(round(value))}</text>'
            if node.value_pct is not None else ""
        )
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        elements.append(
            f'<g class="diagram-node" tabindex="0" role="group">'
            f'{f"<title>{escape(tooltip)}</title>" if tooltip else ""}'
            f"{icon_svg}{label_svg}"
            f'<rect class="diagram-box" x="{bar_x0:.1f}" y="{bar_y:.1f}" width="{bar_w:.1f}" height="{bar_h:.1f}" '
            f'rx="6" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
            f"{value_text}</g>"
        )
        y += row_h + row_gap

    return elements, canvas_w, (y - row_gap - top)


# ---------------------------------------------------------------------------
# acronym_breakdown: a chain of hexagons, one per letter of an acronym
# (PEST, SWOT, SMART, ADDIE...), each paired with an alternating external
# callout - the one genuinely new, broadly-reusable layout idea surfaced by
# auditing a reference infographic deck's own ~120 slide variants (most of
# which turned out to be cosmetic restyles of kinds this module already
# has - chevrons, cycles, pyramids, icon-badge rows - this was the one
# structurally distinct, course-relevant exception: training/course content
# introduces a named acronym constantly, and nothing existing drew "one
# letter -> one word -> one explanation" as its own first-class shape).
# ---------------------------------------------------------------------------

_ACRONYM_LETTER_SIZE = 34.0
_ACRONYM_WORD_SIZE = 14.5
_ACRONYM_DETAIL_SIZE = 13.0


def _layout_acronym_breakdown(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """One hexagon per node, left to right, each showing a big letter -
    ALWAYS derived from the node's own `label` (its first character,
    upper-cased), never a separate model-authored field - so the letter
    can never mismatch the word it's supposed to stand for. The full word
    (`label`) sits below the letter, inside the same hexagon. `detail`
    (the explanation of what that letter/word means), when set, draws as
    an external callout connected to the hexagon by a short leader line -
    alternating above/below by index, the same convention
    `_layout_spectrum` already uses for its own floating cards - keeping
    every callout clear of its neighbours without any collision-avoidance
    nudging, since (unlike spectrum's data-positioned cards) these
    hexagons sit at fixed, evenly-spaced columns by construction. A node
    with no `detail` simply gets no callout (never an empty floating box)
    - still appears in the Key table below with its full letter/word/
    detail triple, the same "nothing is ever silently dropped" guarantee
    every other kind in this module gives."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0
    hex_r = 58.0
    spacing = hex_r * 1.9
    # Real, confirmed bug (the same category already fixed for puzzle_pieces/
    # nested_circles/spectrum elsewhere in this module): a callout box width
    # derived only from the fixed hexagon spacing, with no regard for how
    # wide any actual detail text's longest single WORD is, force-broke an
    # entirely ordinary word mid-syllable ("Demographics" -> "Demographi"/
    # "cs") the moment it exceeded that width - widening `spacing` itself
    # (not just the callout box) up front, before any position is chosen,
    # keeps every callout's box centred under/over its own hexagon exactly
    # as before, just wider when the content genuinely needs it.
    longest_detail_word = max((w for n in nodes for w in n.detail.split()), key=len, default="")
    min_callout_w = len(longest_detail_word) * _ACRONYM_DETAIL_SIZE * _SANS_RATIO + 20.0 + 16.0
    spacing = max(spacing, min_callout_w + 16.0)
    # Same bug, same fix, a second time over: the big in-hexagon WORD is
    # frequently a single long noun with no space to wrap at ("Opportunities",
    # "Environment", "Accountability") - real, confirmed failure: at the
    # original fixed hex_r, "Opportunities" truncated to "Opportuniti…"
    # because the height budget below only ever allowed ONE line at base
    # size, so the shrink loop "succeeded" on its very first (largest, still
    # truncated) try and never got the chance to shrink toward a size that
    # actually fits - the exact "stops as soon as line count <= max_lines"
    # trap this module's other _fit_boxed_text callers already have to
    # watch for. Widening hex_r itself for a genuinely long word (not just
    # giving the shrink loop more room) keeps the common case - short,
    # ordinary acronym words - at the normal, compact size.
    longest_label_word = max((w for n in nodes for w in n.label.split()), key=len, default="")
    # +1 char of slack (the ratio is an approximation of real font metrics,
    # not an exact measurement) and the same `_fit_boxed_text` padding
    # (2 * 6.0, its own default) the actual call below will subtract from
    # whatever width it's given - both confirmed necessary: without them, a
    # hex_r computed to the bare theoretical minimum still occasionally
    # left `_wrap` one character short, force-breaking the word anyway.
    min_hex_r_for_word = (
        (len(longest_label_word) + 1) * _ACRONYM_WORD_SIZE * _BOLD_RATIO + 12.0
    ) / 1.5
    hex_r = max(hex_r, min_hex_r_for_word)
    spacing = max(spacing, hex_r * 1.9)
    canvas_w = max(CANVAS_WIDTH, count * spacing + 2 * MARGIN)
    start_x = (canvas_w - (count - 1) * spacing) / 2
    callout_w = spacing - 16.0

    def _callout_lines(node: DiagramNode) -> list[str]:
        detail = node.detail.strip()
        if not detail:
            return []
        return _wrap(detail, font_size=_ACRONYM_DETAIL_SIZE, width=callout_w - 20.0, max_lines=999, bold=False)

    above_h = [0.0]
    below_h = [0.0]
    for index, node in enumerate(nodes):
        lines = _callout_lines(node)
        if not lines:
            continue
        box_h = len(lines) * _ACRONYM_DETAIL_SIZE * LINE_HEIGHT + 20.0
        if index % 2 == 0:
            above_h.append(box_h)
        else:
            below_h.append(box_h)
    max_above_h = max(above_h)
    max_below_h = max(below_h)
    leader_gap = 16.0

    cy = top + (max_above_h + leader_gap if max_above_h else 0.0) + hex_r
    elements: list[str] = []
    key_entries: list[tuple[str, str, str]] = []

    for index, node in enumerate(nodes):
        cx = start_x + index * spacing
        # `_cycling_color_bold` (not `_cycling_palette` directly) so a manual
        # per-node colour override from the Edit Visuals editor is honoured
        # here too, the same "every ring/wheel/cycle-style kind already does
        # this" convention that helper's own docstring documents. The hex's
        # letter/word text colour is derived from `fill` itself via
        # `_readable_text_colors`, not hardcoded - this kind's own solid,
        # dark hexagon fill needs white text, the opposite of the pale-fill
        # case this comment used to describe.
        fill, stroke = _cycling_color_bold(node, theme, index)
        label_color, _detail_color = _readable_text_colors(fill, theme)
        letter = (node.label.strip()[:1] or "?").upper()
        points = " ".join(
            f"{cx + hex_r * math.cos(math.radians(-90 + 60 * i)):.1f},"
            f"{cy + hex_r * math.sin(math.radians(-90 + 60 * i)):.1f}"
            for i in range(6)
        )
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        parts.append(
            f'<polygon class="diagram-box" points="{points}" fill="{fill}" stroke="{stroke}" '
            f'stroke-width="2" filter="url(#{_SHADOW_FILTER_ID})"/>'
        )
        letter_svg, _lh = _text(
            cx, cy - hex_r * 0.14, [letter], font_size=_ACRONYM_LETTER_SIZE, weight=800,
            color=label_color, font_family=theme.font_family, anchor="middle",
        )
        parts.append(letter_svg)
        parts.append(
            # height=hex_r (not the originally-tried hex_r*0.6) so the shrink
            # loop has room to try a 2-line wrap at base_size before giving
            # up - at the smaller height, an unbreakable single long word
            # ("Opportunities") only ever got ONE line's worth of budget, so
            # the loop "succeeded" on its very first, still-truncated try and
            # never explored a smaller font that would have fit on one
            # line - see the hex_r widening above for the full story.
            _fit_boxed_text(
                cx, cy + hex_r * 0.44, node.label, width=hex_r * 1.5, height=hex_r,
                color=label_color, theme=theme, base_size=_ACRONYM_WORD_SIZE, min_size=10.5, weight=700,
            )
        )
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')

        lines = _callout_lines(node)
        if lines:
            box_h = len(lines) * _ACRONYM_DETAIL_SIZE * LINE_HEIGHT + 20.0
            box_x = cx - callout_w / 2
            if index % 2 == 0:
                box_y = cy - hex_r - leader_gap - box_h
                leader_y2 = cy - hex_r
            else:
                box_y = cy + hex_r + leader_gap
                leader_y2 = cy + hex_r
            elements.append(
                f'<line x1="{cx:.1f}" y1="{box_y + (box_h if index % 2 == 0 else 0.0):.1f}" '
                f'x2="{cx:.1f}" y2="{leader_y2:.1f}" stroke="{stroke}" stroke-width="1.5"/>'
            )
            elements.append(
                f'<rect class="diagram-box" x="{box_x:.1f}" y="{box_y:.1f}" width="{callout_w:.1f}" '
                f'height="{box_h:.1f}" rx="8" fill="{theme.surface_color}" stroke="{stroke}" stroke-width="1.5"/>'
            )
            text_svg, _th = _text(
                cx, box_y + 10.0 + _ACRONYM_DETAIL_SIZE * 0.8, lines, font_size=_ACRONYM_DETAIL_SIZE,
                weight=500, color=theme.text_color, font_family=theme.font_family, anchor="middle",
            )
            elements.append(text_svg)

        key_entries.append((letter, node.label, node.detail))

    bottom = cy + hex_r + (max_below_h + leader_gap if max_below_h else 0.0)
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(key_entries, top=bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme)
    elements.extend(key_elements)
    return elements, canvas_w, (bottom + key_gap + key_h - top)


# ---------------------------------------------------------------------------
# bowtie_diagram: real risk-analysis shape (hazard investigation, safety
# training, incident review) - causes fan in from the left to a single
# central risk EVENT, consequences fan back out to the right, and a
# vertical stack of barrier checkpoints sits in each "neck" - never
# confused with `hourglass_diagram` (a vertical stack of categorical
# layers narrowing to a waist, no causal/event/barrier semantics at all).
# ---------------------------------------------------------------------------

_BOWTIE_ROLE_COLORS = {
    "cause": ("#fde68a", "#b45309"),       # amber - a hazard/trigger
    "event": ("#fecaca", "#b91c1c"),       # red - the one central risk
    "consequence": ("#fecaca", "#991b1b"),  # darker red - a bad outcome
    "barrier": ("#bfdbfe", "#1d4ed8"),     # blue - a protective control
}
# Reference sizes at scale 1.0 - _layout_bowtie_diagram shrinks every one of
# these (and the font) together by a single `scale` factor, exactly the
# "shrink font and geometry together until the canvas clears the page's
# readability floor" pattern network_mesh/causal_loop already use (see
# their own `_size_at`/shrink-loop comments) - never applied to this kind
# before because its earlier version used fixed-pixel box widths that
# didn't shrink with font at all. A real, confirmed case: a bowtie with 2
# barriers per neck (a perfectly ordinary real-world count, not a stress
# test) pushed the canvas past 1150px at these reference sizes - comfortably
# past readable once scaled down to the page's real CONTENT_WIDTH. Because
# every one of these scales by the exact same factor, the word-fit ratio
# `width / font_size` that keeps a long control name on one line is
# preserved at any scale, so shrinking here can't reintroduce the force-
# break/ellipsis bug `_BOWTIE_BARRIER_W` was widened to fix above.
_BOWTIE_SIDE_W = 190.0
_BOWTIE_BARRIER_W = 150.0
_BOWTIE_EVENT_W = 160.0
_BOWTIE_ROW_H = 64.0
_BOWTIE_ROW_GAP = 18.0
_BOWTIE_GAP = 44.0
_BOWTIE_BARRIER_GAP = 20.0
# 11*CANVAS_WIDTH/CONTENT_WIDTH (~14.54) is the floor every kind needs to
# clear even at the shared minimum canvas (880px) - 14.0 sat just under it.
_BOWTIE_LABEL_SIZE = 15.0
_BOWTIE_MIN_LABEL_SIZE = 10.5


def _bowtie_role(node: DiagramNode) -> str:
    role = node.shape_role.strip().lower()
    return role if role in _BOWTIE_ROLE_COLORS else "consequence"


def _bowtie_side_box(node: DiagramNode, *, x: float, cy: float, w: float, h: float, font_size: float, theme: TemplateTheme) -> str:
    fill, stroke = _BOWTIE_ROLE_COLORS[_bowtie_role(node)]
    tooltip = node.label.strip()
    if node.detail.strip():
        tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
    parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
    parts.append(
        f'<rect class="diagram-box" x="{x:.1f}" y="{cy - h / 2:.1f}" width="{w:.1f}" height="{h:.1f}" '
        f'rx="10" fill="{fill}" stroke="{stroke}" stroke-width="2" filter="url(#{_SHADOW_FILTER_ID})"/>'
    )
    parts.append(
        _fit_boxed_text(
            x + w / 2, cy, node.label, width=w - 20.0, height=h - 14.0,
            color=theme.text_color, theme=theme, base_size=font_size, min_size=font_size * 0.75, weight=700,
        )
    )
    return f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>'


def _layout_bowtie_diagram(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """`shape_role` drives everything: exactly one "event" node (the
    central risk, drawn as a diamond - any EXTRA one is simply drawn as a
    second row rather than crashing, so a model mistake degrades instead of
    breaking); "cause" nodes fan in from the left; "consequence" nodes (and
    any node left at the "" default - the common, forgiving case for a
    model that only remembered to tag the event) fan out to the right;
    "barrier" nodes split into two checkpoint stacks by `lane` -
    "prevention" sits in the left neck (stops a cause reaching the event),
    "recovery" sits in the right neck (limits a consequence after the
    event already happened) - a blank/unrecognised lane defaults to
    "prevention" rather than silently dropping a barrier the model forgot
    to tag a side for."""
    causes = [n for n in nodes if _bowtie_role(n) == "cause"]
    events = [n for n in nodes if _bowtie_role(n) == "event"]
    consequences = [n for n in nodes if _bowtie_role(n) == "consequence"]
    barriers = [n for n in nodes if _bowtie_role(n) == "barrier"]
    prevention = [b for b in barriers if b.lane.strip().lower() != "recovery"]
    recovery = [b for b in barriers if b.lane.strip().lower() == "recovery"]
    if not events:
        events = [DiagramNode(id="_event", label="Risk Event")]

    # Every dimension below scales together by one `scale` factor (shrunk
    # just enough to clear the page's readability floor - see the
    # constants' own docstring above) so the width/font-size ratio that
    # keeps a long barrier label on one line never changes, at any scale.
    def _size_at(scale: float) -> dict:
        row_h = _BOWTIE_ROW_H * scale
        row_gap = _BOWTIE_ROW_GAP * scale
        side_w = _BOWTIE_SIDE_W * scale
        barrier_w = _BOWTIE_BARRIER_W * scale
        barrier_gap = _BOWTIE_BARRIER_GAP * scale
        event_w = _BOWTIE_EVENT_W * scale
        event_h = event_w * (110.0 / 160.0)
        gap = _BOWTIE_GAP * scale
        prevention_w = (
            len(prevention) * barrier_w + max(len(prevention) - 1, 0) * barrier_gap if prevention else 0.0
        )
        recovery_w = len(recovery) * barrier_w + max(len(recovery) - 1, 0) * barrier_gap if recovery else 0.0

        cause_x = MARGIN
        apex_left_x = cause_x + side_w + gap
        event_left = apex_left_x + (prevention_w + 2 * gap if prevention else gap)
        event_cx = event_left + event_w / 2
        event_right = event_cx + event_w / 2
        apex_right_x = event_right + (recovery_w + 2 * gap if recovery else gap)
        consequence_x = apex_right_x + gap
        canvas_w = max(CANVAS_WIDTH, consequence_x + side_w + MARGIN)
        return dict(
            row_h=row_h, row_gap=row_gap, side_w=side_w, barrier_w=barrier_w, barrier_gap=barrier_gap,
            event_w=event_w, event_h=event_h, gap=gap, cause_x=cause_x, apex_left_x=apex_left_x,
            event_left=event_left, event_cx=event_cx, event_right=event_right, apex_right_x=apex_right_x,
            consequence_x=consequence_x, canvas_w=canvas_w,
        )

    font_size = _BOWTIE_LABEL_SIZE
    scale = 1.0
    sizes = _size_at(scale)
    while sizes["canvas_w"] * _MIN_READABLE_PX > font_size * CONTENT_WIDTH and font_size > _BOWTIE_MIN_LABEL_SIZE:
        scale = max(_BOWTIE_MIN_LABEL_SIZE / _BOWTIE_LABEL_SIZE, scale * 0.92)
        font_size = _BOWTIE_LABEL_SIZE * scale
        sizes = _size_at(scale)

    row_h, row_gap = sizes["row_h"], sizes["row_gap"]
    side_w, barrier_w, barrier_gap = sizes["side_w"], sizes["barrier_w"], sizes["barrier_gap"]
    event_w, event_h, gap = sizes["event_w"], sizes["event_h"], sizes["gap"]
    cause_x, apex_left_x = sizes["cause_x"], sizes["apex_left_x"]
    event_left, event_cx, event_right = sizes["event_left"], sizes["event_cx"], sizes["event_right"]
    apex_right_x, consequence_x, canvas_w = sizes["apex_right_x"], sizes["consequence_x"], sizes["canvas_w"]

    side_rows = max(len(causes), len(consequences), 1)
    side_h = side_rows * row_h + (side_rows - 1) * row_gap
    content_h = max(side_h, row_h, event_h)
    mid_y = top + content_h / 2

    elements: list[str] = []

    def _rows_y(count: int, row_height: float) -> list[float]:
        span = count * row_height + (count - 1) * row_gap if count else 0.0
        start = mid_y - span / 2 + row_height / 2
        return [start + i * (row_height + row_gap) for i in range(count)]

    cause_ys = _rows_y(len(causes), row_h)
    consequence_ys = _rows_y(len(consequences), row_h)

    cause_stroke = _BOWTIE_ROLE_COLORS["cause"][1]
    consequence_stroke = _BOWTIE_ROLE_COLORS["consequence"][1]
    for cy_ in cause_ys:
        elements.append(
            f'<line x1="{cause_x + side_w:.1f}" y1="{cy_:.1f}" x2="{apex_left_x:.1f}" y2="{mid_y:.1f}" '
            f'stroke="{cause_stroke}" stroke-width="2"/>'
        )
    for cy_ in consequence_ys:
        elements.append(
            f'<line x1="{apex_right_x:.1f}" y1="{mid_y:.1f}" x2="{consequence_x:.1f}" y2="{cy_:.1f}" '
            f'stroke="{consequence_stroke}" stroke-width="2"/>'
        )
    elements.append(
        f'<line x1="{apex_left_x:.1f}" y1="{mid_y:.1f}" x2="{event_left:.1f}" y2="{mid_y:.1f}" '
        f'stroke="{cause_stroke}" stroke-width="2.5"/>'
    )
    elements.append(
        f'<line x1="{event_right:.1f}" y1="{mid_y:.1f}" x2="{apex_right_x:.1f}" y2="{mid_y:.1f}" '
        f'stroke="{consequence_stroke}" stroke-width="2.5"/>'
    )

    for node, cy_ in zip(causes, cause_ys):
        elements.append(_bowtie_side_box(node, x=cause_x, cy=cy_, w=side_w, h=row_h, font_size=font_size, theme=theme))
    for node, cy_ in zip(consequences, consequence_ys):
        elements.append(
            _bowtie_side_box(node, x=consequence_x, cy=cy_, w=side_w, h=row_h, font_size=font_size, theme=theme)
        )

    barrier_fill, barrier_stroke = _BOWTIE_ROLE_COLORS["barrier"]
    for row_start_x, group_nodes in ((apex_left_x + gap, prevention), (event_right + gap, recovery)):
        for col, node in enumerate(group_nodes):
            bx = row_start_x + col * (barrier_w + barrier_gap)
            tooltip = node.label.strip()
            if node.detail.strip():
                tooltip = f"{tooltip} — {node.detail.strip()}" if tooltip else node.detail.strip()
            parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
            parts.append(
                f'<rect class="diagram-box" x="{bx:.1f}" y="{mid_y - row_h / 2:.1f}" '
                f'width="{barrier_w:.1f}" height="{row_h:.1f}" rx="6" fill="{barrier_fill}" '
                f'stroke="{barrier_stroke}" stroke-width="2" filter="url(#{_SHADOW_FILTER_ID})"/>'
            )
            parts.append(
                _fit_boxed_text(
                    bx + barrier_w / 2, mid_y, node.label, width=barrier_w - 14.0,
                    height=row_h - 12.0, color=theme.text_color, theme=theme,
                    base_size=font_size * 0.86, min_size=font_size * 0.64, weight=700,
                )
            )
            elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')

    event_fill, event_stroke = _BOWTIE_ROLE_COLORS["event"]
    for node in events:
        elements.append(
            _draw_diamond(
                node, cx=event_cx, cy=mid_y, width=event_w, height=event_h, theme=theme,
                colors=(event_fill, event_stroke), base_size=font_size, min_size=font_size * 0.72,
            )
        )

    key_entries = [
        (("E" if _bowtie_role(n) == "event" else "C" if _bowtie_role(n) == "cause"
          else "B" if _bowtie_role(n) == "barrier" else "X"), n.label, n.detail)
        for n in (events + causes + prevention + recovery + consequences)
    ]
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(key_entries, top=top + content_h + key_gap, width=canvas_w - 2 * MARGIN, theme=theme)
    elements.extend(key_elements)
    return elements, canvas_w, (content_h + key_gap + key_h)


# ---------------------------------------------------------------------------
# raci_matrix (kind == "raci_matrix") - a role x task RACI chart: rows are
# tasks, columns are roles (same `DiagramNode.properties` dict-column reuse
# `_layout_comparison`/`_comparison_table_keys` already use), each cell a
# coloured R/A/C/I badge instead of free text - the standard RACI
# convention. A legend explaining all four letters is always drawn below.
# ---------------------------------------------------------------------------

_RACI_LETTER_COLORS = {
    # Solid, saturated fills (not the pastel-fill/dark-stroke pairing used
    # elsewhere in this module) - a badge is the ENTIRE visible surface of
    # its cell, so a light pastel here reads as washed-out at a glance; a
    # dedicated per-kind constant (not the shared _cycling_palette), so
    # darkening it can't regress any other kind's own look.
    "R": ("#1d4ed8", "#1e3a8a"),  # blue - Responsible
    "A": ("#b45309", "#78350f"),  # amber - Accountable
    "C": ("#15803d", "#14532d"),  # green - Consulted
    "I": ("#4b5563", "#1f2937"),  # grey - Informed
}
_RACI_ROW_LABEL_W = 170.0
_RACI_MIN_COL_W = 90.0
_RACI_HEADER_SIZE = 16.0
_RACI_ROW_LABEL_SIZE = 15.0
_RACI_BADGE_R = 16.0
_RACI_ROW_PAD_Y = 12.0


def _raci_letter(raw: str) -> str:
    """The first character of a cell's raw RACI text, uppercased - blank or
    anything outside R/A/C/I draws as a plain "—" cell instead (a model
    typo degrades gracefully, never a crash or a misleading badge)."""
    letter = raw.strip()[:1].upper()
    return letter if letter in _RACI_LETTER_COLORS else ""


def _layout_raci_matrix(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    tasks = [n for n in nodes if n.label.strip()]
    if not tasks:
        return [], 0.0
    roles, _ = _comparison_table_keys(tasks)
    if not roles:
        return [], 0.0

    available = CANVAS_WIDTH - 2 * MARGIN
    row_label_w = _RACI_ROW_LABEL_W
    col_w = (available - row_label_w) / len(roles)
    if col_w < _RACI_MIN_COL_W:
        col_w = _RACI_MIN_COL_W
        row_label_w = max(available - col_w * len(roles), 90.0)
        col_w = (available - row_label_w) / len(roles)

    header_size = _scaled_font_size(_RACI_HEADER_SIZE)
    row_label_size = _scaled_font_size(_RACI_ROW_LABEL_SIZE)
    x0 = MARGIN
    elements: list[str] = []
    y = top

    header_lines = [
        _wrap(role, font_size=header_size, width=col_w - 16.0, max_lines=999, bold=True) for role in roles
    ]
    header_h = max((len(lines) for lines in header_lines), default=1) * header_size * LINE_HEIGHT + 2 * _RACI_ROW_PAD_Y
    elements.append(
        f'<rect x="{x0:.1f}" y="{y:.1f}" width="{available:.1f}" height="{header_h:.1f}" '
        f'fill="{theme.border_color}" opacity="0.18"/>'
    )
    cx = x0 + row_label_w
    for role, lines in zip(roles, header_lines):
        svg, _ = _text(
            cx + col_w / 2, y + _RACI_ROW_PAD_Y + header_size * 0.85, lines,
            font_size=header_size, weight=700, color=theme.text_color, font_family=theme.font_family, anchor="middle",
        )
        elements.append(svg)
        cx += col_w
    y += header_h
    elements.append(
        f'<line x1="{x0:.1f}" y1="{y:.1f}" x2="{x0 + available:.1f}" y2="{y:.1f}" '
        f'stroke="{theme.border_color}" stroke-width="1.25"/>'
    )

    for row_index, task in enumerate(tasks):
        row_label_lines = _wrap(task.label, font_size=row_label_size, width=row_label_w - 16.0, max_lines=999, bold=True)
        row_h = max(
            len(row_label_lines) * row_label_size * LINE_HEIGHT + 2 * _RACI_ROW_PAD_Y,
            2 * _RACI_BADGE_R + 2 * _RACI_ROW_PAD_Y,
        )
        if row_index % 2 == 1:
            elements.append(
                f'<rect x="{x0:.1f}" y="{y:.1f}" width="{available:.1f}" height="{row_h:.1f}" '
                f'fill="{theme.surface_color}"/>'
            )
        label_svg, _ = _text(
            x0 + 10.0, y + _RACI_ROW_PAD_Y + row_label_size * 0.85, row_label_lines,
            font_size=row_label_size, weight=700, color=theme.text_color, font_family=theme.font_family, anchor="start",
        )
        elements.append(label_svg)
        cx = x0 + row_label_w
        for role in roles:
            letter = _raci_letter(task.properties.get(role, ""))
            bcx, bcy = cx + col_w / 2, y + row_h / 2
            if letter:
                fill, stroke = _RACI_LETTER_COLORS[letter]
                elements.append(
                    f'<circle cx="{bcx:.1f}" cy="{bcy:.1f}" r="{_RACI_BADGE_R:.1f}" fill="{fill}" '
                    f'stroke="{stroke}" stroke-width="2"/>'
                )
                svg, _ = _text(
                    bcx, bcy + header_size * 0.35, [letter], font_size=header_size, weight=700,
                    color="#ffffff", font_family=theme.font_family, anchor="middle",
                )
            else:
                svg, _ = _text(
                    bcx, bcy + row_label_size * 0.35, ["—"], font_size=row_label_size, weight=400,
                    color=theme.muted_color, font_family=theme.font_family, anchor="middle",
                )
            elements.append(svg)
            cx += col_w
        y += row_h
        elements.append(
            f'<line x1="{x0:.1f}" y1="{y:.1f}" x2="{x0 + available:.1f}" y2="{y:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="0.75" opacity="0.5"/>'
        )

    cx = x0 + row_label_w
    for _ in range(len(roles) + 1):
        elements.append(
            f'<line x1="{cx:.1f}" y1="{top:.1f}" x2="{cx:.1f}" y2="{y:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="0.75" opacity="0.5"/>'
        )
        cx += col_w
    elements.append(
        f'<rect x="{x0:.1f}" y="{top:.1f}" width="{available:.1f}" height="{y - top:.1f}" '
        f'fill="none" stroke="{theme.border_color}" stroke-width="1.25"/>'
    )

    legend_gap = 26.0
    legend_entries = [
        ("R", "Responsible", "Does the work"),
        ("A", "Accountable", "Owns the outcome, signs off"),
        ("C", "Consulted", "Gives input before it's done"),
        ("I", "Informed", "Kept up to date after the fact"),
    ]
    legend_elements, legend_h = _key_table_rows(legend_entries, top=y + legend_gap, width=available, theme=theme)
    elements.extend(legend_elements)
    return elements, (y - top) + legend_gap + legend_h


# ---------------------------------------------------------------------------
# decision_matrix (kind == "decision_matrix") - a weighted criteria x option
# scoring table. Rows are options (`DiagramNode`), columns are
# `DiagramSpec.decision_criteria`, each cell a 0-10 score pulled from that
# option's own `properties[criterion.name]` (same dict-column reuse
# `raci_matrix`/`comparison` already use) - a tinted background (red/amber/
# green) makes the score readable at a glance, not just as a number. A
# final "Total" column shows each option's own weighted sum, and the
# highest-scoring row is highlighted with a "Winner" pill - the whole point
# of running this analysis is to surface a recommendation, not just a grid
# of numbers.
# ---------------------------------------------------------------------------

_DECISION_ROW_LABEL_W = 170.0
_DECISION_MIN_COL_W = 78.0
_DECISION_TOTAL_COL_W = 92.0
_DECISION_HEADER_SIZE = 15.5
_DECISION_ROW_LABEL_SIZE = 15.0
_DECISION_CELL_SIZE = 16.0
_DECISION_ROW_PAD_Y = 12.0
_DECISION_MIN_ROW_H = 46.0
# Solid, saturated fills (not this module's usual pastel-fill/dark-stroke
# pairing) - a score pill IS the entire visible cell at a glance, so a
# light pastel here reads as washed-out; a dedicated per-kind constant,
# so darkening it can't regress any other kind's own look.
_DECISION_SCORE_LOW = ("#dc2626", "#7f1d1d")
_DECISION_SCORE_MID = ("#d97706", "#78350f")
_DECISION_SCORE_HIGH = ("#16a34a", "#14532d")


def _decision_score(raw: str) -> float:
    """A 0-10 score parsed from an option's own `properties[criterion.name]`
    - a blank or unparseable cell defaults to 5.0 (the neutral midpoint),
    never 0.0, so one model-forgotten cell never silently tanks an
    otherwise-strong option's weighted total."""
    try:
        value = float((raw or "").strip())
    except ValueError:
        return 5.0
    return max(0.0, min(10.0, value))


def _decision_score_colors(score: float) -> tuple[str, str]:
    if score < 4.0:
        return _DECISION_SCORE_LOW
    if score <= 7.0:
        return _DECISION_SCORE_MID
    return _DECISION_SCORE_HIGH


def _layout_decision_matrix(
    spec: DiagramSpec, *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    options = [n for n in spec.nodes if n.label.strip()]
    criteria = [c for c in spec.decision_criteria if c.name.strip()]
    if not options or not criteria:
        return [], 0.0

    total_weight = sum(max(c.weight, 0.0) for c in criteria)
    norm_weights = (
        [max(c.weight, 0.0) / total_weight for c in criteria]
        if total_weight > 0
        else [1.0 / len(criteria)] * len(criteria)
    )
    totals = [
        sum(_decision_score(opt.properties.get(c.name, "")) * w for c, w in zip(criteria, norm_weights))
        for opt in options
    ]
    winner_index = max(range(len(options)), key=lambda i: totals[i])

    available = CANVAS_WIDTH - 2 * MARGIN
    row_label_w = _DECISION_ROW_LABEL_W
    col_w = (available - row_label_w - _DECISION_TOTAL_COL_W) / len(criteria)
    if col_w < _DECISION_MIN_COL_W:
        col_w = _DECISION_MIN_COL_W
        row_label_w = max(available - col_w * len(criteria) - _DECISION_TOTAL_COL_W, 90.0)
        col_w = (available - row_label_w - _DECISION_TOTAL_COL_W) / len(criteria)

    header_size = _scaled_font_size(_DECISION_HEADER_SIZE)
    row_label_size = _scaled_font_size(_DECISION_ROW_LABEL_SIZE)
    cell_size = _scaled_font_size(_DECISION_CELL_SIZE)
    x0 = MARGIN
    elements: list[str] = []
    y = top

    header_labels = [f"{c.name} ({round(w * 100)}%)" for c, w in zip(criteria, norm_weights)] + ["Total"]
    col_widths = [col_w] * len(criteria) + [_DECISION_TOTAL_COL_W]
    header_lines = [
        _wrap(label, font_size=header_size, width=w - 14.0, max_lines=999, bold=True)
        for label, w in zip(header_labels, col_widths)
    ]
    header_h = max((len(lines) for lines in header_lines), default=1) * header_size * LINE_HEIGHT + 2 * _DECISION_ROW_PAD_Y
    elements.append(
        f'<rect x="{x0:.1f}" y="{y:.1f}" width="{available:.1f}" height="{header_h:.1f}" '
        f'fill="{theme.border_color}" opacity="0.18"/>'
    )
    cx = x0 + row_label_w
    for lines, w in zip(header_lines, col_widths):
        svg, _ = _text(
            cx + w / 2, y + _DECISION_ROW_PAD_Y + header_size * 0.85, lines,
            font_size=header_size, weight=700, color=theme.text_color, font_family=theme.font_family, anchor="middle",
        )
        elements.append(svg)
        cx += w
    y += header_h
    elements.append(
        f'<line x1="{x0:.1f}" y1="{y:.1f}" x2="{x0 + available:.1f}" y2="{y:.1f}" '
        f'stroke="{theme.border_color}" stroke-width="1.25"/>'
    )

    for row_index, (option, total) in enumerate(zip(options, totals)):
        is_winner = row_index == winner_index
        row_label_lines = _wrap(option.label, font_size=row_label_size, width=row_label_w - 14.0, max_lines=999, bold=True)
        row_h = max(len(row_label_lines) * row_label_size * LINE_HEIGHT + 2 * _DECISION_ROW_PAD_Y, _DECISION_MIN_ROW_H)
        row_fill = theme.accent_soft if is_winner else (theme.surface_color if row_index % 2 == 1 else None)
        if row_fill:
            elements.append(
                f'<rect x="{x0:.1f}" y="{y:.1f}" width="{available:.1f}" height="{row_h:.1f}" fill="{row_fill}"/>'
            )
        label_svg, _ = _text(
            x0 + 10.0, y + _DECISION_ROW_PAD_Y + row_label_size * 0.85, row_label_lines,
            font_size=row_label_size, weight=700, color=theme.text_color, font_family=theme.font_family, anchor="start",
        )
        elements.append(label_svg)
        if is_winner:
            pill_label = "WINNER"
            pill_font = row_label_size * 0.78
            pill_w = len(pill_label) * pill_font * _BOLD_RATIO + 16.0
            pill_x = x0 + row_label_w - pill_w - 10.0
            pill_y = y + row_h - pill_font * LINE_HEIGHT - 8.0
            elements.append(
                f'<rect x="{pill_x:.1f}" y="{pill_y:.1f}" width="{pill_w:.1f}" height="{pill_font * LINE_HEIGHT + 8.0:.1f}" '
                f'rx="{(pill_font * LINE_HEIGHT + 8.0) / 2:.1f}" fill="{theme.accent_color}"/>'
            )
            svg, _ = _text(
                pill_x + pill_w / 2, pill_y + pill_font * 1.02, [pill_label], font_size=pill_font, weight=700,
                color="#ffffff", font_family=theme.font_family, anchor="middle",
            )
            elements.append(svg)
        cx = x0 + row_label_w
        for criterion in criteria:
            score = _decision_score(option.properties.get(criterion.name, ""))
            fill, stroke = _decision_score_colors(score)
            cell_w = col_w
            elements.append(
                f'<rect x="{cx + 6.0:.1f}" y="{y + 8.0:.1f}" width="{cell_w - 12.0:.1f}" height="{row_h - 16.0:.1f}" '
                f'rx="6" fill="{fill}"/>'
            )
            score_text = f"{score:g}"
            svg, _ = _text(
                cx + cell_w / 2, y + row_h / 2 + cell_size * 0.35, [score_text], font_size=cell_size,
                weight=700, color="#ffffff", font_family=theme.font_family, anchor="middle",
            )
            elements.append(svg)
            cx += cell_w
        svg, _ = _text(
            cx + _DECISION_TOTAL_COL_W / 2, y + row_h / 2 + cell_size * 0.35, [f"{total:.1f}"], font_size=cell_size,
            weight=700, color=theme.accent_color, font_family=theme.font_family, anchor="middle",
        )
        elements.append(svg)
        y += row_h
        elements.append(
            f'<line x1="{x0:.1f}" y1="{y:.1f}" x2="{x0 + available:.1f}" y2="{y:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="0.75" opacity="0.5"/>'
        )

    cx = x0 + row_label_w
    for w in col_widths + [0.0]:
        elements.append(
            f'<line x1="{cx:.1f}" y1="{top:.1f}" x2="{cx:.1f}" y2="{y:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="0.75" opacity="0.5"/>'
        )
        cx += w
    elements.append(
        f'<rect x="{x0:.1f}" y="{top:.1f}" width="{available:.1f}" height="{y - top:.1f}" '
        f'fill="none" stroke="{theme.border_color}" stroke-width="1.25"/>'
    )
    return elements, y - top


# ---------------------------------------------------------------------------
# quadrant_bubble_chart (kind == "quadrant_bubble_chart") - items plotted at
# real (x_pct, y_pct) positions in a labelled 2D field (Eisenhower/BCG/risk-
# matrix style) - unlike `matrix`, which only ever draws 4 DISCRETE cells,
# this kind places each item at its own CONTINUOUS position, reusing
# DiagramSpec's own matrix_x_label/matrix_y_label/matrix_x_low/matrix_x_high/
# matrix_y_low/matrix_y_high fields for the axis titles/endpoints (see those
# fields' own docstring). Each bubble draws a numbered badge; the real
# label/explanation lives in a Key table below, the same convention every
# other numbered-node kind in this module already uses.
# ---------------------------------------------------------------------------

_QUAD_LEFT_GUTTER = 64.0
_QUAD_RIGHT_GUTTER = 24.0
_QUAD_BOTTOM_GUTTER = 68.0
_QUAD_TOP_GUTTER = 16.0
_QUAD_BUBBLE_MIN_R = 17.0
_QUAD_BUBBLE_MAX_R = 32.0
_QUAD_NUMBER_SIZE = 15.0


def _layout_quadrant_bubble_chart(
    spec: DiagramSpec, *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    items = [n for n in spec.nodes if n.label.strip() and n.x_pct is not None and n.y_pct is not None]
    if not items:
        return [], 0.0

    plot_size = CANVAS_WIDTH - 2 * MARGIN - _QUAD_LEFT_GUTTER - _QUAD_RIGHT_GUTTER
    plot_left = MARGIN + _QUAD_LEFT_GUTTER
    plot_top = top + _QUAD_TOP_GUTTER
    plot_bottom = plot_top + plot_size
    plot_right = plot_left + plot_size
    mid_x = plot_left + plot_size / 2
    mid_y = plot_top + plot_size / 2

    elements: list[str] = [
        f'<rect x="{plot_left:.1f}" y="{plot_top:.1f}" width="{plot_size:.1f}" height="{plot_size:.1f}" '
        f'fill="{theme.surface_color}" stroke="{theme.border_color}" stroke-width="1.5"/>'
    ]
    for frac in (0.25, 0.75):
        gx = plot_left + frac * plot_size
        gy = plot_top + frac * plot_size
        elements.append(
            f'<line x1="{gx:.1f}" y1="{plot_top:.1f}" x2="{gx:.1f}" y2="{plot_bottom:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="0.75" stroke-dasharray="4,4" opacity="0.5"/>'
        )
        elements.append(
            f'<line x1="{plot_left:.1f}" y1="{gy:.1f}" x2="{plot_right:.1f}" y2="{gy:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="0.75" stroke-dasharray="4,4" opacity="0.5"/>'
        )
    elements.append(
        f'<line x1="{mid_x:.1f}" y1="{plot_top:.1f}" x2="{mid_x:.1f}" y2="{plot_bottom:.1f}" '
        f'stroke="{theme.border_color}" stroke-width="2"/>'
    )
    elements.append(
        f'<line x1="{plot_left:.1f}" y1="{mid_y:.1f}" x2="{plot_right:.1f}" y2="{mid_y:.1f}" '
        f'stroke="{theme.border_color}" stroke-width="2"/>'
    )

    if spec.matrix_x_low.strip():
        elements.append(_centered_text(
            plot_left + 28, plot_bottom + 16, spec.matrix_x_low, color=theme.muted_color, theme=theme, size=11.0, weight=500,
        ))
    if spec.matrix_x_high.strip():
        elements.append(_centered_text(
            plot_right - 28, plot_bottom + 16, spec.matrix_x_high, color=theme.muted_color, theme=theme, size=11.0, weight=500,
        ))
    if spec.matrix_x_label.strip():
        elements.append(_centered_text(
            mid_x, plot_bottom + 38, spec.matrix_x_label, color=theme.text_color, theme=theme, size=13.0, weight=700,
        ))
    if spec.matrix_y_label.strip():
        elements.append(
            f'<text x="{(plot_left - 38):.1f}" y="{mid_y:.1f}" font-size="13" font-weight="700" '
            f'fill="{theme.text_color}" text-anchor="middle" font-family="{escape(theme.font_family)}" '
            f'transform="rotate(-90 {(plot_left - 38):.1f} {mid_y:.1f})">{escape(spec.matrix_y_label)}</text>'
        )
    if spec.matrix_y_low.strip():
        elements.append(_centered_text(
            plot_left - 38, plot_bottom - 20, spec.matrix_y_low, color=theme.muted_color, theme=theme, size=11.0, weight=500,
        ))
    if spec.matrix_y_high.strip():
        elements.append(_centered_text(
            plot_left - 38, plot_top + 20, spec.matrix_y_high, color=theme.muted_color, theme=theme, size=11.0, weight=500,
        ))

    number_size = _scaled_font_size(_QUAD_NUMBER_SIZE)
    key_entries: list[tuple[str, str, str]] = []
    for index, item in enumerate(items):
        cx = plot_left + (max(0.0, min(100.0, item.x_pct or 0.0)) / 100.0) * plot_size
        cy = plot_bottom - (max(0.0, min(100.0, item.y_pct or 0.0)) / 100.0) * plot_size
        radius = (
            _QUAD_BUBBLE_MIN_R
            if item.value_pct is None
            else _QUAD_BUBBLE_MIN_R
            + (_QUAD_BUBBLE_MAX_R - _QUAD_BUBBLE_MIN_R) * max(0.0, min(100.0, item.value_pct)) / 100.0
        )
        _pastel_fill, stroke = _cycling_color(item, theme, index)
        tooltip = item.label.strip()
        if item.detail.strip():
            tooltip = f"{tooltip} — {item.detail.strip()}"
        parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
        parts.append(
            f'<circle class="diagram-box" cx="{cx:.1f}" cy="{cy:.1f}" r="{radius:.1f}" fill="{stroke}" '
            f'stroke="{_shade(stroke, toward_black=0.2)}" stroke-width="2" filter="url(#{_SHADOW_FILTER_ID})"/>'
        )
        parts.append(_centered_text(cx, cy, str(index + 1), color="#ffffff", theme=theme, size=number_size, weight=700))
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        key_entries.append((str(index + 1), item.label, item.detail))

    axis_label_h = 54.0 if (spec.matrix_x_label.strip() or spec.matrix_x_low.strip() or spec.matrix_x_high.strip()) else 20.0
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=plot_bottom + axis_label_h + key_gap, width=CANVAS_WIDTH - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, (plot_bottom + axis_label_h + key_gap + key_h - top)


# ---------------------------------------------------------------------------
# kanban_board (kind == "kanban_board") - workflow columns (To Do/In
# Progress/Done, ...) holding task cards, reusing `DiagramNode.lane` for the
# column name (same convention `swimlane`/`circuit_schematic` already use -
# see that field's own docstring) - columns appear left to right in the
# order first seen, exactly like swimlane's own lanes. Unlike swimlane,
# cards within a column are NOT row-aligned across columns (a kanban board
# has no notion of "this card lines up with that one in the next column" -
# it's a pile of independent cards per stage, not a synchronised process).
# ---------------------------------------------------------------------------

_KANBAN_COL_GAP = 20.0
_KANBAN_HEADER_H = 48.0
_KANBAN_CARD_GAP = 14.0
_KANBAN_CARD_PAD = 14.0
_KANBAN_TITLE_SIZE = 15.5
_KANBAN_DETAIL_SIZE = 15.0


def _layout_kanban_board(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    columns: list[str] = []
    for node in nodes:
        if not node.label.strip():
            continue
        lane = node.lane.strip() or "Backlog"
        if lane not in columns:
            columns.append(lane)
    if not columns:
        return [], 0.0

    total_w = CANVAS_WIDTH - 2 * MARGIN
    col_w = max((total_w - _KANBAN_COL_GAP * (len(columns) - 1)) / len(columns), 150.0)
    title_size = _scaled_font_size(_KANBAN_TITLE_SIZE)
    detail_size = _scaled_font_size(_KANBAN_DETAIL_SIZE)
    card_w = col_w - 2 * _KANBAN_CARD_PAD

    elements: list[str] = []
    col_x: dict[str, float] = {}
    x = MARGIN
    for col in columns:
        col_x[col] = x
        x += col_w + _KANBAN_COL_GAP

    palette = _cycling_palette(theme)
    body_top = top + _KANBAN_HEADER_H + 16.0
    max_col_bottom = body_top
    for col_index, col in enumerate(columns):
        fill, stroke = palette[col_index % len(palette)]
        cx = col_x[col]
        elements.append(
            f'<rect x="{cx:.1f}" y="{top:.1f}" width="{col_w:.1f}" height="{_KANBAN_HEADER_H:.1f}" rx="10" '
            f'fill="{stroke}"/>'
        )
        cards = [n for n in nodes if n.label.strip() and (n.lane.strip() or "Backlog") == col]
        elements.append(
            _centered_text(
                cx + col_w / 2, top + _KANBAN_HEADER_H / 2 - 2, f"{col} ({len(cards)})",
                color="#ffffff", theme=theme, size=title_size, weight=700,
            )
        )
        y = body_top
        for card_index, card in enumerate(cards):
            label_lines = _wrap(card.label, font_size=title_size, width=card_w - 2 * _KANBAN_CARD_PAD, max_lines=999, bold=True)
            detail_lines = (
                _wrap(card.detail, font_size=detail_size, width=card_w - 2 * _KANBAN_CARD_PAD, max_lines=999)
                if card.detail.strip() else []
            )
            card_h = (
                len(label_lines) * title_size * LINE_HEIGHT
                + (len(detail_lines) * detail_size * LINE_HEIGHT + 6.0 if detail_lines else 0.0)
                + 2 * _KANBAN_CARD_PAD
            )
            tooltip = card.label.strip()
            if card.detail.strip():
                tooltip = f"{tooltip} — {card.detail.strip()}"
            parts = [f"<title>{escape(tooltip)}</title>"]
            parts.append(
                f'<rect class="diagram-box" x="{cx + _KANBAN_CARD_PAD:.1f}" y="{y:.1f}" '
                f'width="{card_w:.1f}" height="{card_h:.1f}" rx="8" fill="{theme.surface_color}" '
                f'stroke="{theme.border_color}" stroke-width="1.5" filter="url(#{_SHADOW_FILTER_ID})"/>'
            )
            parts.append(
                f'<rect x="{cx + _KANBAN_CARD_PAD:.1f}" y="{y:.1f}" width="5" height="{card_h:.1f}" '
                f'fill="{fill}"/>'
            )
            label_svg, label_h = _text(
                cx + _KANBAN_CARD_PAD * 2, y + _KANBAN_CARD_PAD + title_size * 0.85, label_lines,
                font_size=title_size, weight=700, color=theme.text_color, font_family=theme.font_family, anchor="start",
            )
            parts.append(label_svg)
            if detail_lines:
                detail_svg, _ = _text(
                    cx + _KANBAN_CARD_PAD * 2, y + _KANBAN_CARD_PAD + label_h + 6.0 + detail_size * 0.85, detail_lines,
                    font_size=detail_size, weight=400, color=theme.muted_color, font_family=theme.font_family, anchor="start",
                )
                parts.append(detail_svg)
            elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
            y += card_h + _KANBAN_CARD_GAP
        max_col_bottom = max(max_col_bottom, y - (_KANBAN_CARD_GAP if cards else 0.0))

    for col in columns:
        cx = col_x[col]
        elements.append(
            f'<rect x="{cx:.1f}" y="{top:.1f}" width="{col_w:.1f}" height="{max_col_bottom - top:.1f}" rx="10" '
            f'fill="none" stroke="{theme.border_color}" stroke-width="1" opacity="0.4"/>'
        )

    return elements, max_col_bottom - top


# ---------------------------------------------------------------------------
# sipoc_diagram (kind == "sipoc_diagram") - the classic 5-column process-
# mapping tool: Suppliers / Inputs / Process / Outputs / Customers, always
# drawn in that fixed order (unlike kanban_board's columns, which follow
# whatever order the model's lanes first appear in) - reuses `DiagramNode.
# lane` again, matched case-insensitively against each stage's own name (a
# blank or unrecognised lane falls back to "Process", the common case for
# a model that only tagged the clearly-input/output items). An empty stage
# still draws its own column header with a muted placeholder card, so the
# five-stage shape always reads as complete even when a real brief
# genuinely has nothing for one stage.
# ---------------------------------------------------------------------------

_SIPOC_STAGES = ("Suppliers", "Inputs", "Process", "Outputs", "Customers")
_SIPOC_STAGE_COLORS = {
    # Solid, saturated fills (not this module's usual pastel-fill/dark-
    # stroke pairing) - a stage's card fill IS the stage's whole column
    # colour at a glance, so a light pastel here reads as washed-out; a
    # dedicated per-kind constant, so darkening it can't regress any other
    # kind's own look.
    "Suppliers": ("#b45309", "#78350f"),
    "Inputs": ("#1d4ed8", "#1e3a8a"),
    "Process": ("#6d28d9", "#4c1d95"),
    "Outputs": ("#15803d", "#14532d"),
    "Customers": ("#be185d", "#831843"),
}
_SIPOC_COL_GAP = 16.0
_SIPOC_HEADER_H = 46.0
_SIPOC_CARD_GAP = 12.0
_SIPOC_CARD_PAD = 12.0
_SIPOC_TEXT_INSET = 8.0  # card-edge-to-text inset; kept smaller than, and
# separate from, `_SIPOC_CARD_PAD` (the column-to-card gutter) - reusing
# `_SIPOC_CARD_PAD` for both (as a prior version of this layout did)
# subtracted the same 12px padding from the text-wrap width TWICE, starving
# every card of ~24px of real text room it visually had and force-breaking
# ordinary words like "description" mid-word (confirmed: the card is drawn
# at `card_w`, already inset once from the column by `_SIPOC_CARD_PAD`, so
# the wrap width only needs ONE further small inset, not that same gutter
# applied again).
_SIPOC_TITLE_SIZE = 15.0


def _sipoc_stage(node: DiagramNode) -> str:
    raw = node.lane.strip().lower()
    for stage in _SIPOC_STAGES:
        if raw == stage.lower() or raw.rstrip("s") == stage.lower().rstrip("s"):
            return stage
    return "Process"


def _layout_sipoc_diagram(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    items = [n for n in nodes if n.label.strip()]
    if not items:
        return [], 0.0

    total_w = CANVAS_WIDTH - 2 * MARGIN
    col_w = (total_w - _SIPOC_COL_GAP * (len(_SIPOC_STAGES) - 1)) / len(_SIPOC_STAGES)
    title_size = _scaled_font_size(_SIPOC_TITLE_SIZE)
    card_w = col_w - 2 * _SIPOC_CARD_PAD

    by_stage: dict[str, list[DiagramNode]] = {stage: [] for stage in _SIPOC_STAGES}
    for item in items:
        by_stage[_sipoc_stage(item)].append(item)

    elements: list[str] = []
    body_top = top + _SIPOC_HEADER_H + 16.0
    max_bottom = body_top
    for col_index, stage in enumerate(_SIPOC_STAGES):
        cx = MARGIN + col_index * (col_w + _SIPOC_COL_GAP)
        fill, stroke = _SIPOC_STAGE_COLORS[stage]
        elements.append(
            f'<rect x="{cx:.1f}" y="{top:.1f}" width="{col_w:.1f}" height="{_SIPOC_HEADER_H:.1f}" rx="10" fill="{stroke}"/>'
        )
        elements.append(
            _centered_text(cx + col_w / 2, top + _SIPOC_HEADER_H / 2 - 2, stage, color="#ffffff", theme=theme, size=title_size, weight=700)
        )
        y = body_top
        stage_items = by_stage[stage]
        if not stage_items:
            card_h = title_size * LINE_HEIGHT + 2 * _SIPOC_CARD_PAD
            elements.append(
                f'<rect x="{cx + _SIPOC_CARD_PAD:.1f}" y="{y:.1f}" width="{card_w:.1f}" height="{card_h:.1f}" '
                f'rx="8" fill="{theme.surface_color}" stroke="{theme.border_color}" stroke-width="1" '
                f'stroke-dasharray="4,4" opacity="0.7"/>'
            )
            elements.append(
                _centered_text(cx + col_w / 2, y + card_h / 2, "—", color=theme.muted_color, theme=theme, size=title_size, weight=400)
            )
            y += card_h + _SIPOC_CARD_GAP
        for item in stage_items:
            label_lines = _wrap(item.label, font_size=title_size, width=card_w - 2 * _SIPOC_TEXT_INSET, max_lines=999, bold=True)
            card_h = len(label_lines) * title_size * LINE_HEIGHT + 2 * _SIPOC_CARD_PAD
            tooltip = item.label.strip()
            if item.detail.strip():
                tooltip = f"{tooltip} — {item.detail.strip()}"
            parts = [f"<title>{escape(tooltip)}</title>"]
            parts.append(
                f'<rect class="diagram-box" x="{cx + _SIPOC_CARD_PAD:.1f}" y="{y:.1f}" width="{card_w:.1f}" '
                f'height="{card_h:.1f}" rx="8" fill="{fill}" stroke="{stroke}" stroke-width="1.5"/>'
            )
            label_svg, _ = _text(
                cx + col_w / 2, y + _SIPOC_CARD_PAD + title_size * 0.85, label_lines, font_size=title_size,
                weight=700, color="#ffffff", font_family=theme.font_family, anchor="middle",
            )
            parts.append(label_svg)
            elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
            y += card_h + _SIPOC_CARD_GAP
        max_bottom = max(max_bottom, y - _SIPOC_CARD_GAP)

    for col_index in range(len(_SIPOC_STAGES)):
        cx = MARGIN + col_index * (col_w + _SIPOC_COL_GAP)
        elements.append(
            f'<rect x="{cx:.1f}" y="{top:.1f}" width="{col_w:.1f}" height="{max_bottom - top:.1f}" rx="10" '
            f'fill="none" stroke="{theme.border_color}" stroke-width="1" opacity="0.4"/>'
        )
    return elements, max_bottom - top


# ---------------------------------------------------------------------------
# value_chain (kind == "value_chain") - Porter's value chain: support
# activities (`DiagramNode.shape_role == "support"`) draw as full-width
# horizontal bands stacked above a primary-activity chevron chain
# (shape_role == "" / anything else, same reasoning architecture_diagram's
# own `shape_role` convention already documents for a different kind) -
# the standard textbook shape, support activities apply ACROSS every
# primary activity below them, so they span the same width rather than
# lining up with any one step. The primary chain always ends in a distinct
# dark "Margin" wedge - auto-added when the model's own nodes don't
# already end with one (checked by name, case-insensitive) - the whole
# point of the diagram is that margin is the OUTCOME of the chain, not an
# activity a model should have to remember to author by hand every time.
# ---------------------------------------------------------------------------

_VALUE_CHAIN_SUPPORT_H = 58.0
_VALUE_CHAIN_SUPPORT_GAP = 10.0
_VALUE_CHAIN_SUPPORT_LABEL_SIZE = 19.0
_VALUE_CHAIN_PRIMARY_H = 92.0
_VALUE_CHAIN_NOTCH = 22.0
_VALUE_CHAIN_GAP = 12.0
_VALUE_CHAIN_MIN_W = 150.0
_VALUE_CHAIN_LABEL_SIZE = 19.0
_VALUE_CHAIN_MARGIN_COLORS = ("#334155", "#0f172a")


def _layout_value_chain(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    support = [n for n in nodes if n.label.strip() and n.shape_role.strip().lower() == "support"]
    primary = [n for n in nodes if n.label.strip() and n.shape_role.strip().lower() != "support"]
    if not primary:
        return [], CANVAS_WIDTH, 0.0
    if not any("margin" in n.label.strip().lower() for n in primary):
        primary = primary + [DiagramNode(id="_margin", label="Margin")]

    count = len(primary)
    max_fit_lines = max(int((_VALUE_CHAIN_PRIMARY_H * 0.7) // (_VALUE_CHAIN_LABEL_SIZE * LINE_HEIGHT)), 1)
    step_w = _VALUE_CHAIN_MIN_W
    for node in primary:
        label = node.label.strip() or "—"
        width_budget = _VALUE_CHAIN_MIN_W - 40.0
        # No longest-word floor needed here: this sizing loop only decides
        # the chevron's own WIDTH - the label is actually drawn via
        # `_fit_boxed_text` below, which already has its own correct "never
        # accept a mid-word break until min_size is reached" safeguard, so a
        # narrow chevron here just means a smaller (not broken) drawn font.
        lines = _wrap(label, font_size=_VALUE_CHAIN_LABEL_SIZE, width=width_budget, max_lines=999, bold=True)
        while len(lines) > max_fit_lines and width_budget < 2000.0:
            width_budget += 60.0
            lines = _wrap(label, font_size=_VALUE_CHAIN_LABEL_SIZE, width=width_budget, max_lines=999, bold=True)
        longest = max((len(line) for line in lines), default=0)
        step_w = max(step_w, longest * _VALUE_CHAIN_LABEL_SIZE * _BOLD_RATIO + 60.0)

    total_w = count * step_w + (count - 1) * _VALUE_CHAIN_GAP
    canvas_w = max(CANVAS_WIDTH, total_w + 2 * MARGIN)
    start_x = (canvas_w - total_w) / 2

    elements: list[str] = []
    y = top
    support_size = _scaled_font_size(_VALUE_CHAIN_SUPPORT_LABEL_SIZE)
    for index, node in enumerate(support):
        _pastel_fill, stroke = _cycling_color(node, theme, index)
        parts = [
            f'<rect class="diagram-box" x="{start_x:.1f}" y="{y:.1f}" width="{total_w:.1f}" '
            f'height="{_VALUE_CHAIN_SUPPORT_H:.1f}" rx="8" fill="{stroke}" stroke="{_shade(stroke, toward_black=0.2)}" stroke-width="2"/>'
        ]
        parts.append(
            _fit_boxed_text(
                start_x + total_w / 2, y + _VALUE_CHAIN_SUPPORT_H / 2, node.label,
                width=total_w - 40.0, height=_VALUE_CHAIN_SUPPORT_H - 16.0,
                color="#ffffff", theme=theme, base_size=support_size, min_size=support_size * 0.75, weight=700,
            )
        )
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        y += _VALUE_CHAIN_SUPPORT_H + _VALUE_CHAIN_SUPPORT_GAP

    key_entries: list[tuple[str, str, str]] = [("", n.label, n.detail) for n in support]
    label_size = _scaled_font_size(_VALUE_CHAIN_LABEL_SIZE)
    for index, node in enumerate(primary):
        x = start_x + index * (step_w + _VALUE_CHAIN_GAP)
        is_margin = node.id == "_margin" or "margin" in node.label.strip().lower()
        if is_margin:
            fill, stroke = _VALUE_CHAIN_MARGIN_COLORS
        else:
            _pastel_fill, stroke = _cycling_color(node, theme, index)
            fill = stroke
        nd = _VALUE_CHAIN_NOTCH if index > 0 else 0.0
        points = (
            f"{x:.1f},{y:.1f} {x + step_w - _VALUE_CHAIN_NOTCH:.1f},{y:.1f} "
            f"{x + step_w:.1f},{y + _VALUE_CHAIN_PRIMARY_H / 2:.1f} "
            f"{x + step_w - _VALUE_CHAIN_NOTCH:.1f},{y + _VALUE_CHAIN_PRIMARY_H:.1f} {x:.1f},{y + _VALUE_CHAIN_PRIMARY_H:.1f} "
            f"{x + nd:.1f},{y + _VALUE_CHAIN_PRIMARY_H / 2:.1f}"
        )
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}"
        parts = [f"<title>{escape(tooltip)}</title>"]
        parts.append(f'<polygon class="diagram-box" points="{points}" fill="{fill}" stroke="{stroke}" stroke-width="2"/>')
        parts.append(
            _fit_boxed_text(
                x + step_w / 2, y + _VALUE_CHAIN_PRIMARY_H / 2, node.label,
                width=step_w - _VALUE_CHAIN_NOTCH - 20.0, height=_VALUE_CHAIN_PRIMARY_H * 0.7,
                color="#ffffff", theme=theme, base_size=label_size, min_size=10.0,
            )
        )
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')
        if not is_margin:
            key_entries.append((str(index + 1), node.label, node.detail))

    bottom = y + _VALUE_CHAIN_PRIMARY_H
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(key_entries, top=bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme)
    elements.extend(key_elements)
    return elements, canvas_w, (bottom + key_gap + key_h - top)


# ---------------------------------------------------------------------------
# gauge_chart (kind == "gauge_chart") - one or more independent metric
# readings (`DiagramNode.value_pct`, 0-100), each its own semicircular dial
# with fixed red/amber/green risk zones, side by side like a small
# dashboard. The needle and zone arcs are drawn in small LOCAL coordinates
# inside a `class="diagram-icon"` group (the SAME marker _draw_icon/
# _draw_circuit_component already use for their own local-space artwork -
# see either one's own comment) so app.services.diagram_render_qa's
# transform-blind geometry scan never misreads the needle as a connector
# straying into a neighbouring dial, or the arc's own local negative
# coordinates as an out-of-canvas point.
# ---------------------------------------------------------------------------

_GAUGE_RADIUS = 76.0
_GAUGE_GAP = 40.0
_GAUGE_LABEL_SIZE = 16.0
_GAUGE_VALUE_SIZE = 20.0
_GAUGE_ZONE_COLORS = ("#ef4444", "#f59e0b", "#22c55e")  # red / amber / green, 0-33 / 33-66 / 66-100


def _gauge_arc_path(r: float, start_deg: float, end_deg: float) -> str:
    """An arc from `start_deg` to `end_deg` (0deg = due right, 180deg = due
    left, increasing through 90deg = straight up) around the local origin,
    at radius `r` - local coordinates, always wrapped by the caller in the
    `class="diagram-icon"` group this module's own `_draw_icon` convention
    requires. The y term is negated because SVG's y axis points down, so a
    plain `sin` would trace the BOTTOM half of the circle (the confirmed
    cause of a prior render where the dial bulged down into the value/label
    text instead of arching up above it)."""
    x0, y0 = r * math.cos(math.radians(start_deg)), -r * math.sin(math.radians(start_deg))
    x1, y1 = r * math.cos(math.radians(end_deg)), -r * math.sin(math.radians(end_deg))
    return f"M{x0:.2f},{y0:.2f} A{r:.2f},{r:.2f} 0 0 1 {x1:.2f},{y1:.2f}"


def _layout_gauge_chart(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    gauges = [n for n in nodes if n.label.strip()]
    if not gauges:
        return [], 0.0

    count = len(gauges)
    total_w = CANVAS_WIDTH - 2 * MARGIN
    cell_w = total_w / count
    # Shrinks the dial (and everything measured off it below) only as far
    # as actually needed to keep each gauge's own bounding circle from
    # overlapping its neighbour's - a real, confirmed case: the fixed
    # reference radius alone overlapped starting at 5 side-by-side gauges.
    radius = max(40.0, min(_GAUGE_RADIUS, cell_w / 2 - 14.0))
    scale = radius / _GAUGE_RADIUS
    label_size = _scaled_font_size(_GAUGE_LABEL_SIZE * scale)
    value_size = _scaled_font_size(_GAUGE_VALUE_SIZE * scale)
    dial_top = top

    # Every vertical gap below the dial's centre is accounted for
    # explicitly, rather than via a single flat offset, because the needle's
    # own pivot dot sits AT that centre point - a flat `cy + 6.0` offset for
    # the value text (the prior version) put the number's own glyph box
    # directly on top of the pivot dot and needle base, a confirmed overlap
    # at every gauge size. `pivot_r` scales with the dial like the needle
    # and zone arcs already do, so this stays proportionate at any gauge
    # count instead of a fixed pivot eating a larger share of a shrunk
    # gauge's small vertical budget.
    pivot_r = max(3.5, 5.5 * scale)
    value_gap = 8.0
    value_top = pivot_r + value_gap
    value_box_h = value_size * LINE_HEIGHT
    label_gap = 10.0 * scale
    label_top = value_top + value_box_h + label_gap
    label_box_h = 2 * label_size * LINE_HEIGHT  # always reserve 2 lines, even for a 1-line label, so every gauge in the row bottoms out at the same y
    dial_h = radius + value_top + value_box_h + label_gap + label_box_h

    elements: list[str] = []
    for index, node in enumerate(gauges):
        cx = MARGIN + index * cell_w + cell_w / 2
        cy = dial_top + radius
        value = max(0.0, min(100.0, node.value_pct if node.value_pct is not None else 50.0))
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}"
        parts = [f"<title>{escape(tooltip)}</title>"]
        parts.append(
            f'<circle class="diagram-box" cx="{cx:.1f}" cy="{cy:.1f}" r="{radius + 10.0:.1f}" '
            f'fill="{theme.surface_color}" opacity="0"/>'
        )
        zone_bounds = (180.0, 120.0, 60.0, 0.0)
        glyph = []
        for zone_index, color in enumerate(_GAUGE_ZONE_COLORS):
            glyph.append(
                f'<path d="{_gauge_arc_path(radius, zone_bounds[zone_index], zone_bounds[zone_index + 1])}" '
                f'fill="none" stroke="{color}" stroke-width="{14.0 * scale:.1f}" stroke-linecap="round"/>'
            )
        needle_deg = 180.0 - (value / 100.0) * 180.0
        needle_x = (radius - 16.0 * scale) * math.cos(math.radians(needle_deg))
        needle_y = -(radius - 16.0 * scale) * math.sin(math.radians(needle_deg))
        glyph.append(f'<line x1="0" y1="0" x2="{needle_x:.2f}" y2="{needle_y:.2f}" stroke="{theme.text_color}" stroke-width="3.5" stroke-linecap="round"/>')
        glyph.append(f'<circle cx="0" cy="0" r="{pivot_r:.1f}" fill="{theme.text_color}"/>')
        parts.append(f'<g class="diagram-icon" transform="translate({cx:.1f},{cy:.1f})">{"".join(glyph)}</g>')
        parts.append(
            _centered_text(
                cx, cy + value_top + value_size * 0.85, f"{value:g}%",
                color=theme.text_color, theme=theme, size=value_size, weight=700,
            )
        )
        label_wrap_w = min(cell_w - 20.0, 2 * (radius + 10.0) - 20.0)
        label_lines = _wrap(node.label, font_size=label_size, width=label_wrap_w, max_lines=2, bold=True)
        label_svg, _ = _text(
            cx, cy + label_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
            color=theme.text_color, font_family=theme.font_family, anchor="middle",
        )
        parts.append(label_svg)
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')

    return elements, dial_h


# ---------------------------------------------------------------------------
# tree_map (kind == "tree_map") - nested rectangles sized by proportion
# (`DiagramNode.value_pct` as each tile's relative weight, defaulting to an
# equal 1.0 share when unset). Nesting reuses `DiagramNode.parent_id`, the
# SAME containment convention `architecture_diagram` already uses for its
# own container boxes - a child tile is sliced out of its own parent's
# rectangle rather than the shared canvas.
#
# Siblings are laid out with the standard SQUARIFIED treemap algorithm
# (Bruls/Huizing/van Wijk 1999 - `_squarify`/`_row_worst_aspect` below).
# An earlier version here used recursive order-preserving bisection
# (always split the sibling list at the weight-balanced midpoint, assign
# the longer current axis, recurse into each half) - that produces a
# genuinely confirmed bug, not just a cosmetic one: picking only ONE split
# per level, repeatedly, pushes whichever half keeps accumulating several
# similar-small-weight siblings through multiple levels of recursion, each
# one narrowing an already-narrow axis further - a real, directly measured
# case (6 items, weights 5/12/19/26/33/40) put HALF the tiles under the
# 200px label-safe width despite the canvas having plenty of total area,
# because three same-size-ish small items all landed in the same
# repeatedly-bisected branch. The squarified algorithm greedily grows one
# "row" at a time (along whichever side is currently shorter) only for as
# long as doing so does not make that row's worst width:height ratio
# worse, then starts a fresh row in the remaining space - the specific
# property this is built to guarantee (proven in the original paper) is
# that tiles trend toward SQUARE, never toward the degenerate slivers the
# old bisection could produce. Re-ran the exact same 6-item case after
# switching: every tile cleared the 200px label threshold.
# ---------------------------------------------------------------------------

_TREEMAP_HEIGHT = 460.0
_TREEMAP_GAP = 5.0
_TREEMAP_LABEL_SIZE = 15.0
_TREEMAP_MAX_DEPTH = 4
# Real, confirmed bug: a container tile's own children were recursed into
# the EXACT same (inset) rect as the container itself, so the children's
# own opaque fills painted directly over the container's fill AND its
# centred label - a category with any children at all was rendered
# completely invisible (confirmed on a real render: "Category A" showed
# neither its colour nor its text anywhere once "Sub A1"/"Sub A2" were
# drawn on top of it). A container's own label now lives in a dedicated
# header strip at the top of its tile, with children recursed only into
# the remaining area below it - the same "reserve a header band, give the
# rest to children" convention disk-usage treemaps (WinDirStat etc.) use,
# so a container's identity stays visible no matter how it's subdivided.
_TREEMAP_HEADER_H = 28.0


def _treemap_weight(node: DiagramNode) -> float:
    return node.value_pct if node.value_pct is not None and node.value_pct > 0 else 1.0


def _draw_treemap_tile(
    node: DiagramNode,
    *,
    x: float, y: float, w: float, h: float,
    theme: TemplateTheme,
    children_by_parent: dict[str, list[DiagramNode]],
    colors: list[tuple[str, str]],
    color_index: list[int],
    depth: int,
    key_entries: list[tuple[str, str, str]],
) -> list[str]:
    inset = _TREEMAP_GAP / 2
    rx, ry = x + inset, y + inset
    rw, rh = max(w - 2 * inset, 1.0), max(h - 2 * inset, 1.0)
    if depth == 0:
        # A top-level tile's fill IS the whole visible surface of a large
        # area of the canvas (unlike a thin wedge/ring elsewhere in this
        # module), so the shared cycling palette's usual pastel `fill`
        # reads as washed-out at this scale - the palette's own darker
        # `stroke` colour is used as the solid tile fill instead, with a
        # slightly-darker shade of it (`_shade`, the existing `_tint`
        # mirror) as the border, and white label text to match.
        _pastel_fill, stroke = colors[color_index[0] % len(colors)]
        fill = stroke
        stroke = _shade(stroke, toward_black=0.2)
        color_index[0] += 1
    else:
        base_fill, base_stroke = colors[(color_index[0] - 1) % len(colors)]
        fill, stroke = _tint(base_stroke, toward_white=0.55 + 0.1 * min(depth, 3)), base_stroke
    tooltip = node.label.strip()
    if node.detail.strip():
        tooltip = f"{tooltip} — {node.detail.strip()}"
    parts = [f"<title>{escape(tooltip)}</title>"] if tooltip else []
    parts.append(
        f'<rect class="diagram-box" x="{rx:.1f}" y="{ry:.1f}" width="{rw:.1f}" height="{rh:.1f}" '
        f'rx="6" fill="{fill}" stroke="{stroke}" stroke-width="1.5"/>'
    )
    label_size = _scaled_font_size(_TREEMAP_LABEL_SIZE)
    label_color = "#ffffff" if depth == 0 else theme.text_color
    children = children_by_parent.get(node.id.strip(), []) if node.id.strip() and depth < _TREEMAP_MAX_DEPTH else []
    has_room_for_header = children and rw >= 200.0 and rh >= _TREEMAP_HEADER_H + 24.0
    if has_room_for_header:
        # The container's own label goes in a slim header band it alone
        # owns - see this kind's own module docstring above on why a
        # label centred on the FULL tile (the old behaviour) ends up
        # invisible, painted over by whatever children fill the rest of
        # that same tile.
        parts.append(
            _fit_boxed_text(
                rx + rw / 2, ry + _TREEMAP_HEADER_H / 2, node.label, width=rw - 10.0,
                height=_TREEMAP_HEADER_H - 6.0, color=label_color, theme=theme,
                base_size=label_size * 0.86, min_size=9.5, weight=700,
            )
        )
        child_y, child_h = ry + _TREEMAP_HEADER_H, rh - _TREEMAP_HEADER_H
    elif children:
        # Too small for its own header - the container's own identity goes
        # to the Key table instead (same "can't safely fit, defer to the
        # list" reasoning the leaf-tile branch below already uses), and
        # children still get the tile's FULL area rather than losing space
        # to a header nothing could render anyway.
        key_entries.append(("", node.label, node.detail))
        child_y, child_h = ry, rh
    # 200px is the width a label needs at this kind's own minimum font
    # size (see `_fit_boxed_text`'s `min_size` below) to clear app.
    # services.diagram_render_qa.text_overflow_issues' own right-edge
    # check even in the worst case (a label that wraps right up to its
    # own usable-width budget) - below it, a tile is too small to
    # safely hold its own label text at all, so its explanation goes
    # to the Key table below instead of risking an overflow.
    elif rw >= 200.0 and rh >= 32.0:
        parts.append(
            _fit_boxed_text(
                rx + rw / 2, ry + rh / 2, node.label, width=rw - 10.0, height=rh - 10.0,
                color=label_color, theme=theme, base_size=label_size, min_size=9.5, weight=700,
            )
        )
    else:
        key_entries.append(("", node.label, node.detail))
    elements = [f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>']

    if children:
        elements.extend(
            _slice_treemap(
                children, x=rx, y=child_y, w=rw, h=child_h, theme=theme,
                children_by_parent=children_by_parent, colors=colors, color_index=color_index,
                depth=depth + 1, key_entries=key_entries,
            )
        )
    return elements


def _row_worst_aspect(row_areas: list[float], length: float) -> float:
    """The squarify paper's own worst-aspect-ratio formula for one
    candidate row: how far the most-skewed tile in this row would be from
    square if the row were laid out now, at this `length` (the side the
    row is laid out along). Lower is better/squarer; `inf` guards every
    degenerate input (no row yet, a zero-area tile, no space left) so the
    greedy loop below always has a well-defined "would adding this item
    make the row worse" comparison."""
    if not row_areas or length <= 0:
        return float("inf")
    s = sum(row_areas)
    row_max, row_min = max(row_areas), min(row_areas)
    if row_min <= 0 or s <= 0:
        return float("inf")
    return max((length * length * row_max) / (s * s), (s * s) / (length * length * row_min))


def _squarify(
    items: list[DiagramNode], weights: list[float], *, x: float, y: float, w: float, h: float,
) -> list[tuple[DiagramNode, float, float, float, float]]:
    """Classic squarified-treemap layout (Bruls/Huizing/van Wijk 1999) -
    see this kind's own module docstring above for why this replaced a
    simpler recursive-bisection approach. Returns (node, rx, ry, rw, rh)
    per item; only node IDENTITY is used by the caller to match a result
    back to its own node, so laying items out largest-weight-first (the
    algorithm's own requirement for a good result) is harmless even
    though it's not the original list order."""
    total = sum(weights) or 1.0
    area_total = max(w, 0.0) * max(h, 0.0)
    remaining = [(node, wt / total * area_total) for node, wt in sorted(zip(items, weights), key=lambda p: p[1], reverse=True)]

    result: list[tuple[DiagramNode, float, float, float, float]] = []
    rx, ry, rw, rh = x, y, w, h
    while remaining:
        length = min(rw, rh)
        row: list[tuple[DiagramNode, float]] = []
        row_areas: list[float] = []
        i = 0
        while i < len(remaining):
            candidate_areas = row_areas + [remaining[i][1]]
            if not row_areas or _row_worst_aspect(candidate_areas, length) <= _row_worst_aspect(row_areas, length):
                row.append(remaining[i])
                row_areas.append(remaining[i][1])
                i += 1
            else:
                break
        if not row:
            # Only reachable via float drift on the very last sliver -
            # place it alone rather than spinning with an empty row.
            row, row_areas, i = [remaining[0]], [remaining[0][1]], 1
        remaining = remaining[i:]
        row_total = sum(row_areas) or 1.0
        thickness = row_total / length if length > 0 else 0.0
        if rw >= rh:
            cy = ry
            for node, area in row:
                item_h = area / thickness if thickness > 0 else 0.0
                result.append((node, rx, cy, thickness, item_h))
                cy += item_h
            rx, rw = rx + thickness, rw - thickness
        else:
            cx = rx
            for node, area in row:
                item_w = area / thickness if thickness > 0 else 0.0
                result.append((node, cx, ry, item_w, thickness))
                cx += item_w
            ry, rh = ry + thickness, rh - thickness
    return result


def _slice_treemap(
    items: list[DiagramNode],
    *,
    x: float, y: float, w: float, h: float,
    theme: TemplateTheme,
    children_by_parent: dict[str, list[DiagramNode]],
    colors: list[tuple[str, str]],
    color_index: list[int],
    depth: int,
    key_entries: list[tuple[str, str, str]],
) -> list[str]:
    if not items or w <= 1.0 or h <= 1.0:
        return []
    if len(items) == 1:
        return _draw_treemap_tile(
            items[0], x=x, y=y, w=w, h=h, theme=theme, children_by_parent=children_by_parent,
            colors=colors, color_index=color_index, depth=depth, key_entries=key_entries,
        )

    weights = [_treemap_weight(n) for n in items]
    elements: list[str] = []
    for node, rx, ry, rw, rh in _squarify(items, weights, x=x, y=y, w=w, h=h):
        elements.extend(
            _draw_treemap_tile(
                node, x=rx, y=ry, w=rw, h=rh, theme=theme, children_by_parent=children_by_parent,
                colors=colors, color_index=color_index, depth=depth, key_entries=key_entries,
            )
        )
    return elements


def _layout_tree_map(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    labelled = [n for n in nodes if n.label.strip()]
    if not labelled:
        return [], 0.0
    ids = {n.id.strip() for n in labelled if n.id.strip()}
    top_items = [n for n in labelled if not n.parent_id.strip() or n.parent_id.strip() not in ids]
    if not top_items:
        top_items = labelled

    top_item_identities = {id(n) for n in top_items}
    children_by_parent: dict[str, list[DiagramNode]] = {}
    for node in labelled:
        parent = node.parent_id.strip()
        if parent and parent in ids and id(node) not in top_item_identities:
            children_by_parent.setdefault(parent, []).append(node)

    key_entries: list[tuple[str, str, str]] = []
    elements = _slice_treemap(
        top_items, x=MARGIN, y=top, w=CANVAS_WIDTH - 2 * MARGIN, h=_TREEMAP_HEIGHT, theme=theme,
        children_by_parent=children_by_parent, colors=_cycling_palette(theme), color_index=[0],
        depth=0, key_entries=key_entries,
    )
    if not key_entries:
        return elements, _TREEMAP_HEIGHT
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=top + _TREEMAP_HEIGHT + key_gap, width=CANVAS_WIDTH - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, _TREEMAP_HEIGHT + key_gap + key_h


# ---------------------------------------------------------------------------
# sankey_flow (kind == "sankey_flow") - simple proportional flow bands
# between two node columns. A node is a LEFT node if it's ever an edge's
# `source`, a RIGHT node if it's ever a `target` and never a source (the
# common two-stage case - a node that's somehow both, an unusual 3-stage
# brief squeezed into this simple 2-column kind, is treated as LEFT, never
# drawn twice). `DiagramEdge.label`'s leading number is the flow's own
# magnitude (same "parse a prefix off the front of a generic field"
# convention causal_loop's +/- sign and circuit_schematic's component tag
# already use for this exact field - see that field's own docstring) - a
# blank or unparseable label defaults to 1.0, an equal-weight flow, never a
# crash. Every node gets the SAME fixed box height (magnitude is carried by
# the FLOW BANDS, not the node boxes) - each node's own edges stack to fill
# its box height in proportion to their own share of that node's total
# flow, the simplest layout that can never produce an overlapping band.
# ---------------------------------------------------------------------------

_SANKEY_NODE_W = 170.0
_SANKEY_HEIGHT = 420.0
_SANKEY_GAP = 16.0
_SANKEY_MIN_BOX_H = 48.0
_SANKEY_LABEL_SIZE = 15.0


def _sankey_magnitude(label: str) -> float:
    match = re.match(r"\s*(-?[\d.]+)", label or "")
    if match:
        try:
            return max(abs(float(match.group(1))), 0.01)
        except ValueError:
            pass
    return 1.0


def _layout_sankey_flow(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    by_id = {n.id.strip(): n for n in nodes if n.id.strip() and n.label.strip()}
    valid_edges = [e for e in edges if e.source.strip() in by_id and e.target.strip() in by_id]
    if not valid_edges:
        return [], 0.0

    left_ids: list[str] = []
    for e in valid_edges:
        if e.source.strip() not in left_ids:
            left_ids.append(e.source.strip())
    right_ids: list[str] = []
    for e in valid_edges:
        tgt = e.target.strip()
        if tgt not in left_ids and tgt not in right_ids:
            right_ids.append(tgt)
    if not left_ids or not right_ids:
        return [], 0.0

    out_total = {nid: sum(_sankey_magnitude(e.label) for e in valid_edges if e.source.strip() == nid) for nid in left_ids}
    in_total = {nid: sum(_sankey_magnitude(e.label) for e in valid_edges if e.target.strip() == nid) for nid in right_ids}

    def _box_layout(ids: list[str]) -> dict[str, tuple[float, float]]:
        count = len(ids)
        available = max(_SANKEY_HEIGHT, count * _SANKEY_MIN_BOX_H + (count - 1) * _SANKEY_GAP)
        box_h = (available - (count - 1) * _SANKEY_GAP) / count
        layout: dict[str, tuple[float, float]] = {}
        y = top
        for nid in ids:
            layout[nid] = (y, box_h)
            y += box_h + _SANKEY_GAP
        return layout

    left_layout = _box_layout(left_ids)
    right_layout = _box_layout(right_ids)
    content_h = max(
        (y + h for y, h in left_layout.values()), default=top
    ) - top
    content_h = max(content_h, max((y + h for y, h in right_layout.values()), default=top) - top)

    left_x = MARGIN
    right_x = CANVAS_WIDTH - MARGIN - _SANKEY_NODE_W
    palette = _cycling_palette(theme)
    label_size = _scaled_font_size(_SANKEY_LABEL_SIZE)

    band_elements: list[str] = []
    left_cursor = {nid: 0.0 for nid in left_ids}
    right_cursor = {nid: 0.0 for nid in right_ids}
    for color_index, e in enumerate(valid_edges):
        src, tgt = e.source.strip(), e.target.strip()
        mag = _sankey_magnitude(e.label)
        ly, lh = left_layout[src]
        ry, rh = right_layout[tgt]
        l_frac = mag / out_total[src] if out_total[src] > 0 else 1.0 / max(1, sum(1 for x in valid_edges if x.source.strip() == src))
        r_frac = mag / in_total[tgt] if in_total[tgt] > 0 else 1.0 / max(1, sum(1 for x in valid_edges if x.target.strip() == tgt))
        l0, l1 = ly + left_cursor[src], ly + left_cursor[src] + lh * l_frac
        r0, r1 = ry + right_cursor[tgt], ry + right_cursor[tgt] + rh * r_frac
        left_cursor[src] += lh * l_frac
        right_cursor[tgt] += rh * r_frac
        # The flow band's colour IS the diagram's main visual weight (a
        # large filled area, not a thin wedge/ring), so the palette's usual
        # pastel `fill` at this size reads as washed-out - its own darker
        # `stroke` colour is used for the band instead, same reasoning
        # _draw_treemap_tile's own depth-0 fix above already applies.
        _pastel_fill, stroke = palette[left_ids.index(src) % len(palette)]
        points = (
            f"{left_x + _SANKEY_NODE_W:.1f},{l0:.1f} {right_x:.1f},{r0:.1f} "
            f"{right_x:.1f},{r1:.1f} {left_x + _SANKEY_NODE_W:.1f},{l1:.1f}"
        )
        tooltip = f"{by_id[src].label.strip()} → {by_id[tgt].label.strip()}"
        if e.label.strip():
            tooltip = f"{tooltip} ({e.label.strip()})"
        band_elements.append(
            f'<polygon points="{points}" fill="{stroke}" opacity="0.65"><title>{escape(tooltip)}</title></polygon>'
        )

    node_elements: list[str] = []
    for ids, x, layout, anchor in ((left_ids, left_x, left_layout, "start"), (right_ids, right_x, right_layout, "start")):
        for index, nid in enumerate(ids):
            node = by_id[nid]
            y, h = layout[nid]
            if ids is left_ids:
                # White label text is drawn on a left node box below (so it
                # reads against the colourful band meeting it) - the
                # palette's own pastel `fill` is far too light for that;
                # its darker `stroke` becomes the solid box fill instead,
                # confirmed contrast bug, not just a cosmetic lightening.
                _pastel_fill, box_stroke = palette[index % len(palette)]
                fill, stroke = box_stroke, _shade(box_stroke, toward_black=0.2)
            else:
                fill, stroke = theme.surface_color, theme.border_color
            tooltip = node.label.strip()
            if node.detail.strip():
                tooltip = f"{tooltip} — {node.detail.strip()}"
            parts = [f"<title>{escape(tooltip)}</title>"]
            parts.append(
                f'<rect class="diagram-box" x="{x:.1f}" y="{y:.1f}" width="{_SANKEY_NODE_W:.1f}" height="{h:.1f}" '
                f'rx="8" fill="{fill}" stroke="{stroke}" stroke-width="2" filter="url(#{_SHADOW_FILTER_ID})"/>'
            )
            parts.append(
                _fit_boxed_text(
                    x + _SANKEY_NODE_W / 2, y + h / 2, node.label, width=_SANKEY_NODE_W - 20.0, height=h - 14.0,
                    color=theme.text_color if ids is not left_ids else "#ffffff", theme=theme,
                    base_size=label_size, min_size=label_size * 0.72, weight=700,
                )
            )
            node_elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')

    return band_elements + node_elements, content_h


# ---------------------------------------------------------------------------
# strategy_diamond (kind == "strategy_diamond") - Hambrick & Fredrickson's
# "strategy diamond": one central strategic premise (`nodes[0]`) with its
# supporting elements (every other node) arranged evenly around it, each
# joined to the centre by a plain line - a generalised version of the
# classic 4-satellite diamond (Arenas/Differentiators/Vehicles/Staging &
# Pacing around Economic Logic): at exactly 4 satellites, starting the fan
# at 12 o'clock and going clockwise (see `_polar`'s own clock convention)
# naturally places them at 12/3/6/9 o'clock - top, right, bottom, left -
# which is exactly the classic diamond/rhombus silhouette; any other count
# still fans out evenly, just without that one special-cased alignment.
# ---------------------------------------------------------------------------

_DIAMOND_HUB_R = 90.0
_DIAMOND_SAT_R = 26.0
_DIAMOND_ORBIT_GAP = 54.0
_DIAMOND_CAPTION_GAP = 36.0
_DIAMOND_LABEL_SIZE = 17.0
_DIAMOND_DETAIL_SIZE = 15.0
_DIAMOND_MIN_ROW_H = 64.0


def _diamond_points(cx: float, cy: float, r: float) -> str:
    """The four points of an axis-aligned diamond (a square rotated 45
    degrees) of "radius" `r` (centre to each vertex) - the one new shape
    this kind needs that no existing helper draws."""
    return f"{cx:.1f},{cy - r:.1f} {cx + r:.1f},{cy:.1f} {cx:.1f},{cy + r:.1f} {cx - r:.1f},{cy:.1f}"


def _diamond_hub_radius(label: str) -> float:
    """Grows past `_DIAMOND_HUB_R` just enough that `_fit_boxed_text`
    never has to reach its own last-resort ellipsis for the hub's label,
    however long or unbroken it is - a real, confirmed gap: a long
    unbroken "word" (no spaces to wrap on) still needed more lines than
    the base radius's own safe inscribed square (see `_layout_strategy_
    diamond`'s own `_fit_boxed_text` call and its comment on that square's
    geometry) could hold even once the font hit `_fit_boxed_text`'s own
    `min_size` floor. `_wrap` itself never leaves a word unbroken (see its
    own docstring) - growing the box, not the font, is what guarantees a
    fit here, since minimum font size is a hard floor `_fit_boxed_text`
    must not cross."""
    label = " ".join((label or "").split())
    if not label:
        return _DIAMOND_HUB_R
    min_size = _scaled_font_size(11.0)
    r = _DIAMOND_HUB_R
    while r < 240.0:
        usable = r * 0.8 - 12.0  # mirrors _fit_boxed_text's own 0.8x box and padding=6 per side
        if usable > 10.0:
            max_lines = max(int(usable // (min_size * LINE_HEIGHT)), 1)
            full_lines = _wrap(label, font_size=min_size, width=usable, max_lines=1000, bold=True)
            if len(full_lines) <= max_lines:
                return r
        r += 20.0
    return r


def _layout_strategy_diamond(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float,
) -> tuple[list[str], float]:
    """A big central diamond (the central premise, `nodes[0]`, its own
    label/detail fitted directly inside it via `_fit_boxed_text` - there is
    only ever one, so a cramped interior never has to hold more than one
    item's text) with a small diamond marker per supporting element,
    evenly spaced on a circle around it, each joined to the centre by a
    plain line and to its own caption (bold heading + wrapped detail, in a
    left/right split exactly like `_layout_smart_art_wheel`'s own two
    caption stacks - including that style's own confirmed text-wrap-margin
    and `anchor="end"`-box-widening fixes, reused verbatim here since the
    underlying geometry (a central shape, radial markers, two caption
    columns) is the same) by its own leader line.

    The hub and every satellite marker are bare decoration (no `diagram-
    box` - they all radiate from and sit on the SAME shared centre, the
    same reasoning `_layout_smart_art_wheel`'s own wedges document); each
    satellite's real hit-box is instead its own non-overlapping caption
    row, same as that style."""
    count = len(nodes)
    if count < 2:
        return [], 0.0

    hub, satellites = nodes[0], nodes[1:]
    sat_count = len(satellites)
    label_size = _scaled_font_size(_DIAMOND_LABEL_SIZE)
    detail_size = _scaled_font_size(_DIAMOND_DETAIL_SIZE)
    hub_r = _diamond_hub_radius(hub.label)
    orbit_r = hub_r + _DIAMOND_ORBIT_GAP + _DIAMOND_SAT_R
    cx = CANVAS_WIDTH / 2
    caption_w = max(cx - orbit_r - _DIAMOND_SAT_R - _DIAMOND_CAPTION_GAP - MARGIN, 140.0)
    # Same confirmed real gap `_layout_smart_art_wheel`'s own `wrap_w`
    # comment documents: a line wrapped flush to the FULL caption width
    # measures a few px past its own box's right edge once app.services.
    # diagram_render_qa's stricter post-render estimate checks it.
    wrap_w = caption_w - 16.0
    palette = _cycling_palette(theme)
    sweep = 360.0 / sat_count

    sides: list[str] = []
    item_lines: list[tuple[list[str], list[str]]] = []
    item_text_h: list[float] = []
    for index, node in enumerate(satellites):
        mid_angle = index * sweep
        ex, _ey = _polar(0.0, 0.0, orbit_r, mid_angle)
        sides.append("right" if ex >= 0 else "left")
        label_lines = _wrap(node.label, font_size=label_size, width=wrap_w, max_lines=999, bold=True) or ["—"]
        detail_lines = _wrap(node.detail, font_size=detail_size, width=wrap_w, max_lines=999)
        text_h = len(label_lines) * label_size * LINE_HEIGHT
        if detail_lines:
            text_h += 6.0 + len(detail_lines) * detail_size * LINE_HEIGHT
        item_lines.append((label_lines, detail_lines))
        item_text_h.append(text_h)

    row_h = max(_DIAMOND_MIN_ROW_H, max(item_text_h, default=0.0) + 24.0)
    left_count = sides.count("left")
    right_count = sides.count("right")
    content_h = max(left_count * row_h, right_count * row_h, 2 * orbit_r + 2 * _DIAMOND_SAT_R)
    circle_cy = top + content_h / 2
    rows_top = {
        "left": top + (content_h - left_count * row_h) / 2,
        "right": top + (content_h - right_count * row_h) / 2,
    }
    side_index = {"left": 0, "right": 0}

    elements: list[str] = []
    for index, node in enumerate(satellites):
        mid_angle = index * sweep
        mx, my = _polar(cx, circle_cy, orbit_r, mid_angle)
        hub_edge_x, hub_edge_y = _polar(cx, circle_cy, hub_r, mid_angle)
        elements.append(
            f'<line class="diagram-icon" x1="{hub_edge_x:.1f}" y1="{hub_edge_y:.1f}" x2="{mx:.1f}" y2="{my:.1f}" '
            f'stroke="{theme.border_color}" stroke-width="1.5"/>'
        )
        _pastel_fill, fill = _cycling_color(node, theme, index)
        elements.append(
            f'<polygon class="diagram-icon" points="{_diamond_points(mx, my, _DIAMOND_SAT_R)}" '
            f'fill="{fill}" stroke="{theme.surface_color}" stroke-width="2"/>'
        )
        icon_svg = _draw_icon(node.icon, cx=mx, cy=my, r=_DIAMOND_SAT_R * 0.6, color="#ffffff")
        if icon_svg:
            elements.append(icon_svg)
        else:
            elements.append(
                f'<text x="{mx:.1f}" y="{my + 5.0:.1f}" font-size="15" font-weight="800" '
                f'fill="#ffffff" text-anchor="middle" font-family="{escape(theme.font_family)}">{index + 1}</text>'
            )

        side = sides[index]
        row_index = side_index[side]
        side_index[side] += 1
        row_y = rows_top[side] + row_index * row_h
        row_cy = row_y + row_h / 2
        label_lines, detail_lines = item_lines[index]
        own_text_h = item_text_h[index]
        tooltip = node.label.strip()
        if node.detail.strip():
            tooltip = f"{tooltip} — {node.detail.strip()}"
        parts = [f"<title>{escape(tooltip)}</title>"]
        if side == "left":
            caption_x_end = cx - orbit_r - _DIAMOND_SAT_R - _DIAMOND_CAPTION_GAP
            caption_x_start = caption_x_end - caption_w
            anchor = "end"
            text_x = caption_x_end
        else:
            caption_x_start = cx + orbit_r + _DIAMOND_SAT_R + _DIAMOND_CAPTION_GAP
            anchor = "start"
            text_x = caption_x_start
        # Same `anchor="end"` box-widening fix `_layout_smart_art_wheel`'s
        # own comment documents - app.services.diagram_render_qa's right-
        # edge formula for "end"-anchored text needs the box widened past
        # the true text edge by BOX_PADDING, or it always reports a false
        # "12px past its right edge" on the left-side captions.
        box_right = caption_x_end + BOX_PADDING if side == "left" else caption_x_start + caption_w
        parts.append(
            f'<rect class="diagram-box" x="{caption_x_start:.1f}" y="{row_y + 1.0:.1f}" width="{box_right - caption_x_start:.1f}" '
            f'height="{row_h - 2.0:.1f}" fill="{theme.surface_color}" opacity="0"/>'
        )
        leader_x = caption_x_end if side == "left" else caption_x_start
        parts.append(
            f'<line class="diagram-icon" x1="{mx:.1f}" y1="{my:.1f}" x2="{leader_x:.1f}" y2="{row_cy:.1f}" '
            f'stroke="{fill}" stroke-width="1.5"/>'
        )
        text_top = row_cy - own_text_h / 2
        label_svg, label_h = _text(
            text_x, text_top + label_size * 0.85, label_lines, font_size=label_size, weight=700,
            color=fill, font_family=theme.font_family, anchor=anchor,
        )
        parts.append(label_svg)
        if detail_lines:
            detail_svg, _ = _text(
                text_x, text_top + label_h + 6.0 + detail_size * 0.85, detail_lines, font_size=detail_size,
                weight=400, color=theme.muted_color, font_family=theme.font_family, anchor=anchor,
            )
            parts.append(detail_svg)
        elements.append(f'<g class="diagram-node" tabindex="0" role="group">{"".join(parts)}</g>')

    hub_text = hub.label.strip()
    if hub.detail.strip():
        hub_text = f"{hub_text} — {hub.detail.strip()}"
    elements.insert(
        0,
        f'<polygon class="diagram-icon" points="{_diamond_points(cx, circle_cy, hub_r)}" '
        f'fill="{theme.accent_color}" stroke="{theme.surface_color}" stroke-width="3"/>',
    )
    elements.insert(
        1,
        f'<g class="diagram-node" tabindex="0" role="group"><title>{escape(hub_text)}</title>'
        f'<rect class="diagram-box" x="{cx - hub_r:.1f}" y="{circle_cy - hub_r:.1f}" '
        f'width="{2 * hub_r:.1f}" height="{2 * hub_r:.1f}" fill="{theme.surface_color}" opacity="0"/>'
        + _fit_boxed_text(
            # The diamond is the L1-ball {|x|+|y| <= hub_r} - the LARGEST
            # axis-aligned square centred on it that still fits entirely
            # inside has side length exactly hub_r itself (its own corner
            # (hub_r/2, hub_r/2) just touches the diamond's own edge):
            # 0.8x that leaves real visual margin so the text never pokes
            # past the diamond's slanted edges, confirmed by actually
            # rendering this at the un-shrunk 1.0x and seeing the fitted
            # text's own corners cross outside the visible shape. `hub_r`
            # itself (see `_diamond_hub_radius`) already grew enough that
            # this never needs `_fit_boxed_text`'s own last-resort
            # ellipsis, however long or unbroken the hub's label is.
            cx, circle_cy, hub.label, width=hub_r * 0.8, height=hub_r * 0.8,
            color="#ffffff", theme=theme, base_size=18.0, min_size=11.0,
        )
        + "</g>",
    )

    return elements, content_h


# --- stage_gate_process / phased_process / converging_arrows /
# sequence_diagram -----------------------------------------------------------
#
# Four compact alternatives to a long plain flow_chart (real, confirmed
# complaint: a single combined flowchart threading 10+ steps across several
# genuinely distinct patterns reads as one wall of identical boxes, not a
# clear picture - "itne bde flow chart ache ni lgte"). Each targets a shape
# flow_chart's own single-column box-and-arrow chain doesn't express well:
# a linear strip punctuated by checkpoints, a procedure that breaks into a
# few higher-level phases, several parallel approaches converging on one
# result, or a multi-actor request/response exchange.

_GATE_LABEL_SIZE = 15.0
_STAGE_W = 180.0
_GATE_SIZE = 120.0
_STAGE_GATE_GAP = 46.0
_STAGE_ROW_GAP = 64.0
# Every gate is the SAME fixed accent colour regardless of theme/position -
# a checkpoint is semantically one thing (a pass/fail decision), the same
# "a decision gets one fixed semantic colour, not the cycling palette"
# reasoning flow_chart's own decision diamond (_FLOW_ROLE_COLORS) already
# follows, not an arbitrary choice made fresh here.
_GATE_COLORS = ("#fef3c7", "#d97706")


def _layout_stage_gate_process(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """A horizontal strip alternating ordinary STAGE boxes with small GATE
    diamonds (`shape_role == "gate"`) wherever the brief genuinely has a
    checkpoint/validation step between two stages - e.g. "Draft -> Peer
    review? -> Publish", or a technical pipeline's own "call the model ->
    log + correlation ID -> next step" validation points, which otherwise
    have nowhere to go except a plain edge label (banned, see the Key-list
    rule every kind here follows) or a same-looking stage box that reads as
    just another step rather than a real checkpoint. Unlike flow_chart's
    own decision diamond (part of a branching tree), a gate here is never a
    branch point - just a visibly DIFFERENT-shaped step in an otherwise
    strictly linear strip, the same single-file sequence chevron_process/
    gears_process already draw, so a long multi-checkpoint procedure reads
    at a glance as "stages punctuated by checks" instead of a wall of
    identical boxes.

    Wraps to a new row rather than growing the canvas ever wider (unlike
    chevron_process/gears_process's own "grows wider per node" convention) -
    this kind's own roomier 7-shape cap would otherwise shrink the
    effective on-page font past this module's MIN_READABLE_PX floor at the
    widest canvas, the same canvas-vs-font tradeoff bowtie_diagram's own
    fix already solved, solved here by wrapping (keeping canvas width fixed
    at CANVAS_WIDTH) instead of shrinking."""
    count = len(nodes)
    if count == 0:
        return [], CANVAS_WIDTH, 0.0

    def is_gate(node: DiagramNode) -> bool:
        return node.shape_role.strip().lower() == "gate"

    # Two-pass sizing: a stage box's own height depends on its wrapped
    # content (same `_node_block` text-fit guarantee every other list-style
    # kind here relies on - see that function's own docstring), so every
    # stage's natural height is measured with a dry run (x=0, y=0 - only the
    # returned height is used) before any real position is picked, the same
    # "measure first, place second" technique architecture_diagram's own
    # `compute_size` already uses.
    stage_index = 0
    shapes: list[dict] = []
    for node in nodes:
        if is_gate(node):
            shapes.append({"node": node, "gate": True, "w": _GATE_SIZE, "h": _GATE_SIZE})
        else:
            fill, stroke = _cycling_color_bold(node, theme, stage_index)
            stage_index += 1
            _, natural_h = _node_block(node, x=0.0, y=0.0, width=_STAGE_W, theme=theme, colors=(fill, stroke))
            shapes.append({"node": node, "gate": False, "w": _STAGE_W, "h": natural_h, "colors": (fill, stroke)})

    available_w = CANVAS_WIDTH - 2 * MARGIN
    rows: list[list[dict]] = []
    current_row: list[dict] = []
    current_w = 0.0
    for shape in shapes:
        added_w = shape["w"] if not current_row else shape["w"] + _STAGE_GATE_GAP
        if current_row and current_w + added_w > available_w:
            rows.append(current_row)
            current_row = []
            current_w = 0.0
            added_w = shape["w"]
        current_row.append(shape)
        current_w += added_w
    if current_row:
        rows.append(current_row)

    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    key_entries: list[tuple[str, str, str]] = []
    y = top
    index = 0
    prev_anchor: tuple[float, float] | None = None  # (cx of last shape, bottom y) of the previous row
    for row in rows:
        row_h = max(shape["h"] for shape in row)
        row_w = sum(shape["w"] for shape in row) + (len(row) - 1) * _STAGE_GATE_GAP
        cy = y + row_h / 2
        x = MARGIN + (available_w - row_w) / 2
        row_edges: list[tuple[float, float]] = []
        for shape in row:
            node, w, h = shape["node"], shape["w"], shape["h"]
            if shape["gate"]:
                elements.append(
                    _draw_diamond(
                        node, cx=x + w / 2, cy=cy, width=w, height=h, theme=theme,
                        colors=_GATE_COLORS, base_size=_GATE_LABEL_SIZE, min_size=10.5,
                    )
                )
            else:
                svg, _ = _node_block(node, x=x, y=cy - h / 2, width=w, theme=theme, colors=shape["colors"])
                elements.append(svg)
            row_edges.append((x, x + w))
            key_entries.append((str(index + 1), node.label, node.detail))
            index += 1
            x += w + _STAGE_GATE_GAP

        for (_, left_right), (right_left, _unused) in zip(row_edges, row_edges[1:]):
            elements.append(
                f'<line x1="{left_right:.1f}" y1="{cy:.1f}" x2="{right_left:.1f}" y2="{cy:.1f}" '
                f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
            )

        if prev_anchor is not None:
            prev_cx, prev_bottom = prev_anchor
            first_cx = row_edges[0][0] + (row_edges[0][1] - row_edges[0][0]) / 2
            mid_y = (prev_bottom + y) / 2
            elements.append(
                f'<path d="M {prev_cx:.1f} {prev_bottom:.1f} L {prev_cx:.1f} {mid_y:.1f} '
                f'L {first_cx:.1f} {mid_y:.1f} L {first_cx:.1f} {y:.1f}" fill="none" '
                f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
            )
        last_cx = row_edges[-1][0] + (row_edges[-1][1] - row_edges[-1][0]) / 2
        prev_anchor = (last_cx, y + row_h)
        y += row_h + _STAGE_ROW_GAP

    bottom = y - _STAGE_ROW_GAP
    key_gap = 30.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=bottom + key_gap, width=CANVAS_WIDTH - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, CANVAS_WIDTH, (bottom + key_gap + key_h - top)


_PHASE_HEADER_H = 30.0
_PHASE_STEP_H = 60.0
_PHASE_PAD = 20.0
_PHASE_STEP_GAP = 16.0
_PHASE_GAP = 44.0
_PHASE_LABEL_SIZE = 15.0
_PHASE_STEP_LABEL_SIZE = 15.0


def _layout_phased_process(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float]:
    """Steps grouped into labelled PHASE bands (`DiagramNode.lane`), stacked
    top to bottom in the order their phase is first seen - a long multi-
    step procedure naturally breaks into a few higher-level stages (Design
    -> Build -> Launch; Capture -> Process -> Serve) long before it grows
    unreadable as one flat chain, the same "chunk it" instinct swimlane
    already applies per-ACTOR; this applies it per-PHASE of one single
    procedure instead - the shape `swimlane` doesn't cover (its own lanes
    are WHO does the work, not WHEN within one continuous procedure). Each
    phase gets its own hue (its steps a light tint of that same hue) so a
    reader can tell which phase a step belongs to at a glance, the same
    per-group colouring architecture_diagram's own containers just gained."""
    labelled = [n for n in nodes if n.label.strip()]
    if not labelled:
        return [], 0.0

    phases: list[str] = []
    steps_by_phase: dict[str, list[DiagramNode]] = {}
    for node in labelled:
        phase = node.lane.strip() or "—"
        if phase not in steps_by_phase:
            phases.append(phase)
            steps_by_phase[phase] = []
        steps_by_phase[phase].append(node)

    band_w = CANVAS_WIDTH - 2 * MARGIN
    palette = _cycling_palette(theme)
    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    key_entries: list[tuple[str, str, str]] = []
    y = top
    index = 0
    prev_anchor: tuple[float, float] | None = None
    for phase_idx, phase in enumerate(phases):
        steps = steps_by_phase[phase]
        fill, stroke = palette[phase_idx % len(palette)]
        step_count = len(steps)
        inner_w = band_w - 2 * _PHASE_PAD
        step_w = max(100.0, (inner_w - (step_count - 1) * _PHASE_STEP_GAP) / step_count)
        step_h = _PHASE_STEP_H
        band_h = _PHASE_HEADER_H + step_h + 2 * (_PHASE_PAD * 0.6)
        band_x = MARGIN
        band_y = y
        elements.append(
            f'<rect x="{band_x:.1f}" y="{band_y:.1f}" width="{band_w:.1f}" height="{band_h:.1f}" rx="12" '
            f'fill="{_tint(stroke, toward_white=0.9)}" stroke="{stroke}" stroke-width="2" stroke-dasharray="6 4"/>'
        )
        label_svg, _ = _text(
            band_x + 16.0, band_y + _PHASE_HEADER_H * 0.68, [phase], font_size=_scaled_font_size(_PHASE_LABEL_SIZE),
            weight=700, color=stroke, font_family=theme.font_family, anchor="start",
        )
        elements.append(label_svg)
        step_cy = band_y + _PHASE_HEADER_H + (_PHASE_PAD * 0.6) + step_h / 2
        sx = band_x + _PHASE_PAD
        step_centers: list[tuple[float, float]] = []
        # Steps are a solid rich fill (the phase's own hue), not a pale
        # tint - only the band CONTAINER behind them stays pale/recessive
        # (a grouping background, the same convention architecture_
        # diagram's own nested containers use), so a reader's eye still
        # lands on the actual process boxes first.
        step_fill, step_border = stroke, _shade(stroke, toward_black=0.3)
        step_label_color, _step_detail_color = _readable_text_colors(step_fill, theme)
        for step_idx, node in enumerate(steps):
            elements.append(
                f'<rect class="diagram-box" x="{sx:.1f}" y="{step_cy - step_h / 2:.1f}" width="{step_w:.1f}" '
                f'height="{step_h:.1f}" rx="10" fill="{step_fill}" stroke="{step_border}" stroke-width="2"/>'
                + _fit_boxed_text(
                    sx + step_w / 2, step_cy, node.label, width=step_w - 16.0, height=step_h - 14.0,
                    color=step_label_color, theme=theme, base_size=_PHASE_STEP_LABEL_SIZE, min_size=10.5,
                )
            )
            step_centers.append((sx, sx + step_w))
            label = f"{phase}: {node.label}" if phase != "—" else node.label
            key_entries.append((str(index + 1), label, node.detail))
            index += 1
            if step_idx < step_count - 1:
                elements.append(
                    f'<line x1="{sx + step_w:.1f}" y1="{step_cy:.1f}" x2="{sx + step_w + _PHASE_STEP_GAP:.1f}" '
                    f'y2="{step_cy:.1f}" stroke="{stroke}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
                )
            sx += step_w + _PHASE_STEP_GAP

        if prev_anchor is not None:
            prev_cx, prev_bottom = prev_anchor
            first_cx = step_centers[0][0] + (step_centers[0][1] - step_centers[0][0]) / 2
            mid_y = (prev_bottom + band_y) / 2
            elements.append(
                f'<path d="M {prev_cx:.1f} {prev_bottom:.1f} L {prev_cx:.1f} {mid_y:.1f} '
                f'L {first_cx:.1f} {mid_y:.1f} L {first_cx:.1f} {band_y:.1f}" fill="none" '
                f'stroke="{theme.accent_color}" stroke-width="2" marker-end="url(#diagram-arrow)"/>'
            )
        last_cx = step_centers[-1][0] + (step_centers[-1][1] - step_centers[-1][0]) / 2
        prev_anchor = (last_cx, band_y + band_h)
        y += band_h + _PHASE_GAP

    bottom = y - _PHASE_GAP
    key_gap = 28.0
    key_elements, key_h = _key_table_rows(key_entries, top=bottom + key_gap, width=band_w, theme=theme)
    elements.extend(key_elements)
    return elements, (bottom + key_gap + key_h - top)


_CONVERGE_SOURCE_W = 230.0
_CONVERGE_ROW_H = 60.0
_CONVERGE_ROW_GAP = 16.0
_CONVERGE_RESULT_W = 200.0
_CONVERGE_RESULT_H = 90.0
_CONVERGE_GAP = 60.0
_CONVERGE_LABEL_SIZE = 15.0


def _layout_converging_arrows(
    nodes: list[DiagramNode], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """Several independent sources - alternative approaches, parallel
    causes, competing inputs (`shape_role` left blank) - fan in via plain
    diagonal lines to a shared apex, then ONE trunk line continues into the
    single shared RESULT (`shape_role == "result"`, or the last node in
    `nodes` if none is tagged) - exactly bowtie_diagram's own cause-side
    funnel, reused standalone for the simpler "many things lead to one
    outcome" shape with no event/consequence/barrier structure of its own.
    Good for "whichever approach you take, it still ends in X" - several
    genuinely PARALLEL approaches (not a time sequence of steps) that all
    converge on the same place."""
    labelled = [n for n in nodes if n.label.strip()]
    if len(labelled) < 2:
        return [], CANVAS_WIDTH, 0.0
    result = next((n for n in labelled if n.shape_role.strip().lower() == "result"), labelled[-1])
    sources = [n for n in labelled if n is not result]

    # A source's own height depends on its wrapped content (same
    # `_node_block` text-fit guarantee every other list-style kind here
    # relies on), so - same "measure first, place second" two-pass
    # technique stage_gate_process's own sizing just above already uses -
    # every source's natural height is measured with a dry run before
    # `source_ys` is spaced out. A real, confirmed bug: using the fixed
    # `_CONVERGE_ROW_H` for spacing regardless of actual content let a
    # two-line-wrapped source box overlap its own neighbour.
    source_heights = [
        _node_block(node, x=0.0, y=0.0, width=_CONVERGE_SOURCE_W, theme=theme)[1] for node in sources
    ]
    source_ys: list[float] = []
    y_cursor = top
    for height in source_heights:
        source_ys.append(y_cursor + height / 2)
        y_cursor += height + _CONVERGE_ROW_GAP
    mid_y = (source_ys[0] + source_ys[-1]) / 2 if source_ys else top + _CONVERGE_ROW_H / 2

    canvas_w = CANVAS_WIDTH
    source_x = MARGIN
    apex_x = source_x + _CONVERGE_SOURCE_W + _CONVERGE_GAP
    result_x = apex_x + _CONVERGE_GAP
    result_w = min(_CONVERGE_RESULT_W, canvas_w - MARGIN - result_x)

    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    key_entries: list[tuple[str, str, str]] = []
    for index, (node, sy, height) in enumerate(zip(sources, source_ys, source_heights)):
        fill, stroke = _cycling_color_bold(node, theme, index)
        elements.append(
            f'<line x1="{source_x + _CONVERGE_SOURCE_W:.1f}" y1="{sy:.1f}" x2="{apex_x:.1f}" y2="{mid_y:.1f}" '
            f'stroke="{stroke}" stroke-width="2"/>'
        )
        svg, _ = _node_block(
            node, x=source_x, y=sy - height / 2, width=_CONVERGE_SOURCE_W, theme=theme, colors=(fill, stroke)
        )
        elements.append(svg)
        key_entries.append((str(index + 1), node.label, node.detail))

    elements.append(
        f'<line x1="{apex_x:.1f}" y1="{mid_y:.1f}" x2="{result_x:.1f}" y2="{mid_y:.1f}" '
        f'stroke="{theme.accent_color}" stroke-width="3" marker-end="url(#diagram-arrow)"/>'
    )
    elements.append(
        f'<rect class="diagram-box" x="{result_x:.1f}" y="{mid_y - _CONVERGE_RESULT_H / 2:.1f}" '
        f'width="{result_w:.1f}" height="{_CONVERGE_RESULT_H:.1f}" rx="14" '
        f'fill="{theme.accent_soft}" stroke="{theme.accent_color}" stroke-width="3"/>'
        + _fit_boxed_text(
            result_x + result_w / 2, mid_y, result.label, width=result_w - 24.0, height=_CONVERGE_RESULT_H - 20.0,
            color=theme.text_color, theme=theme, base_size=_CONVERGE_LABEL_SIZE + 2.0, min_size=11.0, weight=800,
        )
    )
    key_entries.append(("", result.label, result.detail))

    bottom = max(
        source_ys[-1] + source_heights[-1] / 2 if source_ys else top + _CONVERGE_ROW_H,
        mid_y + _CONVERGE_RESULT_H / 2,
    )
    key_gap = 30.0
    key_elements, key_h = _key_table_rows(key_entries, top=bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme)
    elements.extend(key_elements)
    return elements, canvas_w, (bottom + key_gap + key_h - top)


_SEQ_ACTOR_W = 150.0
_SEQ_ACTOR_H = 54.0
_SEQ_ACTOR_GAP = 90.0
_SEQ_STEP_H = 56.0
_SEQ_LIFELINE_TOP_GAP = 20.0
_SEQ_LABEL_SIZE = 15.0
_SEQ_MIN_LABEL_SIZE = 11.0


def _layout_sequence_diagram(
    nodes: list[DiagramNode], edges: list[DiagramEdge], *, theme: TemplateTheme, top: float
) -> tuple[list[str], float, float]:
    """The real UML sequence-diagram notation - one vertical dashed
    LIFELINE per actor/component (`nodes`, left to right in the order
    given), topped with a small actor box, and one horizontal arrow per
    MESSAGE (`edges`, read top to bottom in LIST order - time runs
    downward, the same convention every real sequence diagram uses) between
    two lifelines, numbered in a small badge at its own midpoint rather
    than carrying its own text on the arrow (the same Key-list-not-on-the-
    arrow rule every kind in this module already follows). Purpose-built
    for exactly the shape a technical request/response exchange actually
    has (a user calls a system, which calls a model, which calls a tool,
    which replies back) - genuinely different from flow_chart's own
    single-actor box-and-arrow chain, and the right notation when WHO is
    talking to WHOM matters as much as the order it happens in."""
    actors = [n for n in nodes if n.label.strip()]
    if len(actors) < 2 or not edges:
        return [], CANVAS_WIDTH, 0.0
    by_id = {n.id: i for i, n in enumerate(actors) if n.id}
    messages = [e for e in edges if e.source in by_id and e.target in by_id and e.source != e.target]
    if not messages:
        return [], CANVAS_WIDTH, 0.0

    count = len(actors)

    # Every dimension scales together by one `scale` factor (shrunk just
    # enough to clear the page's readability floor) so more actors never
    # silently shrink the effective on-page font past MIN_READABLE_PX - the
    # same canvas-vs-font tradeoff bowtie_diagram's own `_size_at` fix
    # already solved, same technique reused here: a real, confirmed case
    # (4 actors) grew the canvas to 950px, pushing _SEQ_LABEL_SIZE=15.0's
    # effective on-page size to 10.5px, just under the 11px floor.
    def _size_at(scale: float) -> tuple[float, float, float]:
        actor_w = _SEQ_ACTOR_W * scale
        actor_gap = _SEQ_ACTOR_GAP * scale
        total_w = count * actor_w + (count - 1) * actor_gap
        canvas_w = max(CANVAS_WIDTH, total_w + 2 * MARGIN)
        return actor_w, actor_gap, canvas_w

    font_size = _SEQ_LABEL_SIZE
    scale = 1.0
    actor_w, actor_gap, canvas_w = _size_at(scale)
    while canvas_w * _MIN_READABLE_PX > font_size * CONTENT_WIDTH and font_size > _SEQ_MIN_LABEL_SIZE:
        scale = max(_SEQ_MIN_LABEL_SIZE / _SEQ_LABEL_SIZE, scale * 0.92)
        font_size = _SEQ_LABEL_SIZE * scale
        actor_w, actor_gap, canvas_w = _size_at(scale)

    total_w = count * actor_w + (count - 1) * actor_gap
    start_x = (canvas_w - total_w) / 2
    actor_cx = [start_x + actor_w / 2 + i * (actor_w + actor_gap) for i in range(count)]

    actor_top = top
    actor_bottom = actor_top + _SEQ_ACTOR_H
    lifeline_top = actor_bottom + _SEQ_LIFELINE_TOP_GAP
    lifeline_bottom = lifeline_top + len(messages) * _SEQ_STEP_H + _SEQ_STEP_H / 2

    elements: list[str] = [_arrow_marker("diagram-arrow", theme.accent_color)]
    for index, node in enumerate(actors):
        fill, stroke = _cycling_color_bold(node, theme, index)
        label_color, _detail_color = _readable_text_colors(fill, theme)
        cx = actor_cx[index]
        elements.append(
            f'<line x1="{cx:.1f}" y1="{lifeline_top:.1f}" x2="{cx:.1f}" y2="{lifeline_bottom:.1f}" '
            f'stroke="{stroke}" stroke-width="2" stroke-dasharray="5 5"/>'
        )
        elements.append(
            f'<rect class="diagram-box" x="{cx - actor_w / 2:.1f}" y="{actor_top:.1f}" '
            f'width="{actor_w:.1f}" height="{_SEQ_ACTOR_H:.1f}" rx="10" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="2.5"/>'
            + _fit_boxed_text(
                cx, actor_top + _SEQ_ACTOR_H / 2, node.label, width=actor_w - 16.0, height=_SEQ_ACTOR_H - 14.0,
                color=label_color, theme=theme, base_size=font_size, min_size=10.5, weight=700,
            )
        )

    key_entries: list[tuple[str, str, str]] = []
    for index, edge in enumerate(messages):
        sx, tx = actor_cx[by_id[edge.source]], actor_cx[by_id[edge.target]]
        y = lifeline_top + _SEQ_STEP_H * (index + 1)
        elements.append(
            f'<line x1="{sx:.1f}" y1="{y:.1f}" x2="{tx:.1f}" y2="{y:.1f}" '
            f'stroke="{theme.accent_color}" stroke-width="2.5" marker-end="url(#diagram-arrow)"/>'
        )
        badge_cx = (sx + tx) / 2
        elements.append(
            f'<circle cx="{badge_cx:.1f}" cy="{y:.1f}" r="15" fill="{theme.accent_color}" stroke="#ffffff" stroke-width="2"/>'
            + _fit_boxed_text(
                badge_cx, y, str(index + 1), width=26.0, height=26.0,
                color="#ffffff", theme=theme, base_size=14.0, min_size=10.0, weight=800,
            )
        )
        source_label = actors[by_id[edge.source]].label
        target_label = actors[by_id[edge.target]].label
        message_text = edge.label.strip() or "—"
        key_entries.append((str(index + 1), f"{source_label} -> {target_label}", message_text))

    bottom = lifeline_bottom
    key_gap = 30.0
    key_elements, key_h = _key_table_rows(
        key_entries, top=bottom + key_gap, width=canvas_w - 2 * MARGIN, theme=theme
    )
    elements.extend(key_elements)
    return elements, canvas_w, (bottom + key_gap + key_h - top)


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------


def render_diagram_svg(
    spec: DiagramSpec, theme: TemplateTheme, *, gap_scale: float = 1.0
) -> tuple[bytes, int, int]:
    """Render a validated `DiagramSpec` to a standalone SVG document.

    Returns (utf-8 svg bytes, intrinsic width, intrinsic height) so the caller
    can store them exactly like a generated image's dimensions.

    `gap_scale` (1.0 = normal) only affects a flow_chart/process's own
    vertical spine spacing - see _layout_flow_chart's own comment on its
    `gap` variable, and render_diagram_svg_fitting, the caller that actually
    searches for a value that fits a given page slot. Every other kind
    ignores it; this is deliberately a narrow, additive capability, not a
    blanket "shrink everything" knob.
    """
    # DiagramSpec.label_scale (the editor's "increase text size" control -
    # see its own docstring): clamped to [1.0, 1.5] here, not trusted on
    # faith - an unbounded or shrinking value could push a diagram back
    # under the readability floor, or grow it unboundedly. Reset via the
    # token (not a bare re-assignment) so an exception part-way through
    # this render can never leave a stale scale bleeding into the NEXT
    # render on this same context.
    _scale_token = _label_scale_ctx.set(max(1.0, min(1.5, spec.label_scale or 1.0)))
    try:
        return _render_diagram_svg(spec, theme, gap_scale=gap_scale)
    finally:
        _label_scale_ctx.reset(_scale_token)


def _render_diagram_svg(spec: DiagramSpec, theme: TemplateTheme, *, gap_scale: float) -> tuple[bytes, int, int]:
    kind = spec.normalised_kind()
    top = MARGIN
    title_svg = ""
    has_title = bool(spec.title.strip())
    if has_title:
        # max_lines was a hard 1 - a title longer than one line at this
        # width (very common: this module's own titles are routinely
        # prefixed "Fig. N: " and often end in a parenthetical, e.g. "Fig.
        # 3: Oscilloscope setup — quick checklist & visible controls")
        # got silently cut off with a trailing "…", the same truncation
        # bug class already fixed for `_node_block` and `_circle_node`.
        # `top += title_h + 20` just below already sizes the rest of the
        # layout from the title's REAL height, so a second line costs
        # nothing but a little vertical space - never a layout bug.
        # A gradient-less (see _sheen_overlay_rect's own comment on why -
        # no per-render id-collision risk) accent banner behind the title,
        # white bold text on top - the "clean section header/title banner"
        # look real presentation-software infographics use, instead of
        # plain text floating on the page background. The underlying
        # title_lines/sizing/wrap contract is completely unchanged (same
        # `_wrap`/`_text` calls, same 2-line-never-truncate guarantee) -
        # only the background behind it and its colour are new, so every
        # existing "does the title text say X" test keeps passing.
        # The bar's own markup (rect + centred text) is built LATER, once
        # `canvas_w` is final (see just below the kind dispatch, right before
        # `canvas_h` is computed) - not here, where only the DEFAULT
        # `CANVAS_WIDTH` is known yet. Root-cause fix for a real, confirmed
        # bug: well over a dozen kinds (concept_map, hierarchy, swimlane,
        # network_mesh, decision_tree, sequence_diagram, ...) widen their OWN
        # canvas past CANVAS_WIDTH after this point, but the title bar used
        # to be drawn right here, baked to the OLD, narrower CANVAS_WIDTH - so
        # on every one of those widened diagrams the finished title banner
        # visibly stopped short of the canvas's real right edge, reading as
        # left-aligned rather than centred/full-width (a real screenshot: a
        # concept_map wheel wider than CANVAS_WIDTH left its title banner
        # ending well before the wheel's own rightmost circle). The WRAP
        # width stays CANVAS_WIDTH-based deliberately, never canvas_w (which
        # isn't known yet, and re-wrapping wider after the fact could change
        # the line count/height computed here, shifting `top` and every
        # layout function's placement below it out from under them) - a
        # title that already wraps cleanly at the narrower width only ever
        # needs MORE room once centred on a wider canvas, never less, so this
        # never reintroduces the truncation bug the 2-line wrap exists for.
        title_font_size = _scaled_font_size(21)
        title_lines = _wrap(spec.title, font_size=title_font_size, width=CANVAS_WIDTH - 2 * MARGIN - 32, max_lines=2, bold=True)
        bar_pad = 14.0
        _, title_text_h = _text(
            CANVAS_WIDTH / 2,
            top + bar_pad + title_font_size,
            title_lines,
            font_size=title_font_size,
            weight=700,
            color="#ffffff",
            font_family=theme.font_family,
        )
        bar_h = title_text_h + 2 * bar_pad
        title_top = top
        title_h = bar_h
        top += title_h + 20

    canvas_w = CANVAS_WIDTH
    if kind == "cycle":
        # The caption drawn ABOVE the canvas (title_svg, just above) already
        # shows the diagram's full title, including the "Fig. N: " prefix
        # app.services.diagram_service._with_figure_caption adds - passing
        # that SAME, already-prefixed string to the ring's own CENTER
        # circle too (see _layout_ring_process) would literally repeat
        # "Fig. 1: ..." a second time, redundant and visually confirmed
        # cramped on a real generated diagram. The center circle gets the
        # bare concept name instead.
        elements, canvas_w, content_h = _layout_ring_process(
            spec.nodes, spec.edges, theme=theme, top=top,
            title=_FIGURE_PREFIX_RE.sub("", spec.title), gap_scale=gap_scale,
        )
    elif kind in ("flow_chart", "process"):
        # A plain sequential procedure - not a repeating cycle - picks ONE
        # of several distinct visual styles (see `_flow_chart_style`'s own
        # module comment, just above `_layout_process_ribbon`, for the
        # diagram-variety fix this is) rather than always the single
        # oval/rectangle/diamond column; a genuine decision/branch always
        # keeps that column, since it's the only style that can draw one.
        style = _flow_chart_style(
            spec.title + "|" + "|".join(n.label for n in spec.nodes),
            allow_standard_only=flow_chart_allow_standard_only(spec.nodes, spec.edges),
            override=spec.style_override,
        )
        if style == "ribbon":
            elements, content_h = _layout_process_ribbon(spec.nodes, theme=theme, top=top, gap_scale=gap_scale)
        elif style == "step_cards":
            elements, content_h = _layout_process_step_cards(spec.nodes, theme=theme, top=top, gap_scale=gap_scale)
        elif style == "zigzag":
            elements, content_h = _layout_process_zigzag(spec.nodes, theme=theme, top=top, gap_scale=gap_scale)
        elif style == "banner":
            elements, content_h = _layout_process_banner(spec.nodes, theme=theme, top=top, gap_scale=gap_scale)
        elif style == "scurve":
            elements, content_h = _layout_process_scurve(spec.nodes, theme=theme, top=top, gap_scale=gap_scale)
        elif style == "ring":
            elements, canvas_w, content_h = _layout_ring_process(
                spec.nodes, spec.edges, theme=theme, top=top,
                title=_FIGURE_PREFIX_RE.sub("", spec.title), gap_scale=gap_scale,
            )
        elif style == "chain":
            elements, content_h = _layout_process_chain(spec.nodes, theme=theme, top=top, gap_scale=gap_scale)
        else:
            elements, canvas_w, content_h = _layout_standard_flowchart(
                spec.nodes, spec.edges, theme=theme, top=top, gap_scale=gap_scale
            )
    elif kind == "data_flow_diagram":
        elements, content_h = _layout_dfd(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "swimlane":
        elements, canvas_w, content_h = _layout_swimlane(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "hierarchy":
        elements, content_h, canvas_w = _layout_hierarchy(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "comparison":
        elements, content_h = _layout_comparison(spec.nodes, theme=theme, top=top)
    elif kind == "circuit_schematic":
        elements, content_h = _layout_circuit_schematic(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "periodic_table":
        elements, content_h = _layout_periodic_table(spec.nodes, theme=theme, top=top)
    elif kind in ("concept_map", "conceptual"):
        elements, canvas_w, content_h = _layout_concept_wheel(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "er_diagram":
        elements, canvas_w, content_h = _layout_er(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "schematic":
        elements, content_h = _layout_schematic(spec, theme=theme, top=top)
    elif kind == "graph":
        elements, content_h = _layout_graph(spec, theme=theme, top=top)
    elif kind == "pyramid":
        pyramid_style = _pyramid_style(spec.title + "|" + "|".join(n.label for n in spec.nodes))
        if pyramid_style == "annotated" and not spec.pyramid_inverted:
            elements, content_h = _layout_pyramid_annotated(spec.nodes, theme=theme, top=top)
        else:
            elements, content_h = _layout_pyramid(spec.nodes, theme=theme, top=top, inverted=spec.pyramid_inverted)
    elif kind == "funnel":
        # The exact same wide-top/narrow-bottom trapezoid-stack geometry
        # _layout_pyramid's own `inverted=True` path already draws (see its
        # docstring) - "funnel" is its own named kind (rather than asking
        # the model to remember "pyramid + pyramid_inverted=true") purely
        # so a narrowing-stages brief (a sales/conversion/learning funnel)
        # has an obvious, discoverable kind name of its own; always forces
        # inverted regardless of `spec.pyramid_inverted`, since a funnel
        # that happened to be left False would otherwise silently draw as
        # an upright pyramid instead.
        lane_count = len({n.lane.strip() for n in spec.nodes if n.lane.strip()})
        funnel_style = _funnel_style(spec.title + "|" + "|".join(n.label for n in spec.nodes))
        if funnel_style == "swimlane" and lane_count >= 2:
            elements, content_h = _layout_funnel_swimlane(spec.nodes, theme=theme, top=top)
        else:
            elements, content_h = _layout_pyramid(spec.nodes, theme=theme, top=top, inverted=True)
    elif kind == "honeycomb":
        elements, content_h = _layout_honeycomb(spec.nodes, theme=theme, top=top)
    elif kind == "puzzle_pieces":
        elements, canvas_w, content_h = _layout_puzzle_pieces(spec.nodes, theme=theme, top=top)
    elif kind == "gears_process":
        elements, canvas_w, content_h = _layout_gears_process(spec.nodes, theme=theme, top=top)
    elif kind == "matrix":
        elements, content_h = _layout_matrix(spec, theme=theme, top=top)
    elif kind == "radial_mindmap":
        elements, canvas_w, content_h = _layout_radial_mindmap(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "venn":
        elements, content_h = _layout_venn(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "chevron_process":
        chevron_style = _chevron_process_style(spec.title + "|" + "|".join(n.label for n in spec.nodes))
        if chevron_style == "diagonal":
            elements, canvas_w, content_h = _layout_chevron_diagonal(spec.nodes, theme=theme, top=top)
        else:
            elements, canvas_w, content_h = _layout_chevron_process(spec.nodes, theme=theme, top=top)
    elif kind == "timeline":
        elements, canvas_w, content_h = _layout_timeline(spec.nodes, theme=theme, top=top)
    elif kind == "staircase_process":
        staircase_style = _staircase_process_style(spec.title + "|" + "|".join(n.label for n in spec.nodes))
        if staircase_style == "cubes":
            elements, canvas_w, content_h = _layout_staircase_cubes(spec.nodes, theme=theme, top=top)
        else:
            elements, canvas_w, content_h = _layout_staircase_process(spec.nodes, theme=theme, top=top)
    elif kind == "balance_comparison":
        elements, content_h = _layout_balance_comparison(spec, theme=theme, top=top)
    elif kind == "nested_circles":
        elements, content_h = _layout_nested_circles(spec.nodes, theme=theme, top=top)
    elif kind == "network_mesh":
        elements, canvas_w, content_h = _layout_network_mesh(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "flow_network":
        elements, canvas_w, content_h = _layout_flow_network(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "radial_flow":
        elements, canvas_w, content_h = _layout_radial_flow(
            spec.nodes, spec.edges, theme=theme, top=top, title=spec.title
        )
    elif kind == "decision_tree":
        elements, canvas_w, content_h = _layout_decision_tree(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "fishbone":
        elements, canvas_w, content_h = _layout_fishbone(spec.nodes, theme=theme, top=top)
    elif kind == "layered_diagram":
        layered_style = _layered_diagram_style(spec.title + "|" + "|".join(n.label for n in spec.nodes))
        if layered_style == "disks":
            elements, content_h = _layout_layered_disks(spec.nodes, theme=theme, top=top)
        elif layered_style == "rings":
            elements, content_h = _layout_layered_rings(spec.nodes, theme=theme, top=top)
        else:
            elements, content_h = _layout_layered_bands(spec.nodes, theme=theme, top=top)
    elif kind == "gantt_chart":
        elements, content_h = _layout_gantt_chart(spec.nodes, theme=theme, top=top)
    elif kind == "donut_segments":
        elements, content_h = _layout_donut_segments(spec.nodes, theme=theme, top=top)
    elif kind == "pie_wedge":
        elements, content_h = _layout_pie_wedge(spec.nodes, theme=theme, top=top)
    elif kind == "orbit_diagram":
        elements, content_h = _layout_orbit_diagram(spec.nodes, theme=theme, top=top)
    elif kind == "progress_rings":
        elements, content_h = _layout_progress_rings(spec.nodes, theme=theme, top=top)
    elif kind == "flower_petal":
        elements, content_h = _layout_flower_petal(spec.nodes, theme=theme, top=top)
    elif kind == "hourglass_diagram":
        elements, content_h = _layout_hourglass_diagram(spec.nodes, theme=theme, top=top)
    elif kind == "bridge_process":
        elements, canvas_w, content_h = _layout_bridge_process(spec.nodes, theme=theme, top=top)
    elif kind == "chain_links":
        elements, canvas_w, content_h = _layout_chain_links(spec.nodes, theme=theme, top=top)
    elif kind == "wavy_journey_path":
        elements, canvas_w, content_h = _layout_wavy_journey_path(spec.nodes, theme=theme, top=top)
    elif kind == "org_chart":
        elements, content_h, canvas_w = _layout_org_chart(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "architecture_diagram":
        elements, canvas_w, content_h = _layout_architecture_diagram(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "spectrum":
        elements, canvas_w, content_h = _layout_spectrum(spec, theme=theme, top=top)
    elif kind == "iceberg":
        elements, canvas_w, content_h = _layout_iceberg(spec.nodes, theme=theme, top=top)
    elif kind == "feedback_loop_process":
        elements, canvas_w, content_h = _layout_feedback_loop_process(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "causal_loop":
        elements, canvas_w, content_h = _layout_causal_loop(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "input_process_output":
        elements, canvas_w, content_h = _layout_ipo(spec.nodes, theme=theme, top=top)
    elif kind == "ranked_bars":
        elements, canvas_w, content_h = _layout_ranked_bars(spec.nodes, theme=theme, top=top)
    elif kind == "acronym_breakdown":
        elements, canvas_w, content_h = _layout_acronym_breakdown(spec.nodes, theme=theme, top=top)
    elif kind == "bowtie_diagram":
        elements, canvas_w, content_h = _layout_bowtie_diagram(spec.nodes, theme=theme, top=top)
    elif kind == "raci_matrix":
        elements, content_h = _layout_raci_matrix(spec.nodes, theme=theme, top=top)
    elif kind == "decision_matrix":
        elements, content_h = _layout_decision_matrix(spec, theme=theme, top=top)
    elif kind == "quadrant_bubble_chart":
        elements, content_h = _layout_quadrant_bubble_chart(spec, theme=theme, top=top)
    elif kind == "kanban_board":
        elements, content_h = _layout_kanban_board(spec.nodes, theme=theme, top=top)
    elif kind == "sipoc_diagram":
        elements, content_h = _layout_sipoc_diagram(spec.nodes, theme=theme, top=top)
    elif kind == "value_chain":
        elements, canvas_w, content_h = _layout_value_chain(spec.nodes, theme=theme, top=top)
    elif kind == "gauge_chart":
        elements, content_h = _layout_gauge_chart(spec.nodes, theme=theme, top=top)
    elif kind == "tree_map":
        elements, content_h = _layout_tree_map(spec.nodes, theme=theme, top=top)
    elif kind == "sankey_flow":
        elements, content_h = _layout_sankey_flow(spec.nodes, spec.edges, theme=theme, top=top)
    elif kind == "strategy_diamond":
        elements, content_h = _layout_strategy_diamond(spec.nodes, theme=theme, top=top)
    elif kind == "stage_gate_process":
        elements, canvas_w, content_h = _layout_stage_gate_process(spec.nodes, theme=theme, top=top)
    elif kind == "phased_process":
        elements, content_h = _layout_phased_process(spec.nodes, theme=theme, top=top)
    elif kind == "converging_arrows":
        elements, canvas_w, content_h = _layout_converging_arrows(spec.nodes, theme=theme, top=top)
    elif kind == "sequence_diagram":
        elements, canvas_w, content_h = _layout_sequence_diagram(spec.nodes, spec.edges, theme=theme, top=top)
    else:  # smart_art: an icon-badge list, an icon grid, or icon stems (see
        # `_smart_art_style`'s own docstring for the diagram-variety fix
        # choosing between them) - falls back to a numbered badge for any
        # node whose own `icon` is blank/unrecognised, no connecting
        # arrows - a real "SmartArt list" look instead of a plain numbered
        # stack, see _layout_vertical's own docstring.
        smart_art_style = _smart_art_style(
            spec.title + "|" + "|".join(n.label for n in spec.nodes),
            node_count=len(spec.nodes),
            override=spec.style_override,
        )
        if smart_art_style == "grid":
            elements, content_h = _layout_icon_grid(spec.nodes, theme=theme, top=top)
        elif smart_art_style == "stems":
            elements, content_h = _layout_smart_art_stems(spec.nodes, theme=theme, top=top)
        elif smart_art_style == "circles":
            elements, content_h = _layout_smart_art_circles(spec.nodes, theme=theme, top=top)
        elif smart_art_style == "cluster":
            elements, content_h = _layout_smart_art_cluster(spec.nodes, theme=theme, top=top)
        elif smart_art_style == "pipes":
            elements, content_h = _layout_smart_art_pipes(spec.nodes, theme=theme, top=top)
        elif smart_art_style == "wheel":
            elements, content_h = _layout_smart_art_wheel(spec.nodes, theme=theme, top=top)
        elif smart_art_style == "target":
            elements, content_h = _layout_smart_art_target(spec.nodes, theme=theme, top=top)
        elif smart_art_style == "pinwheel":
            elements, content_h = _layout_smart_art_pinwheel(spec.nodes, theme=theme, top=top)
        elif smart_art_style == "arrow_wheel":
            elements, content_h = _layout_smart_art_arrow_wheel(spec.nodes, theme=theme, top=top)
        elif smart_art_style == "segment_wheel":
            elements, content_h = _layout_smart_art_segment_wheel(spec.nodes, theme=theme, top=top)
        elif smart_art_style == "fan_wheel":
            elements, content_h = _layout_smart_art_fan_wheel(spec.nodes, theme=theme, top=top)
        else:
            elements, content_h = _layout_vertical(
                spec.nodes, spec.edges, theme=theme, connected=False, top=top, icon_badge=True,
            )

    if has_title:
        # Built here, now that `canvas_w` is final (see the big comment at
        # this title's own `title_lines`/`bar_h` computation above for why) -
        # centred on and spanning the ACTUAL canvas, whatever width the
        # dispatch above settled on, not the default CANVAS_WIDTH this
        # function started with.
        bar_w = canvas_w - 2 * MARGIN
        title_text_svg, _ = _text(
            canvas_w / 2,
            title_top + bar_pad + title_font_size,
            title_lines,
            font_size=title_font_size,
            weight=700,
            color="#ffffff",
            font_family=theme.font_family,
        )
        title_svg = (
            f'<rect x="{MARGIN:.1f}" y="{title_top:.1f}" width="{bar_w:.1f}" height="{bar_h:.1f}" rx="12" '
            f'fill="{theme.accent_color}" filter="url(#{_SHADOW_FILTER_ID})"/>'
            f"{_sheen_overlay_rect(MARGIN, title_top, bar_w, bar_h, 12)}"
            f"{title_text_svg}"
        )

    canvas_h = max(top + content_h + MARGIN, top + MARGIN)

    # Hover/focus feedback only takes effect where the caller inlines this SVG
    # into the page DOM (not when it's referenced via `<img src>`) - the
    # frontend does that for diagrams specifically, see ImageBlock.tsx.
    # A subtle, consistent drop shadow on every shape (every kind's own
    # nodes already share this one "diagram-box" class, so one rule here
    # lifts the whole library's visual quality at once rather than
    # threading a shadow through ~20 separate _draw_*/_layout_* functions
    # individually) - small blur, low opacity, the same restrained amount
    # of depth real presentation-software SmartArt themes use; never so
    # heavy it reads as a cartoon bevel or risks clipping at the canvas
    # edge (MARGIN=40 comfortably clears a 1-2px offset, 3px blur shadow).
    # Decorative, non-"diagram-box" elements (lane background bands, the
    # page background rect) are deliberately unaffected - a shadow on a
    # flat full-height background band would look wrong, not polished.
    style = (
        "<style>.diagram-node{cursor:pointer}"
        ".diagram-node .diagram-box{transition:stroke .15s ease,fill .15s ease;"
        "filter:drop-shadow(0 1px 2px rgba(15,23,42,.14))}"
        ".diagram-node:hover .diagram-box,.diagram-node:focus .diagram-box{"
        f"stroke:{theme.accent_color};stroke-width:2.5;fill:{theme.accent_soft}}}"
        ".diagram-node:focus{outline:none}</style>"
    )
    doc_title = f"<title>{escape(spec.title.strip() or 'Diagram')}</title>"

    body = "".join(elements)
    # Every layout function in this module emits a fixed, literal marker id
    # ("diagram-arrow", "schematic-relationship-arrow") - harmless for one
    # SVG in isolation, but SVG/HTML ids must be unique within a DOCUMENT,
    # and the frontend inlines potentially many diagram SVGs into the SAME
    # page DOM (see app/render... consumed by frontend/src/components/blocks/
    # ImageBlock.tsx's `dangerouslySetInnerHTML`, one per diagram block on a
    # page). A real, confirmed bug: two diagrams on one page both define
    # id="diagram-arrow", so every marker-end="url(#diagram-arrow)"
    # reference becomes ambiguous once inlined together - a duplicate id is
    # undefined behaviour per spec, and a real browser can silently fail to
    # resolve it, rendering a line with no arrowhead at all, which reads as
    # "not connected to its target" even though the line's own endpoints are
    # mathematically correct. Suffixing every marker id (both the
    # `<marker id="...">` definition and every reference to it) with a
    # random, per-render-call-unique tag closes this for every layout
    # function at once, at the one chokepoint every one of them already
    # funnels through, without threading an id parameter through ~20 call
    # sites individually.
    unique = uuid.uuid4().hex[:8]
    body = body.replace("diagram-arrow", f"diagram-arrow-{unique}")
    body = body.replace("schematic-relationship-arrow", f"schematic-relationship-arrow-{unique}")
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {canvas_w:.0f} {canvas_h:.0f}" '
        f'width="{canvas_w:.0f}" height="{canvas_h:.0f}" role="img">'
        f"{doc_title}{style}{_soft_shadow_filter()}"
        f'<rect x="0" y="0" width="{canvas_w:.0f}" height="{canvas_h:.0f}" fill="{theme.page_background}"/>'
        f"{title_svg}{body}</svg>"
    )
    return svg.encode("utf-8"), int(round(canvas_w)), int(round(canvas_h))


# How far render_diagram_svg_fitting is willing to compact a flow_chart's
# vertical spine gap, and in how many steps - stops well short of the
# spine gap vanishing entirely (0.4 still leaves a real, visible 20px gap
# at the 50px base), so consecutive steps never look like they're touching.
_FITTING_GAP_SCALES = (1.0, 0.85, 0.7, 0.55, 0.4)


def render_diagram_svg_fitting(
    spec: DiagramSpec, theme: TemplateTheme, *, max_height: float | None
) -> tuple[bytes, int, int]:
    """Like render_diagram_svg, but when the normal render is taller than
    `max_height`, retries with a tighter gap_scale (see _layout_flow_chart's
    own comment on it) until it fits or the compaction floor is reached -
    never touching box sizes or font sizes, so node/edge text is exactly as
    legible as the normal, uncompacted render.

    This is the actual fix for a real, measured bug: a flow_chart diagram
    only a little too tall for the page slot it needed to share with its
    own lead-in text used to always force that ENTIRE slot's page to move
    whole to a fresh page - discarding the ORIGINAL page's own leftover
    space (confirmed via a real generated course, up to 750px/78% of a
    page) - even though the diagram's content didn't actually need that
    much room, just more of it packed a little closer together.

    `max_height=None`, or a kind other than flow_chart/process/cycle (the
    only kinds gap_scale affects - all three now share _layout_ring_process,
    see its own dispatch in render_diagram_svg), is just render_diagram_svg's
    normal, full-size output - this function never makes anything WORSE
    than that baseline. Returns the best-fitting attempt even when nothing
    fits `max_height` - the caller
    (app.course.document.diagram_compaction) decides whether that's still
    worth using over the uncompacted version.
    """
    svg, width, height = render_diagram_svg(spec, theme)
    if (
        max_height is None
        or height <= max_height
        or spec.normalised_kind() not in ("flow_chart", "process", "cycle")
    ):
        return svg, width, height

    best = (svg, width, height)
    for scale in _FITTING_GAP_SCALES[1:]:
        svg, width, height = render_diagram_svg(spec, theme, gap_scale=scale)
        best = (svg, width, height)
        if height <= max_height:
            break
    return best
