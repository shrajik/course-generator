"""Industry-research gap G1 (docs/INDUSTRY_RESEARCH_AND_GAP_ANALYSIS.md): a
chapter can state a learning objective and never actually test it. Covers
`_objective_traceability_issues` in app.agents.reviewer."""

from __future__ import annotations

from app.agents.reviewer import ReviewerAgent, _objective_traceability_issues
from app.course.templates.registry import load_template
from app.schemas.blocks import BlockType
from app.schemas.document import Block
from app.schemas.review import ChapterReview


def _block(block_type: BlockType, content: dict) -> Block:
    return Block(type=block_type, content=content)


def test_an_objective_tested_by_a_quiz_question_is_not_flagged():
    blocks = [
        _block(
            BlockType.LEARNING_OBJECTIVES,
            {"items": ["Explain how rate limiting prevents API abuse."]},
        ),
        _block(
            BlockType.QUIZ,
            {
                "questions": [
                    {
                        "question": "Which mechanism prevents API abuse by capping request volume?",
                        "kind": "mcq",
                        "options": ["Rate limiting", "Caching", "Logging", "Load balancing"],
                        "answer": "Rate limiting",
                        "explanation": "Rate limiting caps how many requests a client can make.",
                    }
                ]
            },
        ),
    ]
    assert _objective_traceability_issues(blocks) == []


def test_an_objective_tested_by_an_exercise_is_not_flagged():
    blocks = [
        _block(
            BlockType.LEARNING_OBJECTIVES,
            {"items": ["Apply database connection pooling to reduce latency."]},
        ),
        _block(
            BlockType.EXERCISE,
            {
                "title": "Pool it",
                "instructions": "Configure a connection pool for the database client.",
                "steps": ["Set max pool size", "Measure latency before and after"],
                "hints": [],
                "expected_outcome": "Lower average query latency after pooling is enabled.",
                "difficulty": "medium",
            },
        ),
    ]
    assert _objective_traceability_issues(blocks) == []


def test_an_objective_never_tested_by_anything_is_flagged():
    blocks = [
        _block(
            BlockType.LEARNING_OBJECTIVES,
            {
                "items": [
                    "Explain how rate limiting prevents API abuse.",
                    "Apply database connection pooling to reduce latency.",
                ]
            },
        ),
        _block(
            BlockType.QUIZ,
            {
                "questions": [
                    {
                        "question": "Which mechanism prevents API abuse by capping request volume?",
                        "kind": "mcq",
                        "options": ["Rate limiting", "Caching", "Logging", "Load balancing"],
                        "answer": "Rate limiting",
                        "explanation": "Rate limiting caps how many requests a client can make.",
                    }
                ]
            },
        ),
    ]
    issues = _objective_traceability_issues(blocks)
    assert len(issues) == 1
    assert "connection pooling" in issues[0] or "pooling" in issues[0]


def test_a_vague_objective_with_too_few_content_words_is_not_flagged():
    blocks = [
        _block(BlockType.LEARNING_OBJECTIVES, {"items": ["Understand the basics."]}),
        _block(
            BlockType.QUIZ,
            {"questions": [{"question": "What is caching?", "kind": "mcq",
                            "options": ["A", "B"], "answer": "A", "explanation": "Caching stores data."}]},
        ),
    ]
    assert _objective_traceability_issues(blocks) == []


def test_a_chapter_with_no_quiz_or_exercise_at_all_is_not_double_reported():
    blocks = [
        _block(
            BlockType.LEARNING_OBJECTIVES,
            {"items": ["Explain how rate limiting prevents API abuse."]},
        ),
        _block(BlockType.PARAGRAPH, {"text": "Rate limiting caps request volume per client."}),
    ]
    assert _objective_traceability_issues(blocks) == []


# --- severity: a heuristic, so it drives the retry-and-improve loop but
# never permanently blocks human approval on its own (regression test for
# the real failure this caused against tests/test_review_screen.py's mock
# fixture: the default offline mock chapter's own 4th objective, "Apply the
# idea to a realistic situation.", has no genuinely matching quiz/exercise
# wording - a real, if heuristic-only, finding, that must stay a non-
# blocking signal rather than a hard approval blocker). -------------------


def test_the_finding_is_reported_but_does_not_block_approval():
    template = load_template("non_technical_v1")
    review = ChapterReview(approved=True, issues=[])
    blocks = [
        _block(
            BlockType.LEARNING_OBJECTIVES,
            {"items": ["Apply the idea to a realistic situation."]},
        ),
        _block(
            BlockType.QUIZ,
            {
                "questions": [
                    {
                        "question": "What problem does this chapter primarily solve?",
                        "kind": "multiple_choice",
                        "options": ["A", "B"],
                        "answer": "A",
                        "explanation": "Unrelated wording on purpose.",
                    }
                ]
            },
        ),
    ]
    deterministic = ReviewerAgent._apply_structural_checks(review, template, blocks)
    finding = next(f for f in deterministic if f.check == "objective_traceability")
    assert finding.severity == "major"  # not None, and not "blocker"
