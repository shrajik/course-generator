"""See app.render.section_icons's own module docstring for the production
root cause this closes (ThermoDynamics/doc_a2f5625a7fd9): every observed
image-generation failure in that course was a generic pedagogical section
opener (Quiz/Summary/Best Practices/Common Mistakes/Exercise), which this
module replaces with a deterministic, zero-AI-call SVG glyph."""

from __future__ import annotations

import re

from app.render.section_icons import (
    _SECTION_ICON_KEYS,
    _SECTION_ICON_PATTERNS,
    match_generic_section_icon,
    match_generic_section_icon_by_key,
    render_section_icon_svg,
)
from app.schemas.template import TemplateTheme


def test_section_key_matches_regardless_of_how_the_heading_is_phrased():
    """Root-cause fix for a real, confirmed bug: a generic section's own
    heading can be paraphrased in ways `match_generic_section_icon`'s text
    patterns don't catch ("Warning: Common setup errors and fixes", "Traps
    to avoid" - both real, confirmed headings for the exact same
    `common_mistakes` template section) - that block then fell through to
    the full AI-illustration path and failed QA the same way every other
    generic-icon case already does (see this module's own docstring).
    `section_key` (from the TEMPLATE's own structured section, independent
    of heading phrasing) must still resolve the right icon kind."""
    cases = {
        "common_mistakes": "common_mistakes",
        "best_practices": "best_practices",
        "pro_tips": "best_practices",  # non_technical_v1.json's own key
        "learning_objectives": "learning_objectives",
        "challenge": "challenge",
        "exercise": "exercise",
        "quiz": "quiz",
        "summary": "summary",
        "QUIZ": "quiz",  # case-insensitive
    }
    for section_key, expected_kind in cases.items():
        assert match_generic_section_icon_by_key(section_key) == expected_kind, section_key


def test_section_key_is_none_or_unrecognised_resolves_to_none():
    assert match_generic_section_icon_by_key(None) is None
    assert match_generic_section_icon_by_key("") is None
    assert match_generic_section_icon_by_key("how_it_works") is None
    assert match_generic_section_icon_by_key("core_concept") is None


def test_every_section_icon_key_has_a_renderable_kind():
    theme = TemplateTheme()
    for kind in set(_SECTION_ICON_KEYS.values()):
        svg = render_section_icon_svg(kind, theme)
        assert svg.startswith(b"<svg")


def test_known_generic_pedagogical_sections_match_their_icon_kind():
    cases = {
        "Quiz": "quiz",
        "Summary": "summary",
        "Common Mistakes": "common_mistakes",
        "Best Practices": "best_practices",
        "Pro Tips": "best_practices",  # non_technical_v1.json's own label for the same idea
        "Learning Objectives": "learning_objectives",
        "Challenge": "challenge",
        "Exercise": "exercise",
        # A per-item custom suffix (a real, confirmed pattern this course
        # generator produces) must still match its generic icon kind.
        "Exercise: Interpolation and Dimensional Check": "exercise",
        "Challenge: EOS Fit and Sensitivity": "challenge",
        "QUIZ": "quiz",  # case-insensitive
    }
    for section_title, expected_kind in cases.items():
        assert match_generic_section_icon(section_title) == expected_kind, section_title


def test_subject_specific_sections_never_match_a_generic_icon():
    """A course's actual subject matter must keep going through the
    ordinary AI illustration path - this module only ever intercepts the
    fixed, subject-agnostic set above."""
    for section_title in (
        "",
        "Core Concepts",
        "Technical Example: Turbine, Compressor, and Heat Exchanger",
        "Second Law, Entropy, and Practical Consequences",
        "Visual Explanation",
        "How It Works",
    ):
        assert match_generic_section_icon(section_title) is None, section_title


def test_every_pattern_key_renders_without_raising():
    theme = TemplateTheme()
    for kind in _SECTION_ICON_PATTERNS:
        svg = render_section_icon_svg(kind, theme)
        assert svg.startswith(b"<svg")
        assert b"</svg>" in svg
        # The theme's own accent colour must actually be used, not a fixed
        # hardcoded palette - otherwise every course's icons would look
        # identical regardless of its template theme.
        assert theme.accent_color.encode("utf-8") in svg


def test_rendered_icon_is_well_formed_xml():
    """A malformed SVG (unescaped `&`/`<` in an attribute, mismatched tags)
    would fail to embed in the PDF export - these icons use no user-
    supplied text at all, but this still catches a hand-authoring slip in
    any of the per-kind path/shape markup."""
    import xml.etree.ElementTree as ET

    theme = TemplateTheme()
    for kind in _SECTION_ICON_PATTERNS:
        ET.fromstring(render_section_icon_svg(kind, theme))


def test_icon_is_the_exact_fixed_section_intro_display_size():
    theme = TemplateTheme()
    svg = render_section_icon_svg("quiz", theme).decode("utf-8")
    assert re.search(r'width="400"', svg)
    assert re.search(r'height="300"', svg)


def test_an_unrecognised_kind_still_renders_something_rather_than_raising():
    """Defensive only - every real caller first checks
    `match_generic_section_icon` returned non-None, so this path is
    unreachable in practice, but the function stays total."""
    svg = render_section_icon_svg("not_a_real_kind", TemplateTheme())
    assert svg.startswith(b"<svg")
