#!/usr/bin/env python
"""One-off: force every `diagram` block in the "Lang Chain" course
(crs_1635d6f19c1e) to re-render through the CURRENT renderer code (picking
up the `_layout_standard_flowchart` side-connector overlap fix), by feeding
each block's own existing spec back through the same `update_visual_spec`
path the "Edit Visuals" flowchart editor already uses - no AI call, pure
re-render - then re-scans every diagram for QA issues and re-exports the PDF.

    python scripts/rerender_langchain_diagrams.py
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

from app.services.diagram_render_qa import validate_rendered_svg  # noqa: E402
from app.services.document_service import get_document_service  # noqa: E402
from app.services.storage_service import get_storage  # noqa: E402
from app.schemas.blocks import BlockType  # noqa: E402

COURSE_ID = "crs_1635d6f19c1e"


async def main() -> None:
    storage = get_storage()
    doc_service = get_document_service()
    record = storage.load_course(COURSE_ID)
    document_id = record.document_id

    document = storage.load_document(COURSE_ID)
    diagram_block_ids = [
        block.id
        for _page, block in document.iter_blocks()
        if block.content.get("kind") == "diagram" and block.content.get("spec")
    ]
    print(f"Re-rendering {len(diagram_block_ids)} diagram block(s)...")
    for block_id in diagram_block_ids:
        document = storage.load_document(COURSE_ID)
        found = document.find_block(block_id)
        if found is None:
            continue
        _, block = found
        spec_dict = block.content.get("spec")
        try:
            await doc_service.update_visual_spec(document_id, block_id, spec_dict)
            print(f"  ok: {block_id}")
        except Exception as exc:  # noqa: BLE001
            print(f"  FAILED: {block_id}: {exc}")

    print("\nRe-scanning all diagram blocks...")
    document = storage.load_document(COURSE_ID)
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
    pdf_path, _document = await doc_service.export_pdf(document_id)
    print(f"PDF written to: {pdf_path}")


if __name__ == "__main__":
    asyncio.run(main())
