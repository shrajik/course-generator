"""Wiring tests: app.services.plagiarism_qa actually reaches
ReviewerAgent.review_chapter's return value and, from there,
app.services.quality_framework's approval gate - mirroring
test_reviewer_failure.py's own "construct a real ReviewerAgent with a stub
AI client" pattern. All offline - no live AI/network calls.
"""

from __future__ import annotations

from app.agents.prompts import ContinuityContext
from app.agents.reviewer import ReviewerAgent
from app.course.templates.registry import load_template
from app.schemas.blocks import BlockType
from app.schemas.blueprint import BlueprintChapter, CourseBlueprint
from app.schemas.course import CourseInput
from app.schemas.document import Block
from app.schemas.draft import GeneratedChapter
from app.schemas.research import ChapterResearch
from app.schemas.review import ChapterReview
from app.schemas.source import SourceExcerpt
from app.services.openai_service import ResearchResult
from app.services.plagiarism_qa import PlagiarismWebCheckResult, PlagiarismWebMatch
from app.services.quality_framework import build_course_quality_report

_LIFTED_TEXT = (
    "The mitochondria is the powerhouse of the cell and converts nutrients "
    "into usable chemical energy through a process called cellular respiration."
)


def _fixtures():
    template = load_template("technical_v1")
    blueprint = CourseBlueprint(course_title="T", audience="eng", template_id="technical_v1")
    chapter = BlueprintChapter(id="chapter_1", title="T", order=1)
    course_input = CourseInput(
        course_title="T", toc=[{"title": "T"}], target_audience="eng", template="technical"
    )
    return template, blueprint, chapter, course_input


def _heading(text: str) -> Block:
    return Block(type=BlockType.HEADING, content={"text": text, "level": 2})


def _paragraph(text: str) -> Block:
    return Block(type=BlockType.PARAGRAPH, content={"text": text})


def _blocking_findings(structural_findings):
    chapter = GeneratedChapter(
        chapter_id="chapter_1", chapter_number=1, title="T", structural_findings=structural_findings
    )
    reloaded = GeneratedChapter.model_validate(chapter.model_dump(mode="json"))
    report = build_course_quality_report(course_id="c1", chapters=[reloaded], document=None)
    return report.approval_blocking_findings


class _CleanAI:
    """No web match ever found (default PlagiarismWebCheckResult) - isolates
    layer 1 (source overlap) in the tests that only want that signal."""

    is_mock = True

    async def structured(self, **kwargs):
        if kwargs.get("schema") is PlagiarismWebCheckResult:
            return PlagiarismWebCheckResult()
        return ChapterReview(approved=True)

    async def research(self, **kwargs):
        return ResearchResult(text="no match found", citations=[])


async def test_a_block_copying_the_uploaded_source_blocks_approval():
    template, blueprint, chapter, course_input = _fixtures()
    research = ChapterResearch(
        chapter_id="chapter_1",
        source_excerpts=[
            SourceExcerpt(ref="S1.1", source_id="s1", filename="handbook.pdf", text=_LIFTED_TEXT)
        ],
    )
    blocks = [_heading("Cells"), _paragraph(_LIFTED_TEXT)]
    agent = ReviewerAgent(ai=_CleanAI())

    review, structural_findings = await agent.review_chapter(
        blueprint=blueprint,
        chapter=chapter,
        template=template,
        course_input=course_input,
        blocks=blocks,
        continuity=ContinuityContext(),
        research=research,
    )

    plagiarism = [f for f in structural_findings if f.check == "plagiarism_source_overlap"]
    assert len(plagiarism) == 1
    assert plagiarism[0].verification_status == "independently_verified"

    blocking = [f for f in _blocking_findings(structural_findings) if f.reason == "plagiarism_source_overlap"]
    assert len(blocking) == 1
    assert blocking[0].verification_status == "independently_verified"


async def test_original_writing_produces_no_plagiarism_finding():
    template, blueprint, chapter, course_input = _fixtures()
    research = ChapterResearch(
        chapter_id="chapter_1",
        source_excerpts=[
            SourceExcerpt(ref="S1.1", source_id="s1", filename="handbook.pdf", text=_LIFTED_TEXT)
        ],
    )
    blocks = [
        _heading("Cells"),
        _paragraph("Cells convert food into energy using a specialised internal structure."),
    ]
    agent = ReviewerAgent(ai=_CleanAI())

    _, structural_findings = await agent.review_chapter(
        blueprint=blueprint,
        chapter=chapter,
        template=template,
        course_input=course_input,
        blocks=blocks,
        continuity=ContinuityContext(),
        research=research,
    )

    assert not [f for f in structural_findings if f.check == "plagiarism_source_overlap"]


async def test_a_web_search_match_becomes_a_visible_but_non_blocking_review_issue():
    """Layer 2's verdict lands in review.issues (blocker severity,
    category=plagiarism) - visible to a human reviewer, but NEVER an
    automatic release blocker on its own (verification_status stays
    "unverified" for every reviewer-issue channel, by design - see
    plagiarism_qa's own module docstring)."""

    class _WebMatchAI:
        is_mock = True

        async def structured(self, **kwargs):
            if kwargs.get("schema") is PlagiarismWebCheckResult:
                return PlagiarismWebCheckResult(
                    is_plagiarized=True,
                    confidence="high",
                    matches=[
                        PlagiarismWebMatch(
                            matched_phrase="a long enough passage to be worth checking",
                            url="https://example.com/original-article",
                        )
                    ],
                )
            return ChapterReview(approved=True)

        async def research(self, **kwargs):
            return ResearchResult(text="a verbatim match was found", citations=[])

    template, blueprint, chapter, course_input = _fixtures()
    long_original_block = _paragraph(
        "This paragraph is deliberately long and original with no relationship to any "
        "uploaded source or research excerpt, written purely to clear the minimum word "
        "count the web-search layer requires before it will spend a search call on it, "
        "well past that threshold with a comfortable margin to spare."
    )
    blocks = [_heading("Intro"), long_original_block]
    agent = ReviewerAgent(ai=_WebMatchAI())

    review, structural_findings = await agent.review_chapter(
        blueprint=blueprint,
        chapter=chapter,
        template=template,
        course_input=course_input,
        blocks=blocks,
        continuity=ContinuityContext(),
        research=None,
    )

    plagiarism_issues = [i for i in review.issues if i.category == "plagiarism"]
    assert len(plagiarism_issues) == 1
    assert plagiarism_issues[0].severity == "blocker"
    assert plagiarism_issues[0].block_index == 1
    assert review.needs_revision()  # triggers the surgical revision path

    # Never an independent/auto-blocking structural finding - layer 2 is an
    # AI judgment, not a deterministic fact.
    assert not [f for f in structural_findings if "plagiarism" in f.check]
    assert not [f for f in _blocking_findings(structural_findings) if "plagiarism" in f.reason]
