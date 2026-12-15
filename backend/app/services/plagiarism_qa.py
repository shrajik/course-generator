"""Plagiarism / copyright QA for a generated chapter (FRD FR-QA-01/FR-QA-02/
FR-QA-03: "complete the plagiarism checking functionality so generated
content is verified as plagiarism-free before it is marked ready for human
review"). Before this module, nothing in the pipeline checked whether a
written block's wording was actually the writer's own.

Two independent layers, mirroring this codebase's established split between
a deterministic check and an AI judgment call (see diagram_content_qa.py's
own docstring for the same shape applied to diagrams):

1. `check_source_overlap` - deterministic, free, no AI call, always run
   (see ReviewerAgent.review_chapter). The writer is handed real reference
   text for this chapter - uploaded source documents, the organisation's
   knowledge library, and the chapter's own web research (see
   ChapterResearch/render_source_excerpts/render_knowledge_excerpts in
   app.schemas.research) - under an explicit house rule: CITE a fact taken
   from one of them with its bracket reference ([S1.3], [G2.5]), never
   reproduce it verbatim. This proves, by direct text comparison alone (no
   model judgment, so it can genuinely be `independently_verified`), when a
   written block instead reproduces one of those sources almost word for
   word - a straightforward, deterministic copyright/plagiarism risk against
   material this pipeline itself handed the writer. Mirrors
   app.agents.reviewer._duplicate_text_issues' own shared-5-word-run
   technique, applied here against the chapter's reference corpus instead of
   its own earlier blocks.

   `artifact_excerpts` (approved prior-course material) is deliberately
   EXCLUDED from the corpus: render_artifact_excerpts' own instruction is
   "reuse or adapt them" - matching one there is sanctioned behaviour, not a
   defect.

2. `check_web_overlap` - an AI judgment call, grounded by a real web search
   (AIClient.research - the same tool app.agents.research.ResearchAgent uses
   to gather a chapter's own research), asked whether a WRITTEN passage (or
   something essentially identical) already exists verbatim on the public
   web. This is the ordinary, colloquial meaning of "plagiarism checker",
   and it is the only layer that can catch wording lifted from somewhere
   that was never part of this chapter's own research corpus.

   Unlike layer 1, this can never be `independently_verified` - however well
   the search tool grounds it, "this is a genuine plagiarism match" is still
   the model's own interpretation of what the search returned, not a fact
   code computed (see VerificationStatus's own docstring in
   quality_framework.py: only a genuinely deterministic check may claim that
   status). Its findings are reported as ordinary `ReviewIssue`s
   (category="plagiarism"), exactly like the reviewer model's own
   accuracy/on-topic verdicts: visible to a human reviewer
   (QualityReport.review_findings) and able to trigger a surgical revision,
   but never an automatic release blocker on its own.

   Budget-capped per chapter (settings.plagiarism_web_check_max_passages_per_
   chapter): a live web-search call per passage is real latency and real
   cost, so only the longest qualifying blocks NOT already flagged by layer
   1 are checked, up to the cap - spending the budget where layer 1 cannot
   see (text with no match in this chapter's own research corpus) rather
   than re-confirming a block that is already a confirmed blocker.
   Best-effort: a search-tool failure is logged and skipped, never raised -
   this is optional enrichment on top of layer 1's real safety net, not
   itself something that should be able to break chapter review (the same
   "never raises" contract app.services.embedding_service documents for its
   own best-effort AI calls).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from app.core.concurrency import get_limiter
from app.core.config import Settings
from app.core.logging import get_logger
from app.schemas.blocks import TEXT_BEARING_BLOCK_TYPES, extractable_text
from app.schemas.document import Block
from app.schemas.draft import StructuralFinding
from app.schemas.research import ChapterResearch
from app.schemas.review import ReviewIssue
from app.services.openai_service import AIClient

log = get_logger(__name__)

# --- layer 1: deterministic source-overlap --------------------------------

# Same window/threshold as app.agents.reviewer._duplicate_text_issues - this
# is the same "near-verbatim copy" signal, just compared against a different
# corpus (the chapter's reference material instead of its own earlier
# blocks), so it is calibrated identically rather than guessed afresh.
_RUN = 5
_SHARE = 0.85
_WORD_RE = re.compile(r"[a-z0-9']+")
# A block/corpus passage shorter than this has too few runs for the ratio
# above to mean anything (a 3-word sentence can trivially be "100% shared"
# with any corpus containing those 3 words) - the same floor
# `_duplicate_text_issues` applies to its own comparison.
_MIN_RUNS = 6


def _runs_of(text: str) -> set[tuple[str, ...]]:
    words = _WORD_RE.findall((text or "").lower())
    return {tuple(words[i : i + _RUN]) for i in range(max(0, len(words) - _RUN + 1))}


@dataclass(frozen=True)
class _CorpusItem:
    label: str  # human-readable provenance, used directly in the finding text
    runs: frozenset[tuple[str, ...]]


def _add(items: list[_CorpusItem], label: str, text: str) -> None:
    text = (text or "").strip()
    if not text:
        return
    runs = _runs_of(text)
    if len(runs) >= _MIN_RUNS:
        items.append(_CorpusItem(label=label, runs=frozenset(runs)))


def _research_corpus(research: ChapterResearch | None) -> list[_CorpusItem]:
    """The reference text this chapter's writer was actually handed (see
    ChapterResearch.compact_context) - everything EXCEPT `artifact_excerpts`
    (see this module's own docstring for why that one is excluded)."""
    if research is None:
        return []
    items: list[_CorpusItem] = []

    for excerpt in getattr(research, "source_excerpts", None) or []:
        _add(items, "an uploaded source document", getattr(excerpt, "text", "") or "")
    for excerpt in getattr(research, "knowledge_excerpts", None) or []:
        _add(items, "the organisation's knowledge library", getattr(excerpt, "text", "") or "")

    web_label = "this chapter's own web research"
    _add(items, web_label, research.raw_notes)
    payload = research.payload
    _add(items, web_label, payload.overview)
    for item in payload.definitions:
        _add(items, web_label, item.definition)
    for item in list(payload.examples) + list(payload.real_world_examples):
        _add(items, web_label, f"{item.description} {item.why_it_matters}")
    for item in payload.case_studies:
        _add(
            items,
            web_label,
            " ".join([item.context, item.challenge, item.approach, item.outcome, *item.lessons]),
        )
    for item in list(payload.important_facts) + list(payload.statistics):
        _add(items, web_label, item.statement)
    for item in payload.common_mistakes:
        _add(items, web_label, str(item))
    for item in payload.best_practices:
        _add(items, web_label, str(item))
    for item in payload.faq:
        _add(items, web_label, item.answer)
    return items


def check_source_overlap(
    blocks: list[Block], research: ChapterResearch | None
) -> tuple[set[int], list[StructuralFinding]]:
    """Returns the set of flagged block indices alongside the findings
    (rather than just the findings, the shape every other structural check
    in this codebase returns) so `check_web_overlap`'s caller can skip
    spending its own, costlier budget re-confirming a block this free check
    already caught - see ReviewerAgent.review_chapter's wiring."""
    corpus = _research_corpus(research)
    if not corpus:
        return set(), []

    flagged: set[int] = set()
    findings: list[StructuralFinding] = []
    for index, block in enumerate(blocks):
        if block.type not in TEXT_BEARING_BLOCK_TYPES:
            continue
        block_runs = _runs_of(extractable_text(block.type, block.content))
        if len(block_runs) < _MIN_RUNS:
            continue
        for item in corpus:
            shared = block_runs & item.runs
            if not shared or len(shared) / len(block_runs) < _SHARE:
                continue
            snippet = " ".join(min(shared))  # deterministic pick, not iteration order
            flagged.add(index)
            findings.append(
                StructuralFinding(
                    check="plagiarism_source_overlap",
                    description=(
                        f"plagiarism check: block {index} reproduces {item.label} almost word "
                        f'for word (shared text includes "{snippet}") - paraphrase it in your '
                        "own words and cite the source with its bracket reference instead of "
                        "copying it verbatim."
                    ),
                    dimension="accuracy",
                    reason="plagiarism_source_overlap",
                    severity="blocker",
                    verification_status="independently_verified",
                    verifier="plagiarism_source_overlap",
                )
            )
            break  # one finding is enough to flag this block for revision
    return flagged, findings


# --- layer 2: AI-judged, web-search-grounded overlap -----------------------

_AI = ConfigDict(extra="ignore")

# Below this word count a passage is both too short to reliably match against
# (a search engine needs enough distinctive text) and too cheap a thing to
# have "plagiarized" in any meaningful sense.
_WEB_CHECK_MIN_WORDS = 40
# Bounds the text actually sent to the search call - cost/latency, the same
# reasoning as embedding_service.MAX_EMBED_CHARS.
_WEB_CHECK_PASSAGE_CHARS = 1600
_DIAGNOSTIC_CHARS = 500

_WEB_CHECK_SYSTEM = (
    "You are a plagiarism detector with live web search. You will be given one "
    "passage from an AI-generated course chapter. Search the public web for "
    "distinctive exact phrases from the passage, in quotes. Decide whether the "
    "passage - or something essentially identical, not just the same general "
    "topic - already exists verbatim or near-verbatim on a real, findable "
    "webpage. Covering the same facts as other sources is NOT a match; only "
    "report genuine copied wording, each with the exact URL and the phrase "
    "that matched. If you find no real match, say so plainly."
)

_WEB_CHECK_STRUCTURE_SYSTEM = (
    "Extract a structured verdict from the plagiarism web-search notes below. "
    "Only set is_plagiarized=true when the notes name a real URL AND quote a "
    "matching phrase - never invent either one. confidence reflects how sure "
    "the notes themselves are, not your own guess."
)


class PlagiarismWebMatch(BaseModel):
    model_config = _AI

    matched_phrase: str = ""
    url: str = ""
    source_title: str = ""


class PlagiarismWebCheckResult(BaseModel):
    model_config = _AI

    is_plagiarized: bool = False
    confidence: str = "medium"  # low | medium | high
    matches: list[PlagiarismWebMatch] = Field(default_factory=list)


def _candidate_blocks(
    blocks: list[Block], *, already_flagged: set[int], limit: int
) -> list[tuple[int, str]]:
    """The longest qualifying blocks not already flagged by layer 1, up to
    `limit` - the richest, most-worth-checking text, prioritised so the
    budget is spent where layer 1 cannot already see."""
    candidates = []
    for index, block in enumerate(blocks):
        if index in already_flagged or block.type not in TEXT_BEARING_BLOCK_TYPES:
            continue
        text = extractable_text(block.type, block.content).strip()
        if len(text.split()) < _WEB_CHECK_MIN_WORDS:
            continue
        candidates.append((index, text))
    candidates.sort(key=lambda pair: len(pair[1]), reverse=True)
    return candidates[:limit]


async def check_web_overlap(
    blocks: list[Block],
    *,
    ai: AIClient,
    settings: Settings,
    already_flagged: set[int] | None = None,
) -> list[ReviewIssue]:
    if not settings.enable_plagiarism_web_check:
        return []
    candidates = _candidate_blocks(
        blocks,
        already_flagged=already_flagged or set(),
        limit=settings.plagiarism_web_check_max_passages_per_chapter,
    )
    if not candidates:
        return []

    limiter = get_limiter("plagiarism_web_check", settings.concurrency_for("plagiarism_web_check"))
    issues: list[ReviewIssue] = []
    for index, text in candidates:
        passage = text[:_WEB_CHECK_PASSAGE_CHARS]
        try:
            async with limiter.slot():
                notes = await ai.research(
                    prompt=f"PASSAGE:\n\n{passage}",
                    system=_WEB_CHECK_SYSTEM,
                    phase="plagiarism_web_check",
                    purpose=f"plagiarism_web_check:block_{index}",
                )
                result = await ai.structured(
                    schema=PlagiarismWebCheckResult,
                    system=_WEB_CHECK_STRUCTURE_SYSTEM,
                    user=notes.text,
                    model=settings.research_model,
                    purpose=f"plagiarism_web_check_structure:block_{index}",
                    phase="plagiarism_web_check",
                )
        except Exception as exc:  # noqa: BLE001 - best-effort, see module docstring
            log.warning("Plagiarism web check failed for block %s: %s", index, str(exc)[:_DIAGNOSTIC_CHARS])
            continue

        real_matches = [m for m in result.matches if m.url.strip() and m.matched_phrase.strip()]
        if not (result.is_plagiarized and real_matches and result.confidence != "low"):
            continue
        match = real_matches[0]
        source = f" ({match.source_title})" if match.source_title.strip() else ""
        issues.append(
            ReviewIssue(
                severity="blocker",
                category="plagiarism",
                block_index=index,
                description=(
                    f"This block appears to reproduce text already published at "
                    f'{match.url}{source}: "{match.matched_phrase[:200]}" - flagged by an AI '
                    "web search, not an independently verified fact; a human reviewer should "
                    "confirm it before treating it as a genuine plagiarism match."
                ),
                suggestion=(
                    "Rewrite this block in your own words, or cite the source properly if "
                    "reuse is genuinely intended."
                ),
            )
        )
    return issues
