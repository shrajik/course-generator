"""Inline richtext markup: parsing, HTML rendering, and its wiring into the
PDF export render boundary (app.render.html_renderer)."""

from __future__ import annotations

from app.render.html_renderer import render_document_html
from app.render.richtext import (
    RichRun,
    has_richtext,
    parse_richtext,
    richtext_to_html,
    strip_richtext,
)
from app.course.templates.registry import load_template
from app.schemas.blocks import BlockType
from app.schemas.document import Block, CourseDocument, Page


# --- parse_richtext -----------------------------------------------------


def test_parses_a_simple_tag_into_a_run():
    nodes = parse_richtext("plain <b>bold</b> text")
    assert nodes[0] == "plain "
    assert isinstance(nodes[1], RichRun)
    assert nodes[1].tag == "b"
    assert nodes[1].children == ["bold"]
    assert nodes[2] == " text"


def test_tags_nest_correctly():
    nodes = parse_richtext("<b>bold <i>and italic</i></b>")
    outer = nodes[0]
    assert isinstance(outer, RichRun) and outer.tag == "b"
    assert outer.children[0] == "bold "
    inner = outer.children[1]
    assert isinstance(inner, RichRun) and inner.tag == "i"
    assert inner.children == ["and italic"]


def test_extracts_color_size_and_font_attributes():
    nodes = parse_richtext('<color c="#ff0000">red</color><size pt="18">big</size><font name="Georgia">g</font>')
    assert nodes[0].tag == "color" and nodes[0].attr == "#ff0000"
    assert nodes[1].tag == "size" and nodes[1].attr == "18"
    assert nodes[2].tag == "font" and nodes[2].attr == "Georgia"


def test_a_tag_name_that_is_a_prefix_of_an_unrelated_word_is_not_matched():
    """Real, confirmed bug this exact parser hit while writing this suite:
    `<script>`/`</script>` were parsed as the single-letter "s" tag with
    bogus "cript" attributes, since the tag-name alternation had no word
    boundary - silently swallowing an XSS payload's own `<`/`>` instead of
    leaving them as plain text for `richtext_to_html` to escape."""
    nodes = parse_richtext("<script>alert(1)</script>")
    assert nodes == ["<script>alert(1)</script>"]


def test_a_stray_unmatched_closing_tag_is_dropped_not_raised():
    nodes = parse_richtext("plain </b> text")
    assert nodes == ["plain  text"]


def test_an_unclosed_trailing_tag_is_implicitly_closed():
    nodes = parse_richtext("<b>bold")
    assert len(nodes) == 1
    assert isinstance(nodes[0], RichRun) and nodes[0].children == ["bold"]


def test_an_unrecognised_attribute_name_yields_an_empty_attr():
    nodes = parse_richtext('<color foo="bar">x</color>')
    assert nodes[0].attr == ""


# --- strip_richtext / has_richtext --------------------------------------


def test_strip_richtext_keeps_the_visible_text_only():
    assert strip_richtext("<b>bold</b> and <i>italic</i>") == "bold and italic"


def test_strip_richtext_recurses_into_lists_and_dicts():
    value = {"a": ["<b>x</b>", "y"], "b": "<i>z</i>"}
    assert strip_richtext(value) == {"a": ["x", "y"], "b": "z"}


def test_has_richtext_detects_a_tag_and_ignores_plain_text():
    assert has_richtext("<u>underlined</u>") is True
    assert has_richtext("no markup here") is False


# --- richtext_to_html -----------------------------------------------------


def test_renders_simple_tags_to_their_html_equivalents():
    html = str(richtext_to_html("<b>b</b><i>i</i><u>u</u><s>s</s><sup>p</sup><sub>q</sub>"))
    assert html == "<strong>b</strong><em>i</em><u>u</u><s>s</s><sup>p</sup><sub>q</sub>"


def test_renders_a_valid_color_as_an_inline_style():
    html = str(richtext_to_html('<color c="#ff0000">red</color>'))
    assert html == '<span style="color:#ff0000">red</span>'


def test_an_invalid_color_value_is_dropped_but_the_text_survives():
    html = str(richtext_to_html('<color c="javascript:alert(1)">x</color>'))
    assert html == "x"


def test_renders_a_valid_font_size_as_points():
    html = str(richtext_to_html('<size pt="18">big</size>'))
    assert html == '<span style="font-size:18pt">big</span>'


def test_an_out_of_range_font_size_is_dropped_but_the_text_survives():
    html = str(richtext_to_html('<size pt="99999">x</size>'))
    assert html == "x"


def test_a_malformed_font_name_cannot_break_out_of_the_style_attribute():
    html = str(richtext_to_html('<font name="Arial&quot; onmouseover=alert(1) x=&quot;">x</font>'))
    assert "onmouseover" not in html


def test_plain_text_with_no_markup_is_still_escaped():
    html = str(richtext_to_html("<not-a-real-tag>"))
    assert html == "&lt;not-a-real-tag&gt;"


def test_nested_tags_render_as_nested_html():
    html = str(richtext_to_html("<b>bold <i>and italic</i></b>"))
    assert html == "<strong>bold <em>and italic</em></strong>"


def test_recurses_into_lists_and_dicts_like_strip_jargon():
    value = {"a": ["<b>x</b>"], "b": "plain"}
    rendered = richtext_to_html(value)
    assert str(rendered["a"][0]) == "<strong>x</strong>"
    assert str(rendered["b"]) == "plain"


# --- wiring into the PDF export render boundary --------------------------


def test_bold_markup_in_a_paragraph_survives_the_pdf_export():
    block = Block(type=BlockType.PARAGRAPH, content={"text": "plain <b>bold</b> text"})
    document = CourseDocument(
        document_id="d_rt1",
        course_id="c",
        course_title="T",
        template_id="technical_v1",
        pages=[Page(blocks=[block])],
    )
    html = render_document_html(document, load_template("technical_v1"))
    assert "<strong>bold</strong>" in html


def test_a_script_tag_in_a_paragraph_is_still_escaped_not_swallowed():
    """The exact regression this module's own test suite caught during
    development - must never silently regress back."""
    block = Block(type=BlockType.PARAGRAPH, content={"text": "<script>alert(1)</script>"})
    document = CourseDocument(
        document_id="d_rt2",
        course_id="c",
        course_title="T",
        template_id="technical_v1",
        pages=[Page(blocks=[block])],
    )
    html = render_document_html(document, load_template("technical_v1"))
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html
