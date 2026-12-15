"""Inline rich-text formatting markup: `<b>`, `<i>`, `<u>`, `<s>`, `<sup>`,
`<sub>`, `<color c="#hex">`, `<hl c="#hex">`, `<size pt="N">`, `<font
name="...">` - a closed, nestable tag set stored directly inside the same
plain-text `content` string fields every other marker in this codebase
already lives in (`<jargon term="...">`, `[G2.5]` citation markers, LaTeX
math delimiters - see `app/render/html_renderer.py`'s own `_JARGON_TAG`/
`_CITATION_MARKER`). The frontend's `lib/content/richtext.ts` is the exact
TypeScript mirror of the parser below, used by the editor's rich-text
toolbar (`EditableText.tsx`) to read back and re-render this same markup
while editing.

Unlike `<jargon>` (removed entirely at the PDF/export render boundary - a
static export has no "tap for definition" affordance to resolve it into),
this markup is meant to survive every surface: the live editor, the PDF
export and the PPTX export all need to show the SAME bold/italic/color/
size/font formatting, so this module renders it into real HTML
(`richtext_to_html`) rather than stripping it, and `app/services/
pptx_service.py` has a sibling function building the equivalent python-pptx
run-level formatting from the same parsed tree.

Deliberately NOT self-nesting ambiguous HTML (`<b>` is never emitted
raw into a dict key named e.g. "columns" without going through this
module first) and never a user-supplied arbitrary tag/attribute: every
attribute value (`c`, `pt`, `name`) is validated by a narrow allow-pattern
before being placed inside a generated `style="..."` attribute, so a
malformed or hostile value can at worst be silently dropped - it can never
break out of the attribute or inject unrelated CSS/HTML, the same "tolerant,
never leaks a stray marker and never raises" contract `strip_jargon`/
`parse_jargon` already keep.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Union

from markupsafe import Markup, escape

# The closed tag vocabulary. Order matters for `_TAG_NAME_RE` only in that
# longer names must not be prefix-ambiguous with shorter ones - none here
# are (b/i/u/s/sup/sub/color/hl/size/font are all mutually distinct even as
# prefixes), so plain alternation is safe.
RICHTEXT_TAGS = frozenset({"b", "i", "u", "s", "sup", "sub", "color", "hl", "size", "font"})

# The trailing `\b` is required, not decorative: without it, a single-
# letter alternative like "s" or "b" would happily match as a PREFIX of an
# unrelated tag name ("script", "body") since the alternation itself has no
# way to prefer the longer, correct alternative over a short false match -
# a real, confirmed bug this exact regex hit while writing its own test
# suite (`<script>alert(1)</script>` parsed as an open/close pair of the
# "s" strikethrough tag with bogus "cript" attributes, silently swallowing
# a real XSS payload's escaping instead of leaving it as plain text for
# `_node_to_html` to HTML-escape). `\b` requires a non-word character (or
# string end) right after the matched name, which "script"/"body" never
# have at that position, so they correctly fall through to plain text.
_TAG_NAME_RE = r"(?:b|i|u|s|sup|sub|color|hl|size|font)\b"

# Attribute-aware rather than `[^>]*`, mirroring `_JARGON_TAG`'s own
# reasoning in html_renderer.py: an attribute value could in principle
# contain ">" inside quotes.
_ATTRS = r"""(?:[^>"']|"[^"]*"|'[^']*')*"""

# Matches both an opening tag (`<b>`, `<color c="#ff0000">`) and a closing
# tag (`</b>`) in one pass - `close` is non-None only for the latter.
_TOKEN = re.compile(
    rf"""<(?P<close>/)?\s*(?P<tag>{_TAG_NAME_RE})(?P<attrs>{_ATTRS})>""",
    re.IGNORECASE,
)

_ATTR_C = re.compile(r"""\bc\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_ATTR_PT = re.compile(r"""\bpt\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_ATTR_NAME = re.compile(r"""\bname\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)

# Any recognised tag at all (open or close) - used by `strip_richtext` for
# plain-text contexts (search indexing, text previews) that want the
# visible text with none of the formatting markup in it.
_ANY_TAG = re.compile(
    rf"""</?\s*{_TAG_NAME_RE}\b{_ATTRS}>""",
    re.IGNORECASE,
)


@dataclass
class RichRun:
    """One formatted span - `tag` is one of `RICHTEXT_TAGS`, `attr` is its
    (already-extracted, not yet validated) attribute value for color/size/
    font tags and "" for the simple on/off tags (b/i/u/s/sup/sub)."""

    tag: str
    attr: str = ""
    children: list["RichNode"] = field(default_factory=list)


RichNode = Union[str, RichRun]


def _extract_attr(tag: str, attrs: str) -> str:
    if tag in ("color", "hl"):
        match = _ATTR_C.search(attrs)
    elif tag == "size":
        match = _ATTR_PT.search(attrs)
    elif tag == "font":
        match = _ATTR_NAME.search(attrs)
    else:
        return ""
    if not match:
        return ""
    return (match.group(1) or match.group(2) or "").strip()


def _push_text(children: list[RichNode], raw: str) -> None:
    if not raw:
        return
    if children and isinstance(children[-1], str):
        children[-1] += raw
        return
    children.append(raw)


def parse_richtext(text: Any) -> list[RichNode]:
    """Parses `text` into a tree of plain-text runs and nested `RichRun`
    spans. Tolerant by design, same contract as every other marker parser
    in this codebase: a stray/mismatched closing tag is simply absorbed
    (closing every span opened after the matching one, in case the source
    is a degenerate non-well-formed string) rather than raising or leaking
    a bare tag into the visible text; an unclosed trailing span is
    implicitly closed at the end of the string."""
    source = text if isinstance(text, str) else ("" if text is None else str(text))
    root: list[RichNode] = []
    # Each stack frame is (tag_name, its own children list); the root frame
    # uses "" as a tag name no real tag can ever match.
    stack: list[tuple[str, list[RichNode]]] = [("", root)]
    cursor = 0
    for match in _TOKEN.finditer(source):
        if match.start() > cursor:
            _push_text(stack[-1][1], source[cursor : match.start()])
        tag = match.group("tag").lower()
        if match.group("close"):
            for depth in range(len(stack) - 1, 0, -1):
                if stack[depth][0] == tag:
                    del stack[depth:]
                    break
            # No matching open tag on the stack at all: a stray close tag,
            # silently dropped (never shown, never raises).
        else:
            attr_value = _extract_attr(tag, match.group("attrs") or "")
            node = RichRun(tag=tag, attr=attr_value)
            stack[-1][1].append(node)
            stack.append((tag, node.children))
        cursor = match.end()
    if cursor < len(source):
        _push_text(stack[-1][1], source[cursor:])
    return root


def strip_richtext(value: Any) -> Any:
    """Removes every richtext tag, keeping the text it wrapped - for a
    plain-text context (search indexing, `Block.text_preview`, an AI
    prompt that wants the raw words only) that has no use for the
    formatting markup. Recurses through lists/dicts exactly like
    `strip_jargon`/`strip_citation_markers`, so it is a safe drop-in
    anywhere those are already called."""
    if isinstance(value, str):
        return _ANY_TAG.sub("", value)
    if isinstance(value, list):
        return [strip_richtext(item) for item in value]
    if isinstance(value, dict):
        return {key: strip_richtext(item) for key, item in value.items()}
    return value


def has_richtext(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return _ANY_TAG.search(value) is not None


# --- HTML rendering (PDF/course-player export boundary) ---------------------

_SIMPLE_HTML_TAG = {"b": "strong", "i": "em", "u": "u", "s": "s", "sup": "sup", "sub": "sub"}

# A hex triplet/quad (#rgb, #rrggbb, #rrggbbaa) or a short, safe CSS
# keyword-style colour name - deliberately narrow: this value is about to be
# placed inside a generated `style="..."` attribute, so anything that
# doesn't match is dropped rather than risk breaking out of the attribute.
_SAFE_COLOR = re.compile(r"^#[0-9a-fA-F]{3,8}$|^[a-zA-Z][a-zA-Z0-9]{1,30}$")
_SAFE_FONT_NAME = re.compile(r"^[A-Za-z0-9 _.,'-]{1,60}$")


def _safe_color(value: str) -> str:
    value = value.strip()
    return value if _SAFE_COLOR.match(value) else ""


def _safe_pt(value: str) -> str:
    value = value.strip()
    try:
        size = float(value)
    except ValueError:
        return ""
    if not (1.0 <= size <= 400.0):
        return ""
    # An integer-looking size prints without a trailing ".0", matching what
    # a user who typed "14" in the editor's font-size box would expect.
    return str(int(size)) if size.is_integer() else f"{size:g}"


def _safe_font_name(value: str) -> str:
    value = value.strip()
    return value if _SAFE_FONT_NAME.match(value) else ""


def _node_to_html(node: RichNode) -> str:
    if isinstance(node, str):
        return str(escape(node))
    inner = "".join(_node_to_html(child) for child in node.children)
    simple = _SIMPLE_HTML_TAG.get(node.tag)
    if simple:
        return f"<{simple}>{inner}</{simple}>"
    if node.tag == "color":
        color = _safe_color(node.attr)
        return f'<span style="color:{color}">{inner}</span>' if color else inner
    if node.tag == "hl":
        color = _safe_color(node.attr)
        return f'<span style="background:{color}">{inner}</span>' if color else inner
    if node.tag == "size":
        pt = _safe_pt(node.attr)
        return f'<span style="font-size:{pt}pt">{inner}</span>' if pt else inner
    if node.tag == "font":
        name = _safe_font_name(node.attr)
        return f'<span style="font-family:&quot;{escape(name)}&quot;">{inner}</span>' if name else inner
    return inner  # an unrecognised tag (shouldn't happen - the parser only ever builds known tags)


def richtext_to_html(value: Any) -> Any:
    """Renders richtext markup into real HTML (`Markup`, so Jinja's
    autoescape doesn't re-escape it - same mechanism `_linkify` in
    html_renderer.py already uses). Every leaf text run is escaped by this
    function itself first, so the result is always safe to place directly
    in a template, present or absent any richtext tags. Recurses through
    lists/dicts exactly like `strip_jargon`, so a caller can run it over an
    entire `Block.content` dict in one call."""
    if isinstance(value, str):
        return Markup("".join(_node_to_html(node) for node in parse_richtext(value)))
    if isinstance(value, list):
        return [richtext_to_html(item) for item in value]
    if isinstance(value, dict):
        return {key: richtext_to_html(item) for key, item in value.items()}
    return value
