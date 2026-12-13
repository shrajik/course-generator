"""Course-level withheld-diagram repair - app.services.diagram_repair.
Mirrors test_diagram_diversity.py's own shape for the pure-logic/bounding
behaviour: a stub `images`-like object (only `.diagrams.generate_for_block`
is ever called by this module), no real AI/network. The genuine "repair_
feedback actually reaches the model" proof lives in test_diagrams.py
(`test_repair_feedback_reaches_the_very_first_generation_attempt`), since
that needs the real generate_for_block/service pipeline this module only
calls, never re-implements."""

from __future__ import annotations

from app.course.templates.registry import load_template
from app.schemas.blocks import BlockType
from app.schemas.document import Block, BlockLayout, BlockMeta, CourseDocument, DocumentMeta, Page
from app.services.diagram_repair import (
    MAX_REPAIR_DIAGRAMS,
    _repair_feedback,
    _withheld_diagram_blocks,
    repair_withheld_diagrams,
)
from app.services.quality_framework import visual_qa_finding_entries

_TEMPLATE = load_template("technical")


def _withheld_block(block_id: str, *, detail: str = "This diagram is off topic.") -> Block:
    content = {
        "kind": "diagram",
        "purpose": "Explain the pipeline",
        "prompt": "Four sequential stages",
        "path": None,
        "generated": False,
        "omitted_after_qa_failure": True,
        "visual_qa_findings": visual_qa_finding_entries(
            [("off_topic", detail, False)], resolution="image_withheld_after_qa_failure"
        ),
    }
    return Block(
        id=block_id, type=BlockType.IMAGE, content=content,
        layout=BlockLayout(x=64, y=100, width=666, height=40),
        meta=BlockMeta(chapter_id="ch1"),
    )


def _generated_block(block_id: str) -> Block:
    content = {
        "kind": "diagram", "purpose": "Explain the pipeline", "prompt": "Four stages",
        "path": "x.svg", "generated": True,
    }
    return Block(
        id=block_id, type=BlockType.IMAGE, content=content,
        layout=BlockLayout(x=64, y=100, width=666, height=300),
        meta=BlockMeta(chapter_id="ch1"),
    )


def _document(blocks: list[Block]) -> CourseDocument:
    return CourseDocument(
        document_id="d", course_id="c", course_title="T", template_id="technical_v1",
        meta=DocumentMeta(), pages=[Page(blocks=blocks)],
    )


class _StubDiagrams:
    """Only `.generate_for_block` is ever called by `repair_withheld_
    diagrams` - mirrors the real `DiagramService.generate_for_block`'s
    contract of mutating `block.content` in place, never its return value
    (the repair module reads `omitted_after_qa_failure` off the block
    afterwards, exactly like the real caller must - see that module's own
    docstring on why)."""

    def __init__(self, *, fix: bool):
        self.fix = fix
        self.calls: list[str] = []
        self.repair_feedback_seen: dict[str, str] = {}

    async def generate_for_block(self, *, block, repair_feedback="", **_kwargs):
        self.calls.append(block.id)
        self.repair_feedback_seen[block.id] = repair_feedback
        if self.fix:
            block.content = {
                **block.content, "path": "repaired.svg", "generated": True,
                "omitted_after_qa_failure": False,
            }


class _StubImages:
    def __init__(self, *, fix: bool = True):
        self.diagrams = _StubDiagrams(fix=fix)


async def test_no_withheld_blocks_is_a_zero_call_noop():
    document = _document([_generated_block("b0")])
    images = _StubImages()
    warnings = await repair_withheld_diagrams(document, _TEMPLATE, images=images, course_title="T")
    assert warnings == []
    assert images.diagrams.calls == []


async def test_a_withheld_block_that_is_successfully_repaired_produces_no_warning():
    block = _withheld_block("b0")
    document = _document([block])
    images = _StubImages(fix=True)
    warnings = await repair_withheld_diagrams(document, _TEMPLATE, images=images, course_title="T")
    assert warnings == []
    assert images.diagrams.calls == ["b0"]
    assert block.content["omitted_after_qa_failure"] is False
    assert block.content["path"] == "repaired.svg"


async def test_a_block_still_withheld_after_repair_is_reported_by_name_and_stays_withheld():
    block = _withheld_block("b0")
    document = _document([block])
    images = _StubImages(fix=False)
    warnings = await repair_withheld_diagrams(document, _TEMPLATE, images=images, course_title="T")
    assert len(warnings) == 1
    assert "b0" in warnings[0]
    # Never forced through just to avoid a blank space - a still-failing
    # repair leaves the original withhold decision exactly as it was.
    assert block.content["omitted_after_qa_failure"] is True
    assert block.content["path"] is None


async def test_the_repair_pass_is_bounded_and_never_exceeds_the_cap():
    blocks = [_withheld_block(f"b{i}") for i in range(MAX_REPAIR_DIAGRAMS + 3)]
    document = _document(blocks)
    images = _StubImages(fix=True)
    warnings = await repair_withheld_diagrams(document, _TEMPLATE, images=images, course_title="T")
    assert len(images.diagrams.calls) == MAX_REPAIR_DIAGRAMS
    assert warnings == []


async def test_one_blocks_repair_exception_never_stops_the_rest():
    class _FlakyDiagrams(_StubDiagrams):
        async def generate_for_block(self, *, block, repair_feedback="", **kwargs):
            if block.id == "b0":
                raise RuntimeError("boom")
            await super().generate_for_block(block=block, repair_feedback=repair_feedback, **kwargs)

    block0 = _withheld_block("b0")
    block1 = _withheld_block("b1")
    document = _document([block0, block1])
    images = _StubImages(fix=True)
    images.diagrams = _FlakyDiagrams(fix=True)

    warnings = await repair_withheld_diagrams(document, _TEMPLATE, images=images, course_title="T")

    assert block1.content["omitted_after_qa_failure"] is False  # b1's repair still ran and succeeded
    # b0's exception is logged, never raised - its ORIGINAL withhold finding
    # (untouched, still on the block) is what a reviewer sees; this module
    # doesn't invent a second, redundant warning on top of it.
    assert block0.content["omitted_after_qa_failure"] is True
    assert warnings == []


async def test_only_diagram_kind_blocks_with_no_path_and_a_real_withhold_marker_are_targeted():
    withheld = _withheld_block("b0")
    already_generated = _generated_block("b1")
    non_diagram_withheld = Block(
        id="b2", type=BlockType.IMAGE,
        content={"kind": "illustration", "path": None, "omitted_after_qa_failure": True},
    )
    not_actually_withheld = Block(
        id="b3", type=BlockType.IMAGE, content={"kind": "diagram", "path": None},
    )
    document = _document([withheld, already_generated, non_diagram_withheld, not_actually_withheld])
    assert [b.id for b in _withheld_diagram_blocks(document)] == ["b0"]


def test_repair_feedback_includes_the_specific_reason_and_asks_for_a_genuine_fix():
    block = _withheld_block("b0", detail="This diagram's labels don't describe the requested topic.")
    feedback = _repair_feedback(block)
    assert "This diagram's labels don't describe the requested topic." in feedback
    assert "do not simply repeat" in feedback.lower()


def test_repair_feedback_falls_back_to_a_generic_reason_when_no_findings_exist():
    block = _withheld_block("b0")
    block.content["visual_qa_findings"] = []
    feedback = _repair_feedback(block)
    assert "did not meet this course's quality requirements" in feedback
