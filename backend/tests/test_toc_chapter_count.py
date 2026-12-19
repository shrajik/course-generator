"""User-steerable TOC chapter count, plus a standing instruction that every
generated/improved table of contents must read as one connected learning
progression, not a list of disconnected chapters.
"""

from __future__ import annotations

import pytest

from app.agents.prompts import TOC_SYSTEM, toc_user
from app.course.templates.registry import load_template
from app.schemas.course import ImproveTocRequest, TocItem


# --- toc_user / TOC_SYSTEM: pure prompt-text unit tests ----------------------


def test_no_chapter_count_preference_adds_no_target_line():
    request = ImproveTocRequest(course_title="X", toc=[TocItem(title="A")], template="technical")
    prompt = toc_user(request, load_template("technical"))
    assert "TARGET CHAPTER COUNT" not in prompt


def test_a_chapter_count_preference_is_passed_through_to_the_prompt():
    request = ImproveTocRequest(
        course_title="X", toc=[], template="technical", chapter_count=3
    )
    prompt = toc_user(request, load_template("technical"))
    assert "TARGET CHAPTER COUNT" in prompt
    assert "exactly 3 chapters" in prompt


def test_toc_system_always_demands_connectivity_between_chapters():
    """Even with no chapter-count preference at all, the improve/draft prompt
    must still forbid a TOC made of disconnected, unrelated chapters."""
    assert "connect logically" in TOC_SYSTEM
    assert "disconnected" in TOC_SYSTEM


def test_chapter_count_is_rejected_outside_the_sane_range():
    with pytest.raises(ValueError):
        ImproveTocRequest(course_title="X", toc=[], template="technical", chapter_count=0)
    with pytest.raises(ValueError):
        ImproveTocRequest(course_title="X", toc=[], template="technical", chapter_count=41)


# --- end-to-end through the (mock) AI client ----------------------------------


async def test_improve_toc_honours_an_exact_chapter_count_from_scratch(service):
    """toc=[] is exactly what the Create Course form sends for the very first
    draft - the mock AI client must actually come back with the requested
    count, proving the preference reaches the AI call, not just the prompt."""
    response = await service.improve_toc(
        ImproveTocRequest(course_title="Intro to Networking", toc=[], template="technical", chapter_count=3)
    )
    assert len(response.suggested_toc) == 3


async def test_improve_toc_honours_an_exact_chapter_count_when_trimming_an_existing_toc(service):
    response = await service.improve_toc(
        ImproveTocRequest(
            course_title="Intro to Networking",
            toc=[TocItem(title=f"Chapter {n}") for n in range(1, 8)],
            template="technical",
            chapter_count=4,
        )
    )
    assert len(response.suggested_toc) == 4
