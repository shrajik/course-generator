"""Industry-research gap P1-3: a from-scratch course's own research facts, used
as a fallback fact-check evidence basis when there are no uploaded sources."""

from __future__ import annotations

from app.course.research_evidence import research_evidence_library
from app.schemas.research import ChapterResearch, FactItem, ResearchPayload


def test_a_course_with_no_research_directory_has_an_empty_library(storage):
    library = research_evidence_library(storage, "crs_aaaaaaaaaaaa")
    assert library.passages == {} and library.candidates == []


def test_a_course_with_a_saved_research_file_but_no_facts_has_an_empty_library(storage):
    research = ChapterResearch(chapter_id="ch_1", chapter_title="Intro")
    storage.save_research("crs_bbbbbbbbbbbb", research, 1)

    library = research_evidence_library(storage, "crs_bbbbbbbbbbbb")
    assert library.passages == {} and library.candidates == []


def test_each_chapters_important_facts_and_statistics_become_r_prefixed_passages(storage):
    research = ChapterResearch(
        chapter_id="ch_1",
        chapter_title="Intro to caching",
        payload=ResearchPayload(
            important_facts=[FactItem(statement="Caches reduce database load.", source="Mock reference")],
            statistics=[FactItem(statement="Cache hit rates above 90% are common.", source="")],
        ),
    )
    storage.save_research("crs_cccccccccccc", research, 1)

    library = research_evidence_library(storage, "crs_cccccccccccc")
    assert set(library.passages) == {"R1.1", "R1.2"}
    record, chunk = library.passages["R1.1"]
    assert record.kind == "txt" and record.status == "ready"
    assert "Caches reduce database load." in chunk.text and "Mock reference" in chunk.text
    _, statistic_chunk = library.passages["R1.2"]
    # No source noted: the statement stands alone, with no dangling "()" suffix.
    assert statistic_chunk.text == "Cache hit rates above 90% are common."
    assert {c.key for c in library.candidates} == {"R1.1", "R1.2"}


def test_multiple_chapters_each_get_their_own_reference_prefix_number(storage):
    for order, chapter_id in enumerate(("ch_1", "ch_2"), start=1):
        research = ChapterResearch(
            chapter_id=chapter_id,
            payload=ResearchPayload(important_facts=[FactItem(statement=f"Fact for {chapter_id}.")]),
        )
        storage.save_research("crs_dddddddddddd", research, order)

    library = research_evidence_library(storage, "crs_dddddddddddd")
    assert set(library.passages) == {"R1.1", "R2.1"}
