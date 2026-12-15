"""`ai_edit` -> `update_visual_spec` end-to-end: a chat instruction that
should resize/relabel/recolor an EXISTING diagram's structured spec, routed
through the exact same zero-AI-call deterministic render the manual "Edit
diagram" modal uses (DocumentService.update_visual_spec), instead of a full
AI image regeneration (`replace_image`).

Root-cause fix for a real, confirmed client complaint: a chat instruction
asking only for a formatting/font-size improvement on an existing diagram
block produced a `replace_image` operation whose regeneration then failed
("1 image could not be generated") - the editor had no operation that could
reach the diagram's own spec at all. `EditorAgent.edit` is monkeypatched here
(mirrors this codebase's established pattern for isolating `ai_edit`'s own
behaviour from the real LLM call - see test_api.py's `test_ai_edit_restores_
the_previous_image_when_regeneration_totally_fails`), so these tests prove
DocumentService.ai_edit's OWN wiring of the operation, independent of
whether a real model reliably chooses it (that's EDITOR_SYSTEM's job,
covered separately in test_patch.py)."""

from __future__ import annotations

from app.schemas.blocks import BlockType
from app.schemas.document import Block, CourseDocument, DocumentMeta, Page
from app.schemas.patch import AiEditRequest, DocumentPatch


def _spec_dict(**overrides) -> dict:
    base = {
        "kind": "flow_chart",
        "nodes": [
            {"id": "n0", "label": "Authentication"},
            {"id": "n1", "label": "Authorization"},
        ],
        "edges": [{"source": "n0", "target": "n1", "label": ""}],
        "label_scale": 1.0,
    }
    base.update(overrides)
    return base


def _diagram_block(*, path: str, spec: dict) -> Block:
    return Block(
        id="block_diagram",
        type=BlockType.IMAGE,
        content={
            "kind": "diagram",
            "diagram_kind": "flow_chart",
            "purpose": "Explain the auth flow",
            "prompt": "a two-step auth flow",
            "caption": "",
            "path": path,
            "asset_id": path.rsplit("/", 1)[-1],
            "generated": True,
            "width": 666,
            "height": 300,
            "spec": spec,
        },
    )


async def _seeded_document(service, documents, technical_input, *, spec: dict | None = None):
    record = await service.create_course(technical_input, run_planner=False)
    initial_path = documents.storage.save_asset(record.course_id, b"<svg></svg>", extension="svg")
    document = CourseDocument(
        document_id=record.document_id,
        course_id=record.course_id,
        course_title=technical_input.course_title,
        template_id="technical_v1",
        meta=DocumentMeta(),
        pages=[
            Page(
                id="page_1",
                page_number=1,
                kind="content",
                blocks=[_diagram_block(path=initial_path, spec=spec or _spec_dict())],
            )
        ],
    )
    await documents.save(record.document_id, document)
    return record


async def test_ai_edit_applies_an_update_visual_spec_operation(
    service, documents, technical_input, monkeypatch
):
    record = await _seeded_document(service, documents, technical_input)
    edited_spec = _spec_dict(label_scale=1.25)

    async def fake_edit(**kwargs):
        return DocumentPatch(
            operations=[
                {"type": "update_visual_spec", "block_id": "block_diagram", "spec": edited_spec}
            ],
            reasoning="Increased label_scale per the instruction.",
        )

    monkeypatch.setattr(documents.editor, "edit", fake_edit)

    response = await documents.ai_edit(
        record.document_id,
        AiEditRequest(selected_block_ids=["block_diagram"], instruction="Make the text bigger"),
    )

    assert response.applied is True
    assert response.applied_operations == ["update_visual_spec:block_diagram"]
    assert response.visual_specs_failed == []

    updated = await documents.load(record.document_id)
    block = updated.find_block("block_diagram")[1]
    assert block.content["spec"]["label_scale"] == 1.25
    svg_bytes = documents.storage.asset_abs_path(record.course_id, block.content["path"]).read_bytes()
    assert b"Authentication" in svg_bytes


async def test_ai_edit_on_update_visual_spec_never_touches_storage_when_not_applied(
    service, documents, technical_input, monkeypatch
):
    record = await _seeded_document(service, documents, technical_input)

    async def fake_edit(**kwargs):
        return DocumentPatch(
            operations=[
                {
                    "type": "update_visual_spec",
                    "block_id": "block_diagram",
                    "spec": _spec_dict(label_scale=1.5),
                }
            ]
        )

    monkeypatch.setattr(documents.editor, "edit", fake_edit)

    response = await documents.ai_edit(
        record.document_id,
        AiEditRequest(
            selected_block_ids=["block_diagram"], instruction="Make the text bigger", apply=False
        ),
    )

    assert response.applied is False
    reloaded = await documents.load(record.document_id)
    block = reloaded.find_block("block_diagram")[1]
    assert block.content["spec"]["label_scale"] == 1.0


async def test_ai_edit_reports_a_visual_spec_render_failure_without_crashing(
    service, documents, technical_input, monkeypatch
):
    """A deterministic render failure (a real but rare possibility - e.g. a
    geometry edge case the renderer itself raises on) must be reported, not
    crash the request or silently corrupt the block's previous, working
    visual - same contract as `images_failed` for `replace_image`."""
    record = await _seeded_document(service, documents, technical_input)

    async def fake_edit(**kwargs):
        return DocumentPatch(
            operations=[
                {
                    "type": "update_visual_spec",
                    "block_id": "block_diagram",
                    "spec": _spec_dict(label_scale=1.25),
                }
            ]
        )

    monkeypatch.setattr(documents.editor, "edit", fake_edit)

    def boom(*args, **kwargs):
        raise ValueError("render exploded")

    monkeypatch.setattr(documents, "_render_and_apply_visual_spec", boom)

    response = await documents.ai_edit(
        record.document_id,
        AiEditRequest(selected_block_ids=["block_diagram"], instruction="Make the text bigger"),
    )

    assert response.visual_specs_failed == ["block_diagram"]
    reloaded = await documents.load(record.document_id)
    block = reloaded.find_block("block_diagram")[1]
    # The previous, working spec/asset is untouched - never left blank or
    # half-written by the failed render.
    assert block.content["spec"]["label_scale"] == 1.0
