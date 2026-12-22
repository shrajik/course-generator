"""`app.agents.prompts.source_grounding_guidance` - a real, confirmed defect
found by direct inspection of a stored, genuinely AI-generated course with
no uploaded sources: sentences like "...aligns with the approved
best-practice access flow in." and "...as recommended in." - a dangling,
incomplete citation-style clause the model wrote out of habit, with no real
source for a course that has none, to actually point at. The sourced branch
already told the model how to cite a real passage; the no-sources branch
told it nothing at all, leaving the citing HABIT in place with nothing to
attach it to.
"""

from __future__ import annotations

from app.agents.prompts import source_grounding_guidance
from app.schemas.course import CourseInput, TocItem


def _course_input(**overrides) -> CourseInput:
    fields = {
        "course_title": "Cloud Security & IAM",
        "toc": [TocItem(title="Intro")],
        "target_audience": "Beginners",
        "template": "technical",
    }
    fields.update(overrides)
    return CourseInput(**fields)


def test_a_course_with_no_uploaded_sources_is_told_never_to_imply_a_citation():
    guidance = source_grounding_guidance(_course_input(source_ids=[]))
    assert guidance
    assert "as recommended in" in guidance
    assert "no uploaded source material" in guidance.lower()


def test_a_course_with_uploaded_sources_keeps_its_own_existing_citation_instructions():
    guidance = source_grounding_guidance(_course_input(source_ids=["src-1"]))
    assert "UPLOADED SOURCE MATERIAL" in guidance
    assert "as recommended in" not in guidance
