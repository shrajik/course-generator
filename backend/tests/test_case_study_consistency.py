"""Industry-research gap P1-4 (docs/INDUSTRY_RESEARCH_AND_GAP_ANALYSIS.md):
does a case_study/story block's own outcome plausibly follow from the
actions/context/challenge it describes? This is a semantic judgement (an
outcome can be fully consistent with its actions while sharing none of
their vocabulary), so - like accuracy/unsupported above it - it is the
reviewer MODEL's own call, instructed in REVIEWER_SYSTEM, not a
deterministic keyword check. What stays genuinely testable here is the
prompt instruction existing, and that the review schema's already-generic
severity/block-index plumbing (`needs_revision`/`offending_indices`/
`blockers`) handles a "consistency" issue exactly like any other - it was
never written to discriminate by category, but this locks in that nobody
narrows it to an allow-list later and silently stops this check from
driving a real revision."""

from __future__ import annotations

from app.agents.prompts import REVIEWER_SYSTEM
from app.schemas.review import ChapterReview, ReviewIssue


def test_reviewer_system_instructs_a_case_study_outcome_consistency_check():
    assert "case_study" in REVIEWER_SYSTEM and "story" in REVIEWER_SYSTEM
    assert "consistency" in REVIEWER_SYSTEM
    assert "plausibly follow" in REVIEWER_SYSTEM


def test_a_consistency_issue_on_a_case_study_block_forces_a_real_revision():
    review = ChapterReview(
        approved=True,
        issues=[
            ReviewIssue(
                severity="major",
                category="consistency",
                block_index=4,
                description="The outcome does not follow from the described actions.",
                suggestion="Either tone down the outcome or add an action that justifies it.",
            )
        ],
    )
    assert review.needs_revision() is True
    assert 4 in review.offending_indices()
    assert review.blockers() == review.issues
