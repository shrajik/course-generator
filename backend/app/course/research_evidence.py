"""Independent-research evidence for a course with no uploaded sources.

Industry-research gap P1-3 (docs/INDUSTRY_RESEARCH_AND_GAP_ANALYSIS.md): a
course the client uploaded documents for gets a real fact-check (app.course.
fact_check + app.agents.auditor) against those documents; a course generated
entirely from scratch skips the whole Auditor step, since there was never
anything to check it against. But the Research agent (app.agents.research)
already collects and persists, per chapter, exactly the kind of sourced
claims a fact-check needs - `important_facts`/`statistics`
(ChapterResearch.payload), each one a statement plus the source it came
from. This builds those into a `SourceLibrary` in the same shape
app.services.source_service.SourceService.load_library already produces for
real uploads (and app.services.knowledge_service.KnowledgeService.library
already produces for the admin's own global knowledge base, under its own
"G" reference prefix) - so the EXISTING audit_blocks()/AuditorAgent.verify()
pipeline runs completely unchanged against it. Reference prefix "R" (for
"research"), never "S" (a real upload) or "G" (the shared admin knowledge
base) - this is weaker evidence than either of those (an AI's own research
notes, not a document the client vouches for), and the distinct prefix
keeps that visible in every citation.
"""

from __future__ import annotations

from app.core.ids import utc_now_iso
from app.ingestion.retrieval import Candidate
from app.schemas.research import ChapterResearch
from app.schemas.source import SourceChunk, SourceRecord
from app.services.source_service import SourceLibrary
from app.services.storage_service import StorageService


def _chapter_facts(research: ChapterResearch) -> list[tuple[str, str]]:
    """(statement, source) pairs worth checking a claim against - every
    `important_facts`/`statistics` entry with real text, in that order.
    Skipped entirely when blank (the Research agent leaves these empty
    rather than fabricate one - see RESEARCH_SYSTEM's anti-fabrication
    rule), so a chapter with no real facts simply contributes nothing."""
    pairs: list[tuple[str, str]] = []
    for fact in (*research.payload.important_facts, *research.payload.statistics):
        statement = fact.statement.strip()
        if statement:
            pairs.append((statement, fact.source.strip()))
    return pairs


def research_evidence_library(storage: StorageService, course_id: str) -> SourceLibrary:
    """Every chapter's own research facts, as a `SourceLibrary` under "R"
    references - empty (not an error) for a course with no saved research,
    the same "contributes nothing" contract `SourceService.load_library`
    already has for a source that is gone or not ready."""
    research_dir = storage.research_dir(course_id)
    passages: dict[str, tuple[SourceRecord, SourceChunk]] = {}
    candidates: list[Candidate] = []
    if not research_dir.exists():
        return SourceLibrary(passages={}, candidates=[])

    for position, path in enumerate(sorted(research_dir.glob("*.json")), start=1):
        try:
            research = ChapterResearch.model_validate(storage.read_json(path))
        except (OSError, ValueError):
            continue
        facts = _chapter_facts(research)
        if not facts:
            continue
        now = utc_now_iso()
        record = SourceRecord(
            source_id=f"research:{research.chapter_id}",
            owner_key="__research__",
            filename=f"AI research notes - {research.chapter_title or research.chapter_id}",
            kind="txt",
            size_bytes=0,
            sha256="",
            status="ready",
            created_at=now,
            updated_at=now,
        )
        for index, (statement, source) in enumerate(facts):
            ref = f"R{position}.{index + 1}"
            text = f"{statement} (source noted by the research step: {source})" if source else statement
            chunk = SourceChunk(index=index, heading_path=[], page=None, text=text, words=len(text.split()))
            candidates.append(Candidate(key=ref, text=chunk.embed_text(), vector=None))
            passages[ref] = (record, chunk)
    return SourceLibrary(passages=passages, candidates=candidates)
