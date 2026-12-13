#!/usr/bin/env python
"""One-off: generate a real "LangChain" course end-to-end (real OpenAI calls,
file-based storage, no Postgres needed), scan every diagram/smart-art block
it produced for render-QA issues, and export the finished course to PDF.

    python scripts/generate_langchain_course.py
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent.parent / ".env")

os.environ.setdefault("USE_DATABASE", "false")
os.environ.setdefault("MAX_REVIEW_REVISIONS", "1")
os.environ.setdefault("REQUIRE_OUTLINE_APPROVAL", "false")
os.environ.setdefault("LOG_LEVEL", "INFO")

from app.schemas.course import CourseInput, GenerateRequest  # noqa: E402
from app.services import course_service  # noqa: E402
from app.services.document_service import get_document_service  # noqa: E402
from app.schemas.blocks import BlockType  # noqa: E402
from app.services.diagram_render_qa import validate_rendered_svg  # noqa: E402

WORKLOAD = CourseInput(
    course_title="Lang Chain",
    toc=[
        {
            "title": "LLM Fundamentals",
            "sections": ["How LLMs work", "Choosing and evaluating LLMs"],
        },
        {
            "title": "LangChain Primitives in Practice",
            "sections": [
                "Chains and agents",
                "Memory, retrievers and tools",
                "Deployment and governance",
            ],
        },
    ],
    target_audience="Advanced practitioners seeking expert-level depth and nuance.",
    dos=["Use concrete, realistic workplace scenarios and job aids"],
    donts=["No unverified claims about specific LLM vendor pricing"],
    template="technical",
)


async def main() -> None:
    svc = course_service.get_course_service()
    print(f"Creating course '{WORKLOAD.course_title}'...")
    record = await svc.create_course(WORKLOAD)
    course_id = record.course_id
    print(f"course_id = {course_id}")

    print("Generating (sync, real OpenAI calls - this will take a while)...")
    result = await svc.generate(course_id, GenerateRequest(mode="sync", build_document=True))
    print(f"Generation finished: images_generated={result.images_generated} timings={result.timings}")

    record = await svc.get_course_record(course_id)
    doc_service = get_document_service()
    document = await doc_service.load(record.document_id)

    diagram_issues: list[tuple[str, str, list]] = []
    total_diagrams = 0
    for _page, block in document.iter_blocks():
        if block.type is not BlockType.IMAGE:
            continue
        kind = block.content.get("kind")
        if kind == "diagram":
            total_diagrams += 1
            relative_path = block.content.get("path")
            diagram_kind = (block.content.get("spec") or {}).get("kind", "?")
            if not relative_path:
                diagram_issues.append((block.id, diagram_kind, ["NO SVG RENDERED (no 'path' on block)"]))
                continue
            abs_path = svc.storage.asset_abs_path(course_id, relative_path)
            if not abs_path.exists():
                diagram_issues.append((block.id, diagram_kind, [f"asset file missing: {abs_path}"]))
                continue
            svg_bytes = abs_path.read_bytes()
            issues = validate_rendered_svg(svg_bytes, kind=diagram_kind)
            if issues:
                diagram_issues.append((block.id, diagram_kind, issues))
        elif kind == "concept_experience":
            total_diagrams += 1

    print(f"\nTotal diagram/concept_experience blocks: {total_diagrams}")
    print(f"Blocks with QA issues: {len(diagram_issues)}")
    for block_id, diagram_kind, issues in diagram_issues:
        print(f"  block={block_id} kind={diagram_kind}")
        for issue in issues:
            print(f"    - {issue}")

    print("\nExporting PDF...")
    pdf_path, _document = await doc_service.export_pdf(record.document_id)
    print(f"PDF written to: {pdf_path}")


if __name__ == "__main__":
    asyncio.run(main())
