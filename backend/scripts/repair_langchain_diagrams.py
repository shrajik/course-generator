#!/usr/bin/env python
"""One-off: give the 2 diagram blocks withheld during the "Lang Chain" course
generation run (crs_1635d6f19c1e) one more repair attempt now that the
Azure OpenAI rate-limit storm that run hit throughout has had time to clear,
using the exact same `repair_withheld_diagrams` pass the normal generation
pipeline already runs once at the end - never a separate/parallel path.

    python scripts/repair_langchain_diagrams.py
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
os.environ.setdefault("LOG_LEVEL", "INFO")

from app.course.templates.registry import load_template  # noqa: E402
from app.services.diagram_render_qa import validate_rendered_svg  # noqa: E402
from app.services.diagram_repair import repair_withheld_diagrams  # noqa: E402
from app.services.document_service import get_document_service  # noqa: E402
from app.services.storage_service import get_storage  # noqa: E402
from app.schemas.blocks import BlockType  # noqa: E402

COURSE_ID = "crs_1635d6f19c1e"


async def main() -> None:
    storage = get_storage()
    doc_service = get_document_service()
    record = storage.load_course(COURSE_ID)
    document = storage.load_document(COURSE_ID)
    template = load_template(record.input.template)

    print("Attempting repair for withheld diagram blocks...")
    warnings = await repair_withheld_diagrams(
        document,
        template,
        images=doc_service.images,
        course_title=record.input.course_title,
    )
    for w in warnings:
        print("  STILL WITHHELD:", w)
    if not warnings:
        print("  All targeted blocks repaired (or none needed repair).")

    storage.save_document(document)

    print("\nRe-scanning all diagram blocks...")
    diagram_issues = []
    total = 0
    for _page, block in document.iter_blocks():
        if block.type is not BlockType.IMAGE:
            continue
        kind = block.content.get("kind")
        if kind != "diagram":
            continue
        total += 1
        relative_path = block.content.get("path")
        diagram_kind = (block.content.get("spec") or {}).get("kind", "?")
        if not relative_path:
            diagram_issues.append((block.id, diagram_kind, ["NO SVG RENDERED (no 'path' on block)"]))
            continue
        abs_path = storage.asset_abs_path(COURSE_ID, relative_path)
        if not abs_path.exists():
            diagram_issues.append((block.id, diagram_kind, [f"asset file missing: {abs_path}"]))
            continue
        issues = validate_rendered_svg(abs_path.read_bytes(), kind=diagram_kind)
        if issues:
            diagram_issues.append((block.id, diagram_kind, issues))

    print(f"Total diagram blocks: {total}")
    print(f"Blocks with QA issues: {len(diagram_issues)}")
    for block_id, diagram_kind, issues in diagram_issues:
        print(f"  block={block_id} kind={diagram_kind}")
        for issue in issues:
            print(f"    - {issue}")

    print("\nRe-exporting PDF...")
    pdf_path, _document = await doc_service.export_pdf(record.document_id)
    print(f"PDF written to: {pdf_path}")


if __name__ == "__main__":
    asyncio.run(main())
