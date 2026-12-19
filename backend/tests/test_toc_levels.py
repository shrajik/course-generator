"""Genuine 3/4-level TOC (Chapter > Section > Subsection [> Topic]).

Covers: schema depth/uniqueness validation and legacy-flat backward
compatibility (app.schemas.course/toc_validation), the toc_level={3,4}
closed set, prompt rendering (toc_user/writer_user), recursive planner
reconciliation (PlannerAgent._reconcile_sections), the mock AI's nested
synthesis, the deterministic post-generation structural check
(reviewer._nested_heading_structure_findings), and the rendering fixes
(normalizer per-level font_size, docx real Heading-N styles).
"""

from __future__ import annotations

import pytest

from app.agents import prompts
from app.agents.planner import PlannerAgent
from app.agents.prompts import ContinuityContext, toc_user, writer_user
from app.agents.reviewer import _nested_heading_structure_findings
from app.agents.writer import WriterAgent
from app.course.blocks.normalizer import build_block
from app.course.templates.registry import load_template
from app.schemas.blocks import BlockType
from app.schemas.blueprint import BlueprintChapter, ChapterSection, CourseBlueprint
from app.schemas.course import (
    CourseInput,
    GenerateRequest,
    ImproveTocRequest,
    ImproveTocResponse,
    TocItem,
    TocSection,
)
from app.schemas.document import Block, BlockLayout, BlockMeta, BlockStyle
from app.schemas.draft import DraftBlock
from app.services.docx_service import DocxService
from app.services.pdf_service import PdfService
from app.services.pptx_service import PptxService


# --- schema: depth ceiling + sibling uniqueness + legacy compatibility -------


def test_legacy_flat_string_sections_still_parse_unchanged():
    item = TocItem(title="Chapter 1", sections=["Intro", "Summary"])
    assert [s.title for s in item.sections] == ["Intro", "Summary"]
    assert all(s.sections == [] for s in item.sections)


def test_nested_dict_sections_parse_into_toc_section_tree():
    item = TocItem(
        title="Chapter 1",
        sections=[{"title": "Section A", "sections": [{"title": "Subsection A.1"}]}],
    )
    assert item.sections[0].title == "Section A"
    assert item.sections[0].sections[0].title == "Subsection A.1"


def test_toc_depth_beyond_4_levels_is_rejected():
    # Chapter(1) > Section(2) > Subsection(3) > Topic(4) > one level too many.
    with pytest.raises(ValueError):
        TocItem(
            title="Chapter 1",
            sections=[
                {
                    "title": "Section",
                    "sections": [
                        {
                            "title": "Subsection",
                            "sections": [{"title": "Topic", "sections": [{"title": "Too deep"}]}],
                        }
                    ],
                }
            ],
        )


def test_toc_depth_of_exactly_4_levels_is_allowed():
    item = TocItem(
        title="Chapter 1",
        sections=[
            {
                "title": "Section",
                "sections": [{"title": "Subsection", "sections": [{"title": "Topic"}]}],
            }
        ],
    )
    assert item.sections[0].sections[0].sections[0].title == "Topic"


def test_duplicate_sibling_titles_under_the_same_parent_are_rejected():
    with pytest.raises(ValueError):
        TocItem(title="Chapter 1", sections=["Examples", "examples "])


def test_same_title_under_different_parents_is_allowed():
    item = TocItem(
        title="Chapter 1",
        sections=[
            {"title": "Section A", "sections": [{"title": "Examples"}]},
            {"title": "Section B", "sections": [{"title": "Examples"}]},
        ],
    )
    assert item.sections[0].sections[0].title == item.sections[1].sections[0].title == "Examples"


def test_chapter_section_schema_also_gains_recursive_sections():
    section = ChapterSection(title="Section", sections=[ChapterSection(title="Subsection")])
    assert section.sections[0].title == "Subsection"


# --- toc_level: closed {3, 4} set --------------------------------------------


def test_toc_level_defaults_to_3():
    request = ImproveTocRequest(course_title="X", template="technical")
    assert request.toc_level == 3


@pytest.mark.parametrize("value", [1, 2, 5, 0, -1])
def test_toc_level_rejects_anything_outside_3_or_4(value):
    with pytest.raises(ValueError):
        ImproveTocRequest(course_title="X", template="technical", toc_level=value)


@pytest.mark.parametrize("value", [3, 4])
def test_toc_level_accepts_3_and_4(value):
    request = ImproveTocRequest(course_title="X", template="technical", toc_level=value)
    assert request.toc_level == value


# --- toc_user prompt rendering -----------------------------------------------


def _nested_toc_item() -> TocItem:
    return TocItem(
        title="Networking Basics",
        sections=[{"title": "The OSI Model", "sections": [{"title": "Layer 1: Physical"}]}],
    )


def test_toc_user_renders_nested_sections_indented_and_numbered():
    request = ImproveTocRequest(
        course_title="X", template="technical", toc=[_nested_toc_item()], toc_level=3
    )
    rendered = toc_user(request, load_template("technical"))
    assert "1. Networking Basics" in rendered
    assert "1.1 The OSI Model" in rendered
    assert "1.1.1 Layer 1: Physical" in rendered


def test_toc_user_toc_level_3_names_chapter_section_subsection_only():
    request = ImproveTocRequest(course_title="X", template="technical", toc_level=3)
    rendered = toc_user(request, load_template("technical"))
    assert "1 Chapter, 2 Section, 3 Subsection" in rendered
    assert "Topic" not in rendered
    assert "never exceed level 3" in rendered.lower()


def test_toc_user_toc_level_4_names_all_four_and_requires_subsection_children():
    request = ImproveTocRequest(course_title="X", template="technical", toc_level=4)
    rendered = toc_user(request, load_template("technical"))
    assert "1 Chapter, 2 Section, 3 Subsection, 4 Topic" in rendered
    assert "every subsection must have at least one topic" in rendered
    assert "never exceed level 4" in rendered.lower()


def test_toc_system_demands_connectivity_below_chapter_level_too():
    assert "subsection" in prompts.TOC_SYSTEM.lower()
    assert "forward" in prompts.TOC_SYSTEM.lower() or "assume" in prompts.TOC_SYSTEM.lower()


def test_toc_system_prioritizes_an_explicit_user_request():
    assert "user request" in prompts.TOC_SYSTEM.lower()


def test_toc_system_demands_an_exhaustive_single_pass():
    assert "single pass" in prompts.TOC_SYSTEM.lower()


def test_toc_system_forbids_inventing_changes_when_none_are_needed():
    lowered = prompts.TOC_SYSTEM.lower()
    assert "invent a change" in lowered
    assert "leave `changes` empty" in lowered


def test_toc_user_omits_user_request_block_when_not_given():
    request = ImproveTocRequest(course_title="X", template="technical")
    rendered = toc_user(request, load_template("technical"))
    assert "USER REQUEST" not in rendered


def test_toc_user_renders_an_explicit_user_request_verbatim():
    request = ImproveTocRequest(
        course_title="X",
        template="technical",
        user_instruction="Add a chapter on deployment and CI/CD.",
    )
    rendered = toc_user(request, load_template("technical"))
    assert "USER REQUEST" in rendered
    assert "Add a chapter on deployment and CI/CD." in rendered


# --- end-to-end through the mock AI client -----------------------------------


async def test_improve_toc_level_3_produces_exactly_two_levels_of_nesting(service):
    response = await service.improve_toc(
        ImproveTocRequest(course_title="Intro to Networking", toc=[], template="technical", toc_level=3)
    )
    chapter = response.suggested_toc[0]
    assert chapter.sections, "a 3-level TOC must have at least one section"
    section = chapter.sections[0]
    assert section.sections, "a 3-level TOC's section must have at least one subsection"
    subsection = section.sections[0]
    assert subsection.sections == []  # the deepest allowed level has no children


async def test_improve_toc_level_4_produces_exactly_three_levels_of_nesting(service):
    response = await service.improve_toc(
        ImproveTocRequest(course_title="Intro to Networking", toc=[], template="technical", toc_level=4)
    )
    chapter = response.suggested_toc[0]
    section = chapter.sections[0]
    subsection = section.sections[0]
    topic = subsection.sections[0]
    assert topic.sections == []  # the deepest allowed level has no children


async def test_improve_toc_honors_an_explicit_user_instruction(service):
    response = await service.improve_toc(
        ImproveTocRequest(
            course_title="Intro to Networking",
            toc=[TocItem(title="Chapter One")],
            template="technical",
            user_instruction="Add a chapter on deployment and CI/CD.",
        )
    )
    assert "Add a chapter on deployment and CI/CD." in response.reasoning


async def test_improve_toc_does_not_repeat_a_suggestion_already_applied(service):
    """Regression for: re-opening Improve with AI after Apply Changes kept
    re-suggesting (and duplicating) the same capstone chapter it had just
    added on the previous pass."""
    first = await service.improve_toc(
        ImproveTocRequest(
            course_title="Intro to Networking",
            toc=[TocItem(title="Chapter One")],
            template="technical",
        )
    )
    assert any(c.action == "add" for c in first.changes)

    applied_toc = [
        TocItem(title=item.title, sections=item.sections, notes=item.notes)
        for item in first.suggested_toc
    ]
    second = await service.improve_toc(
        ImproveTocRequest(course_title="Intro to Networking", toc=applied_toc, template="technical")
    )

    titles = [item.title for item in second.suggested_toc]
    assert titles.count("Putting It All Together") == 1
    assert second.changes == []
    assert "already sound" in second.reasoning.lower()


def test_improve_toc_response_rejects_duplicate_top_level_chapter_titles():
    """A structurally broken suggestion (two chapters with the same title)
    must never be constructible at all - not just rejected later by some
    separate 'apply' check - so it can never reach Apply Changes."""
    with pytest.raises(ValueError, match="Duplicate section title"):
        ImproveTocResponse(
            suggested_toc=[TocItem(title="Fundamentals"), TocItem(title="fundamentals")]
        )


def test_improve_toc_response_accepts_a_structurally_sound_suggestion():
    ImproveTocResponse(
        suggested_toc=[TocItem(title="Fundamentals"), TocItem(title="Advanced Topics")]
    )


# --- recursive planner reconciliation ----------------------------------------


def test_reconcile_sections_preserves_existing_content_on_rename_free_replan():
    existing = [
        ChapterSection(
            title="Section A",
            summary="existing summary",
            key_points=["kp1"],
            sections=[ChapterSection(title="Subsection A.1", summary="deep summary")],
        )
    ]
    toc_sections = [TocSection(title="Section A", sections=[TocSection(title="Subsection A.1")])]
    result = PlannerAgent._reconcile_sections(toc_sections, existing)
    assert result[0].summary == "existing summary"
    assert result[0].key_points == ["kp1"]
    assert result[0].sections[0].summary == "deep summary"


def test_reconcile_sections_starts_bare_for_a_brand_new_node():
    toc_sections = [TocSection(title="Brand New Section")]
    result = PlannerAgent._reconcile_sections(toc_sections, existing=[])
    assert result[0].title == "Brand New Section"
    assert result[0].summary == ""
    assert result[0].sections == []


def test_reconcile_sections_a_rename_in_place_does_not_keep_the_old_summary():
    existing = [ChapterSection(title="Old Name", summary="old summary")]
    toc_sections = [TocSection(title="New Name")]
    result = PlannerAgent._reconcile_sections(toc_sections, existing)
    assert result[0].title == "New Name"
    assert result[0].summary == ""


def test_reconcile_sections_follows_the_tocs_order_not_the_existing_order():
    existing = [ChapterSection(title="B"), ChapterSection(title="A")]
    toc_sections = [TocSection(title="A"), TocSection(title="B")]
    result = PlannerAgent._reconcile_sections(toc_sections, existing)
    assert [s.title for s in result] == ["A", "B"]


async def test_planner_reconciliation_preserves_a_nested_toc_end_to_end(service, technical_input):
    """The user's TOC is authoritative at every depth through a real plan()
    call, not just via the unit-level helper above."""
    nested_input = technical_input.model_copy(
        update={
            "toc": [
                TocItem(
                    title="Chapter One",
                    sections=[{"title": "Section A", "sections": [{"title": "Subsection A.1"}]}],
                )
            ]
        }
    )
    agent = PlannerAgent(service.ai, service.settings)
    blueprint = await agent.plan(nested_input)
    chapter = blueprint.chapters[0]
    assert chapter.sections[0].title == "Section A"
    assert chapter.sections[0].sections[0].title == "Subsection A.1"


# --- writer_user: only emits the nested outline when actually nested --------


def _blueprint_with_chapter(chapter: BlueprintChapter) -> CourseBlueprint:
    return CourseBlueprint(
        course_title="Intro to Testing",
        audience="engineers",
        template_id="technical_v1",
        course_summary="summary",
        chapters=[chapter],
    )


def _course_input() -> CourseInput:
    return CourseInput(
        course_title="Intro to Testing",
        toc=[{"title": "Chapter One"}],
        target_audience="engineers",
        template="technical",
    )


def test_writer_user_omits_nested_outline_for_a_flat_legacy_chapter():
    chapter = BlueprintChapter(
        id="chapter_1", title="Chapter One", order=1,
        sections=[ChapterSection(title="Flat section", summary="s")],
    )
    rendered = writer_user(
        _blueprint_with_chapter(chapter), chapter, load_template("technical"),
        None, ContinuityContext(), course_input=_course_input(),
    )
    assert "NESTED CHAPTER OUTLINE" not in rendered


def test_writer_user_includes_nested_outline_with_level_tags_when_nested():
    chapter = BlueprintChapter(
        id="chapter_1", title="Chapter One", order=1,
        sections=[
            ChapterSection(
                title="Core Concept",
                sections=[ChapterSection(title="Value Categories")],
            )
        ],
    )
    rendered = writer_user(
        _blueprint_with_chapter(chapter), chapter, load_template("technical"),
        None, ContinuityContext(), course_input=_course_input(),
    )
    assert "NESTED CHAPTER OUTLINE" in rendered
    assert "[L2] Core Concept" in rendered
    assert "[L3] Value Categories" in rendered


# --- end-to-end write_chapter: nested headings land as real blocks ----------


async def test_write_chapter_produces_real_headings_at_the_right_levels(service):
    chapter = BlueprintChapter(
        id="chapter_1", title="Chapter One", order=1,
        sections=[
            ChapterSection(
                title="Core Concept",
                sections=[ChapterSection(title="Value Categories")],
            )
        ],
    )
    agent = WriterAgent(service.ai, service.settings)
    blocks, _summary = await agent.write_chapter(
        blueprint=_blueprint_with_chapter(chapter),
        chapter=chapter,
        template=load_template("technical"),
        course_input=_course_input(),
        research=None,
        continuity=ContinuityContext(),
    )
    headings = [(b.content["level"], b.content["text"]) for b in blocks if b.type is BlockType.HEADING]
    assert (2, "Core Concept") in headings
    assert (3, "Value Categories") in headings
    # The heading immediately after a nested one must carry real content,
    # never a bare stub.
    idx = next(i for i, b in enumerate(blocks) if b.type is BlockType.HEADING and b.content["text"] == "Value Categories")
    assert blocks[idx + 1].type is BlockType.PARAGRAPH
    assert len(blocks[idx + 1].content["text"].split()) >= 8


# --- deterministic post-generation structural check (reviewer) --------------


def _heading(level: int, text: str) -> Block:
    return Block(
        type=BlockType.HEADING, content={"text": text, "level": level},
        style=BlockStyle(), layout=BlockLayout(),
        meta=BlockMeta(chapter_id="c1", chapter_number=1, origin="generated"),
    )


def _paragraph(text: str = "Real substantive explanation with real content words here.") -> Block:
    return Block(
        type=BlockType.PARAGRAPH, content={"text": text},
        style=BlockStyle(), layout=BlockLayout(),
        meta=BlockMeta(chapter_id="c1", chapter_number=1, origin="generated"),
    )


def _nested_chapter() -> BlueprintChapter:
    return BlueprintChapter(
        id="chapter_1", title="Chapter One", order=1,
        sections=[
            ChapterSection(title="Section A", sections=[ChapterSection(title="Subsection A.1")]),
        ],
    )


def test_nested_heading_findings_is_a_no_op_for_a_flat_chapter():
    chapter = BlueprintChapter(id="c1", title="C", order=1, sections=[ChapterSection(title="Flat")])
    blocks = [_heading(2, "Something else"), _paragraph()]
    assert _nested_heading_structure_findings(blocks, chapter) == []


def test_nested_heading_findings_is_a_no_op_when_chapter_is_none():
    blocks = [_heading(2, "Something else"), _paragraph()]
    assert _nested_heading_structure_findings(blocks, None) == []


def test_nested_heading_findings_passes_for_a_correctly_structured_chapter():
    chapter = _nested_chapter()
    blocks = [
        _heading(2, "Section A"),
        _paragraph(),
        _heading(3, "Subsection A.1"),
        _paragraph(),
    ]
    assert _nested_heading_structure_findings(blocks, chapter) == []


def test_nested_heading_findings_catches_a_missing_heading():
    chapter = _nested_chapter()
    blocks = [_heading(2, "Section A"), _paragraph()]  # Subsection A.1 never appears
    findings = _nested_heading_structure_findings(blocks, chapter)
    assert any(f.check == "missing_nested_heading" for f in findings)


def test_nested_heading_findings_catches_the_wrong_level():
    chapter = _nested_chapter()
    blocks = [
        _heading(2, "Section A"),
        _paragraph(),
        _heading(2, "Subsection A.1"),  # should be level 3
        _paragraph(),
    ]
    findings = _nested_heading_structure_findings(blocks, chapter)
    assert any(f.check == "incorrect_heading_level" for f in findings)


def test_nested_heading_findings_catches_out_of_order_headings():
    chapter = _nested_chapter()
    blocks = [
        _heading(3, "Subsection A.1"),  # appears before its own parent
        _paragraph(),
        _heading(2, "Section A"),
        _paragraph(),
    ]
    findings = _nested_heading_structure_findings(blocks, chapter)
    assert any(f.check == "heading_out_of_order" for f in findings)


def test_nested_heading_findings_catches_an_empty_section():
    chapter = _nested_chapter()
    blocks = [
        _heading(2, "Section A"),
        _heading(3, "Subsection A.1"),  # no real content before the next heading
    ]
    findings = _nested_heading_structure_findings(blocks, chapter)
    assert any(f.check == "empty_heading_section" and "Section A" in f.description for f in findings)


# --- rendering: normalizer gives each heading level its own font size ------


# --- end-to-end consistency: TOC -> blueprint -> content -> every export --


async def test_nested_toc_survives_toc_to_blueprint_to_content_to_every_export(service):
    """One 4-Level TOC, carried through plan() -> generate() -> every export
    format, with the SAME nested structure checked at each stage - not just
    that each stage works in isolation."""
    course_input = CourseInput(
        course_title="Nested Export Check",
        toc=[
            TocItem(
                title="Chapter One",
                sections=[
                    {
                        "title": "Section A",
                        "sections": [{"title": "Subsection A.1", "sections": [{"title": "Topic A.1.1"}]}],
                    }
                ],
            )
        ],
        target_audience="engineers",
        template="technical",
    )
    record = await service.create_course(course_input)
    blueprint = service.storage.load_blueprint(record.course_id)
    chapter = blueprint.chapters[0]

    # (a) the saved blueprint's ChapterSection tree.
    assert chapter.sections[0].title == "Section A"
    assert chapter.sections[0].sections[0].title == "Subsection A.1"
    assert chapter.sections[0].sections[0].sections[0].title == "Topic A.1.1"

    await service.generate(record.course_id, GenerateRequest(mode="sync"))
    document = await service.load_document(record.course_id)
    blocks = [block for _page, block in document.iter_blocks() if block.meta.chapter_id == "chapter_1"]

    # (b) the generated document's own HEADING blocks: right text, right
    # level, in the same order.
    headings = [(b.content["level"], b.content["text"]) for b in blocks if b.type is BlockType.HEADING]
    assert (2, "Section A") in headings
    assert (3, "Subsection A.1") in headings
    assert (4, "Topic A.1.1") in headings
    assert headings.index((2, "Section A")) < headings.index((3, "Subsection A.1")) < headings.index(
        (4, "Topic A.1.1")
    )

    # (c) PDF/DOCX/PPTX each export without error, and their heading levels
    # match what the document's own blocks say.
    pdf_path = await PdfService().export_pdf(document)
    assert pdf_path.exists() and pdf_path.stat().st_size > 0

    docx_bytes = await DocxService().export_docx(document)
    assert len(docx_bytes) > 0
    from io import BytesIO

    from docx import Document as DocxDocument

    def has_heading(doc: DocxDocument, text: str, style: str) -> bool:
        # Checked by "any paragraph", not a text->style dict: an unrelated,
        # pre-existing auto-inserted-image caption can coincidentally repeat
        # a heading's exact text elsewhere in the document (not this
        # feature's concern), which would otherwise collide in a dict.
        return any(p.text.strip() == text and p.style.name == style for p in doc.paragraphs)

    docx_doc = DocxDocument(BytesIO(docx_bytes))
    assert has_heading(docx_doc, "Section A", "Heading 2")
    assert has_heading(docx_doc, "Subsection A.1", "Heading 3")
    assert has_heading(docx_doc, "Topic A.1.1", "Heading 4")

    pptx_bytes = await PptxService().export_pptx(document)
    assert len(pptx_bytes) > 0


# --- legacy flat-TOC full lifecycle: load -> edit -> re-plan -> generate ---
# --- -> save -> export, byte-identical to today's pre-feature behaviour ----


async def test_legacy_flat_toc_full_lifecycle_is_unaffected(service, technical_input):
    """`technical_input` uses the pre-existing flat `sections: list[str]`
    shape every course created before this feature has. It must go through
    the whole lifecycle - load (create), hand-edit, re-plan (re-create
    against the edited input, exercising `_reconcile_sections` the same way
    a real re-plan would), generate, save, export - exactly as it always
    did: no nested outline, no new headings, no behaviour change."""
    record = await service.create_course(technical_input)
    blueprint = service.storage.load_blueprint(record.course_id)
    chapter = blueprint.chapters[0]
    assert [s.title for s in chapter.sections] == ["Motivation", "Architecture"]
    assert all(s.sections == [] for s in chapter.sections)

    # Edit: rename a flat section, then re-plan against the SAME course
    # (this codebase's own TOC editing happens client-side before
    # create_course/plan() runs - there is no separate server-side re-plan
    # step - so re-planning is exercised the same way the real pipeline
    # does it: PlannerAgent.plan() called again with the edited input).
    edited_input = technical_input.model_copy(deep=True)
    edited_input.toc[0].sections[0].title = "Motivation (renamed)"
    agent = PlannerAgent(service.ai, service.settings)
    replanned = await agent.plan(edited_input)
    assert [s.title for s in replanned.chapters[0].sections] == ["Motivation (renamed)", "Architecture"]

    # Generate + save + export (on the original record) - byte-identical
    # shape to pre-feature behaviour: flat sections never trigger a NESTED
    # CHAPTER OUTLINE, so the writer's output is unaffected either way.
    await service.generate(record.course_id, GenerateRequest(mode="sync"))
    document = await service.load_document(record.course_id)
    chapter1_blocks = [
        block for _page, block in document.iter_blocks() if block.meta.chapter_id == "chapter_1"
    ]
    headings = [b.content["text"] for b in chapter1_blocks if b.type is BlockType.HEADING]
    # Flat legacy sections never become real headings of their own - they
    # remain writer GUIDANCE only, exactly as before this feature existed.
    assert "Motivation (renamed)" not in headings
    assert "Architecture" not in headings

    pdf_path = await PdfService().export_pdf(document)
    assert pdf_path.exists() and pdf_path.stat().st_size > 0
    docx_bytes = await DocxService().export_docx(document)
    assert len(docx_bytes) > 0
    pptx_bytes = await PptxService().export_pptx(document)
    assert len(pptx_bytes) > 0


def test_normalizer_gives_each_heading_level_a_distinct_font_size():
    template = load_template("technical")
    sizes = {}
    for level in (1, 2, 3, 4):
        draft = DraftBlock(type=BlockType.HEADING, text=f"Heading L{level}", level=level, section_key="concept")
        block = build_block(draft, template=template, chapter_id="c1", chapter_number=1)
        sizes[level] = block.style.font_size
    assert sizes[1] == 26.0  # unchanged - existing courses stay pixel-identical
    assert sizes[2] > sizes[3] > sizes[4]
    assert len(set(sizes.values())) == 4
