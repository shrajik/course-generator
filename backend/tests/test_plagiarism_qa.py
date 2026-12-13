"""FRD FR-QA-01/FR-QA-02/FR-QA-03 - plagiarism / copyright QA
(app.services.plagiarism_qa). All offline - no live AI/network calls.

Layer 1 (check_source_overlap) is pure Python: tests build blocks and a
ChapterResearch directly and assert on the returned findings. Layer 2
(check_web_overlap) is tested against small hand-written fake AI clients
(mirroring test_reviewer_failure.py's/test_code_execution_verification.py's
own `_StructuredStub`-style doubles), never MockAIClient - this module's
own judgment logic is what's under test, not the generic mock builder.
"""

from __future__ import annotations

import pytest

from app.core import concurrency
from app.core.config import Settings
from app.schemas.blocks import BlockType
from app.schemas.document import Block
from app.schemas.research import (
    ChapterResearch,
    Definition,
    FactItem,
    ResearchPayload,
)
from app.schemas.source import SourceExcerpt
from app.services import plagiarism_qa
from app.services.plagiarism_qa import (
    PlagiarismWebCheckResult,
    PlagiarismWebMatch,
    check_source_overlap,
    check_web_overlap,
)


def _p(text: str) -> Block:
    return Block(type=BlockType.PARAGRAPH, content={"text": text})


def _heading(text: str) -> Block:
    return Block(type=BlockType.HEADING, content={"text": text, "level": 2})


# A real, reasonably long sentence - well over the 6-run / 10-word floor.
_LIFTED_TEXT = (
    "The mitochondria is the powerhouse of the cell and converts nutrients "
    "into usable chemical energy through a process called cellular respiration."
)
_PARAPHRASED_TEXT = (
    "Cells rely on a specialised internal structure to turn the food they "
    "take in into energy they can actually use for everyday processes."
)


def _excerpt(text: str, ref: str = "S1.1") -> SourceExcerpt:
    return SourceExcerpt(ref=ref, source_id="src_1", filename="handbook.pdf", text=text)


# --- layer 1: check_source_overlap ------------------------------------------


def test_no_research_means_no_corpus_and_no_findings():
    flagged, findings = check_source_overlap([_p(_LIFTED_TEXT)], None)
    assert flagged == set()
    assert findings == []


def test_a_block_that_copies_an_uploaded_source_excerpt_almost_verbatim_is_flagged():
    research = ChapterResearch(chapter_id="c1", source_excerpts=[_excerpt(_LIFTED_TEXT)])
    blocks = [_heading("Cells"), _p(_LIFTED_TEXT)]

    flagged, findings = check_source_overlap(blocks, research)

    assert flagged == {1}
    assert len(findings) == 1
    finding = findings[0]
    assert finding.check == "plagiarism_source_overlap"
    assert finding.dimension == "accuracy"
    assert finding.severity == "blocker"
    assert finding.verification_status == "independently_verified"
    assert finding.verifier == "plagiarism_source_overlap"
    assert "block 1" in finding.description
    assert "uploaded source document" in finding.description


def test_a_block_that_copies_the_knowledge_library_almost_verbatim_is_flagged():
    research = ChapterResearch(chapter_id="c1", knowledge_excerpts=[_excerpt(_LIFTED_TEXT, ref="G1.1")])
    flagged, findings = check_source_overlap([_p(_LIFTED_TEXT)], research)
    assert flagged == {0}
    assert "knowledge library" in findings[0].description


def test_a_block_that_copies_the_chapters_own_web_research_is_flagged():
    research = ChapterResearch(
        chapter_id="c1",
        payload=ResearchPayload(definitions=[Definition(term="Mitochondria", definition=_LIFTED_TEXT)]),
    )
    flagged, findings = check_source_overlap([_p(_LIFTED_TEXT)], research)
    assert flagged == {0}
    assert "web research" in findings[0].description


def test_raw_notes_are_also_part_of_the_web_research_corpus():
    research = ChapterResearch(chapter_id="c1", raw_notes=_LIFTED_TEXT)
    flagged, findings = check_source_overlap([_p(_LIFTED_TEXT)], research)
    assert flagged == {0}


def test_important_facts_and_statistics_are_part_of_the_corpus():
    research = ChapterResearch(
        chapter_id="c1",
        payload=ResearchPayload(important_facts=[FactItem(statement=_LIFTED_TEXT)]),
    )
    flagged, _ = check_source_overlap([_p(_LIFTED_TEXT)], research)
    assert flagged == {0}


def test_approved_prior_artifacts_are_deliberately_excluded_from_the_corpus():
    """render_artifact_excerpts' own instruction is 'reuse or adapt them' -
    matching one is sanctioned, never a plagiarism finding."""
    research = ChapterResearch(chapter_id="c1")
    research.artifact_excerpts = [_excerpt(_LIFTED_TEXT, ref="A1.1")]
    flagged, findings = check_source_overlap([_p(_LIFTED_TEXT)], research)
    assert flagged == set()
    assert findings == []


def test_genuinely_paraphrased_text_is_not_flagged():
    research = ChapterResearch(chapter_id="c1", source_excerpts=[_excerpt(_LIFTED_TEXT)])
    flagged, findings = check_source_overlap([_p(_PARAPHRASED_TEXT)], research)
    assert flagged == set()
    assert findings == []


def test_a_short_coincidental_phrase_match_is_not_flagged():
    """A short block sharing only a few common words with the corpus (well
    under the 85% shared-run threshold) is normal, expected overlap, not
    copying - e.g. citing the same technical term the source also uses."""
    research = ChapterResearch(chapter_id="c1", source_excerpts=[_excerpt(_LIFTED_TEXT)])
    block = _p("Energy conversion inside the cell is a fascinating and complex biological topic worth studying.")
    flagged, findings = check_source_overlap([block], research)
    assert flagged == set()
    assert findings == []


def test_non_textual_blocks_are_never_checked():
    research = ChapterResearch(chapter_id="c1", source_excerpts=[_excerpt(_LIFTED_TEXT)])
    flagged, findings = check_source_overlap([_heading(_LIFTED_TEXT)], research)
    assert flagged == set()
    assert findings == []


def test_multiple_offending_blocks_are_each_flagged_independently():
    other_lifted = (
        "Photosynthesis is the process by which green plants convert sunlight, "
        "water and carbon dioxide into glucose and oxygen for energy."
    )
    research = ChapterResearch(
        chapter_id="c1",
        source_excerpts=[_excerpt(_LIFTED_TEXT), _excerpt(other_lifted, ref="S1.2")],
    )
    blocks = [_p(_LIFTED_TEXT), _p("An unrelated, entirely original sentence about something else."), _p(other_lifted)]
    flagged, findings = check_source_overlap(blocks, research)
    assert flagged == {0, 2}
    assert len(findings) == 2


# --- layer 2: check_web_overlap ---------------------------------------------


class _FakeAI:
    """Records every call; `research_text`/`structured_result` control what
    each stage returns. `raise_on_research`/`raise_on_structured` simulate a
    failed web-search call."""

    def __init__(self, *, structured_result: PlagiarismWebCheckResult | None = None, raises: bool = False):
        self.structured_result = structured_result or PlagiarismWebCheckResult()
        self.raises = raises
        self.research_calls: list[dict] = []
        self.structured_calls: list[dict] = []

    async def research(self, **kwargs):
        self.research_calls.append(kwargs)
        if self.raises:
            raise RuntimeError("search tool unavailable")
        from app.services.openai_service import ResearchResult

        return ResearchResult(text="some grounded notes", citations=[])

    async def structured(self, **kwargs):
        self.structured_calls.append(kwargs)
        return self.structured_result


def _settings(**overrides) -> Settings:
    return Settings(**overrides)


@pytest.fixture(autouse=True)
def _reset_limiters():
    concurrency.reset_limiters()
    yield


_LONG_BLOCK = _p(
    "This is a sufficiently long paragraph of generated course content that easily "
    "clears the minimum word count this check requires before it is even worth the "
    "cost of a real web search call against the public internet, since a passage "
    "shorter than that threshold gives a search engine too little distinctive text "
    "to reliably match against anything real."
)


async def test_disabled_by_settings_makes_no_calls():
    ai = _FakeAI()
    issues = await check_web_overlap(
        [_LONG_BLOCK], ai=ai, settings=_settings(enable_plagiarism_web_check=False)
    )
    assert issues == []
    assert ai.research_calls == []


async def test_a_block_below_the_minimum_word_count_is_never_checked():
    ai = _FakeAI()
    issues = await check_web_overlap([_p("Too short.")], ai=ai, settings=_settings())
    assert issues == []
    assert ai.research_calls == []


async def test_an_already_flagged_block_is_skipped_to_save_budget():
    ai = _FakeAI()
    issues = await check_web_overlap(
        [_LONG_BLOCK], ai=ai, settings=_settings(), already_flagged={0}
    )
    assert issues == []
    assert ai.research_calls == []


async def test_candidate_budget_is_capped_and_prioritises_the_longest_blocks():
    short = _p(" ".join(["word"] * 45))
    long = _p(" ".join(["distinctive", "phrase"] * 45))
    ai = _FakeAI()
    await check_web_overlap(
        [short, long], ai=ai, settings=_settings(plagiarism_web_check_max_passages_per_chapter=1)
    )
    assert len(ai.research_calls) == 1
    # The longer block (index 1) is the one actually sent for the one slot.
    assert "distinctive" in ai.research_calls[0]["prompt"]


async def test_a_genuine_high_confidence_match_becomes_a_blocker_review_issue():
    result = PlagiarismWebCheckResult(
        is_plagiarized=True,
        confidence="high",
        matches=[PlagiarismWebMatch(matched_phrase="a sufficiently long paragraph", url="https://example.com/x", source_title="Example Source")],
    )
    ai = _FakeAI(structured_result=result)
    issues = await check_web_overlap([_LONG_BLOCK], ai=ai, settings=_settings())

    assert len(issues) == 1
    issue = issues[0]
    assert issue.severity == "blocker"
    assert issue.category == "plagiarism"
    assert issue.block_index == 0
    assert "https://example.com/x" in issue.description
    assert "AI web search, not an independently verified fact" in issue.description


async def test_low_confidence_match_is_not_reported():
    result = PlagiarismWebCheckResult(
        is_plagiarized=True,
        confidence="low",
        matches=[PlagiarismWebMatch(matched_phrase="something", url="https://example.com/x")],
    )
    ai = _FakeAI(structured_result=result)
    issues = await check_web_overlap([_LONG_BLOCK], ai=ai, settings=_settings())
    assert issues == []


async def test_a_match_with_no_real_url_or_phrase_is_never_trusted():
    """Guards against the model claiming is_plagiarized=true without
    actually grounding it in a real match - never invent a finding."""
    result = PlagiarismWebCheckResult(
        is_plagiarized=True,
        confidence="high",
        matches=[PlagiarismWebMatch(matched_phrase="", url="")],
    )
    ai = _FakeAI(structured_result=result)
    issues = await check_web_overlap([_LONG_BLOCK], ai=ai, settings=_settings())
    assert issues == []


async def test_no_match_found_produces_no_issue():
    ai = _FakeAI(structured_result=PlagiarismWebCheckResult())
    issues = await check_web_overlap([_LONG_BLOCK], ai=ai, settings=_settings())
    assert issues == []


async def test_a_failed_search_call_is_best_effort_and_never_raises():
    ai = _FakeAI(raises=True)
    issues = await check_web_overlap([_LONG_BLOCK], ai=ai, settings=_settings())
    assert issues == []


async def test_research_calls_are_tagged_with_a_non_blank_purpose():
    """Distinguishes this module's calls from the chapter-research phase's
    own calls in telemetry/call-count tests (see AIClient.research's own
    docstring and test_performance.py's research_calls filter)."""
    ai = _FakeAI()
    await check_web_overlap([_LONG_BLOCK], ai=ai, settings=_settings())
    assert ai.research_calls
    assert ai.research_calls[0]["purpose"]
