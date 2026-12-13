"""One-off: regenerate exactly the 4 blocks flagged by the user's latest
review (comparison table, 2 oversized/pale data_flow_diagrams, the
still-withheld canary-rollout flow_chart) so they pick up this session's
newly-added fixes (comparison entity cap, DFD node cap + dark colours,
DFD pure-chain requirement, null-string coercion). Real OpenAI calls."""
import asyncio
import sys

sys.path.insert(0, ".")

from app.course.document.builder import reflow_document
from app.course.templates.registry import ensure_template_loaded, load_template
from app.services.document_service import DocumentService
from app.services.storage_service import get_storage

TARGET_BLOCK_IDS = [
    "block_777c83c4b8e9",  # comparison table, 10 entities
    "block_b68f3fb2e7ad",  # data_flow_diagram, 12 nodes, tiny pale circles
    "block_9888a27e4ec6",  # data_flow_diagram, oversized chain
    "block_30dfc1e4a48a",  # still-withheld flow_chart (canary rollout)
]


async def main() -> None:
    storage = get_storage()
    document_id = "doc_1635d6f19c1e"
    svc = DocumentService(storage=storage)
    document = await svc.load(document_id)
    await ensure_template_loaded(document.template_id)
    template = load_template(document.template_id)

    regenerated = await svc.images.generate_missing(
        document=document, template=template, only_block_ids=TARGET_BLOCK_IDS, force=True,
    )
    print("regenerated:", regenerated)

    failed = [
        block.id for _, block in document.iter_blocks()
        if block.id in TARGET_BLOCK_IDS and block.content.get("error")
    ]
    print("failed:", failed)
    for block_id in TARGET_BLOCK_IDS:
        for _, block in document.iter_blocks():
            if block.id == block_id:
                print(block_id, "kind=", block.content.get("kind"), "error=", block.content.get("error"))

    reflow_document(document, template)
    await svc._save_document(document)
    print("saved, version=", document.version)


if __name__ == "__main__":
    asyncio.run(main())
