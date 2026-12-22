"""Two real, confirmed defects found by direct inspection of a shipped,
genuinely AI-generated course's own admin/client review comments:

1. The same core definitions ("identity", "policy", "role", "resource")
   and near-identical access-flow diagrams were independently re-written
   and re-drawn across several different sections of the SAME chapter - a
   reviewer listed specific page clusters where this happened and called
   it the single biggest defect in the whole chapter.
2. The course's own "what you will be able to do" outcomes bullet used
   "MFA" with no expansion anywhere before it, even though the chapter
   body later correctly wrote "multi-factor authentication (MFA)" on
   first use there.

Both prompts are pure, static strings, so these are substring checks
against the actual shipped instructions - the same pattern already used
by test_toc_chapter_count.py and test_source_grounding_guidance.py for
this codebase's other AI-judgment-only fixes.
"""

from __future__ import annotations

from app.agents.prompts import GLOBAL_RULES, WRITER_SYSTEM


def _normalised(text: str) -> str:
    return " ".join(text.lower().split())


def test_writer_system_forbids_redefining_or_rediagramming_across_its_own_sections():
    lowered = _normalised(WRITER_SYSTEM)
    assert "written once" in lowered
    assert "never re-explains or re-diagrams it" in lowered or "never re-explain or re-diagram" in lowered


def test_global_rules_require_expanding_an_abbreviation_before_its_first_bare_use():
    lowered = _normalised(GLOBAL_RULES)
    assert "abbreviation or acronym" in lowered
    assert "multi-factor authentication (mfa)" in lowered
    assert "outcomes or objectives bullet" in lowered


def test_global_rules_abbreviation_instruction_is_inherited_by_the_writer():
    """GLOBAL_RULES is interpolated into WRITER_SYSTEM - confirms the
    abbreviation rule actually reaches the chapter writer, not just the
    planner/TOC stage that owns the outcomes bullet."""
    assert "abbreviation or acronym" in _normalised(WRITER_SYSTEM)
