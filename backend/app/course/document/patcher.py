"""Apply validated patches to a Course Document."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.core.ids import block_id as new_block_id
from app.core.ids import utc_now_iso
from app.core.logging import get_logger
from app.course.document.builder import reflow_document
from app.schemas.blocks import BlockType, merge_content, validate_content
from app.schemas.diagram import DiagramSpec
from app.schemas.document import Block, BlockLayout, BlockMeta, BlockStyle, CourseDocument
from app.schemas.patch import DocumentPatch
from app.schemas.template import CourseTemplate

# A `diagram`/`concept_experience` IMAGE block is the only kind with a real,
# re-renderable structured spec behind it (nodes/edges/labels/text_size) -
# mirrors DocumentService._EDITABLE_KINDS, the manual "Edit diagram"/"Edit
# visual" modal's own restriction. Kept as a separate literal rather than
# imported from there: app.services.document_service already imports this
# module, so the reverse import would be circular.
_VISUAL_SPEC_EDITABLE_KINDS = ("concept_experience", "diagram")

log = get_logger(__name__)


@dataclass
class PatchResult:
    applied: list[str] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    images_to_generate: list[str] = field(default_factory=list)
    # `update_visual_spec` queues its validated spec here rather than
    # rendering immediately: rendering needs storage I/O (saving the new
    # SVG/HTML asset) this module deliberately never does itself - same
    # "validate now, do the real work in the caller" split `images_to_
    # generate` above already established for `replace_image`. The caller
    # (DocumentService.ai_edit) renders each one with the exact same
    # deterministic path the manual visual-spec editor uses.
    visual_specs_to_apply: dict[str, DiagramSpec] = field(default_factory=dict)
    # Per-block_id list of content keys whose VALUE actually changed for an
    # `update_block` operation - distinct from `applied`, which only records
    # that the operation ran. A real, confirmed bug this closes: a block
    # with more than one text-bearing field (e.g. ListContent's `items` and
    # `intro`) can have its patch touch only one of them while the model's
    # `reasoning`/the chat reply still says the whole block was "updated" -
    # this gives the caller the real, specific diff instead of a blanket
    # success signal. Only populated for blocks whose content actually
    # changed; a block absent from this dict had no content-key change
    # (e.g. the operation only touched style/layout, or the patched value
    # equalled the existing one).
    changed_fields: dict[str, list[str]] = field(default_factory=dict)

    @property
    def changed(self) -> bool:
        return bool(self.applied)


def _reject(result: PatchResult, operation: Any, reason: str) -> None:
    log.warning("Rejected %s: %s", getattr(operation, "type", "?"), reason)
    result.rejected.append(
        {
            "type": getattr(operation, "type", "unknown"),
            "block_id": getattr(operation, "block_id", None),
            "reason": reason,
        }
    )


def _locate(document: CourseDocument, block_id: str) -> tuple[int, int] | None:
    for page_index, page in enumerate(document.pages):
        for block_index, block in enumerate(page.blocks):
            if block.id == block_id:
                return page_index, block_index
    return None


def _new_block_from_payload(
    payload: Any, template: CourseTemplate, reference: Block | None
) -> Block:
    block_type = BlockType(payload.type)
    style = {**template.style_for(block_type), **(payload.style or {})}
    meta = BlockMeta(origin="inserted", updated_at=utc_now_iso())
    if reference is not None:
        meta.chapter_id = reference.meta.chapter_id
        meta.chapter_number = reference.meta.chapter_number
        meta.section_key = reference.meta.section_key
    return Block(
        id=new_block_id(),
        type=block_type,
        content=validate_content(block_type, payload.content or {}),
        style=BlockStyle.model_validate(style),
        layout=BlockLayout(),
        meta=meta,
    )


def apply_patch(
    document: CourseDocument,
    patch: DocumentPatch,
    template: CourseTemplate,
    *,
    reflow: bool = True,
) -> PatchResult:
    """Apply every operation that is valid; report the rest. Mutates `document`."""
    result = PatchResult()

    for operation in patch.operations:
        op_type = operation.type
        try:
            if op_type == "update_block":
                located = _locate(document, operation.block_id)
                if located is None:
                    _reject(result, operation, "block not found")
                    continue
                page, index = located
                block = document.pages[page].blocks[index]
                if operation.content is not None:
                    old_content = block.content
                    new_content = merge_content(block.type, block.content, operation.content)
                    changed_keys = sorted(
                        key for key, value in new_content.items() if old_content.get(key) != value
                    )
                    if changed_keys:
                        result.changed_fields[block.id] = changed_keys
                    block.content = new_content
                if operation.style is not None:
                    block.style = BlockStyle.model_validate(
                        {**block.style.model_dump(exclude_none=True), **operation.style}
                    )
                if operation.layout is not None:
                    block.layout = BlockLayout.model_validate(
                        {**block.layout.model_dump(), **operation.layout}
                    )
                block.meta.origin = "edited"
                block.meta.updated_at = utc_now_iso()
                result.applied.append(f"update_block:{block.id}")

            elif op_type == "update_style":
                located = _locate(document, operation.block_id)
                if located is None:
                    _reject(result, operation, "block not found")
                    continue
                page, index = located
                block = document.pages[page].blocks[index]
                block.style = BlockStyle.model_validate(
                    {**block.style.model_dump(exclude_none=True), **operation.style}
                )
                block.meta.updated_at = utc_now_iso()
                result.applied.append(f"update_style:{block.id}")

            elif op_type == "update_visual_spec":
                located = _locate(document, operation.block_id)
                if located is None:
                    _reject(result, operation, "block not found")
                    continue
                page, index = located
                block = document.pages[page].blocks[index]
                kind = block.content.get("kind")
                if block.type is not BlockType.IMAGE or kind not in _VISUAL_SPEC_EDITABLE_KINDS:
                    _reject(result, operation, "block is not an editable diagram/concept visual")
                    continue
                try:
                    spec = DiagramSpec.model_validate(operation.spec)
                except Exception as exc:  # noqa: BLE001 - surfaced as a rejection, not a crash
                    _reject(result, operation, f"invalid visual spec: {exc}")
                    continue
                result.visual_specs_to_apply[block.id] = spec
                result.applied.append(f"update_visual_spec:{block.id}")

            elif op_type == "delete_block":
                located = _locate(document, operation.block_id)
                if located is None:
                    _reject(result, operation, "block not found")
                    continue
                page, index = located
                document.pages[page].blocks.pop(index)
                result.applied.append(f"delete_block:{operation.block_id}")

            elif op_type == "replace_block":
                located = _locate(document, operation.block_id)
                if located is None:
                    _reject(result, operation, "block not found")
                    continue
                page, index = located
                old = document.pages[page].blocks[index]
                replacement = _new_block_from_payload(operation.block, template, old)
                replacement.id = old.id  # keep the id stable for the editor UI
                replacement.meta.origin = "edited"
                document.pages[page].blocks[index] = replacement
                if replacement.type is BlockType.IMAGE and not replacement.content.get("path"):
                    result.images_to_generate.append(replacement.id)
                result.applied.append(f"replace_block:{replacement.id}")

            elif op_type == "insert_block":
                anchor_id = operation.after_block_id or operation.before_block_id
                if anchor_id:
                    located = _locate(document, anchor_id)
                    if located is None:
                        _reject(result, operation, "anchor block not found")
                        continue
                    page, index = located
                    reference = document.pages[page].blocks[index]
                    position = index + 1 if operation.after_block_id else index
                else:
                    target = document.page_by_number(operation.page_number or 0)
                    if target is None:
                        _reject(result, operation, "page_number not found")
                        continue
                    page = document.pages.index(target)
                    reference = target.blocks[-1] if target.blocks else None
                    position = len(target.blocks)
                block = _new_block_from_payload(operation.block, template, reference)
                document.pages[page].blocks.insert(position, block)
                if block.type is BlockType.IMAGE and not block.content.get("path"):
                    result.images_to_generate.append(block.id)
                result.applied.append(f"insert_block:{block.id}")

            elif op_type == "replace_image":
                located = _locate(document, operation.block_id)
                if located is None:
                    _reject(result, operation, "block not found")
                    continue
                page, index = located
                block = document.pages[page].blocks[index]
                if block.type is not BlockType.IMAGE:
                    _reject(result, operation, f"block is {block.type.value}, not an image")
                    continue
                # Raster illustration EDIT (not regenerate-from-scratch):
                # when the block is staying an "illustration" (never set for
                # a diagram/concept_experience, whose `path` is SVG/HTML, not
                # an editable raster source, and never for a KIND CHANGE,
                # whose old `path` belongs to a different kind entirely) and
                # already has a real image on disk, the existing `path` is
                # deliberately left UNTOUCHED here, not cleared - it is both
                # the source image ImageService._edit_illustration reads and
                # edits, AND the fallback that keeps showing the correct,
                # already-good picture if that edit ever fails (see that
                # function's own "never silently discard a working image"
                # contract). `_pending_edit` is the one signal that tells
                # ImageService this regeneration should be an EDIT, not a
                # fresh text-to-image generation.
                resulting_kind = operation.kind if operation.kind is not None else block.content.get("kind")
                wants_edit = (
                    block.content.get("kind") == "illustration"
                    and resulting_kind == "illustration"
                    and isinstance(block.content.get("path"), str)
                    and bool(block.content.get("path"))
                )
                update: dict = {"prompt": operation.prompt, "_pending_edit": wants_edit}
                if wants_edit:
                    update["error"] = None
                else:
                    # Root-cause fix: a `replace_image` that ISN'T an edit (no
                    # existing picture to edit, editing is off, or the kind
                    # changed) used to fall straight into ImageService's
                    # ordinary fresh-generation path, which checks Wikimedia
                    # Commons FIRST using generic chapter/section/purpose
                    # signals that never include this operation's own
                    # `prompt` - a real, confirmed complaint: the user types
                    # an exact description of what they want and the block
                    # comes back as an unrelated stock photo that happened to
                    # pass a loose relevance check, never having reached the
                    # AI model with their actual words at all. `_skip_
                    # wikimedia` is read once, right before ImageService's
                    # one shared illustration call site, and always cleared
                    # immediately after - a user's explicit replace request
                    # must always reach the model with their own prompt.
                    update.update({"path": None, "generated": False, "error": None, "_skip_wikimedia": True})
                if operation.caption is not None:
                    update["caption"] = operation.caption
                if operation.alt is not None:
                    update["alt"] = operation.alt
                if operation.kind is not None:
                    update["kind"] = operation.kind
                    # A block moving off "diagram"/"illustration" carries no
                    # shape/style anymore; a stale diagram_kind or
                    # illustration_style would otherwise persist unused in
                    # content and confuse anyone reading it later.
                    update["diagram_kind"] = (
                        operation.diagram_kind if operation.kind == "diagram" else ""
                    )
                    update["illustration_style"] = (
                        operation.illustration_style if operation.kind == "illustration" else ""
                    )
                else:
                    if operation.diagram_kind is not None:
                        update["diagram_kind"] = operation.diagram_kind
                    if operation.illustration_style is not None:
                        update["illustration_style"] = operation.illustration_style
                if operation.expected_labels is not None:
                    update["expected_labels"] = operation.expected_labels
                block.content = merge_content(block.type, block.content, update)
                block.meta.origin = "edited"
                block.meta.updated_at = utc_now_iso()
                result.images_to_generate.append(block.id)
                result.applied.append(f"replace_image:{block.id}")

            else:  # pragma: no cover - the union prevents this
                _reject(result, operation, "unsupported operation")

        except Exception as exc:  # noqa: BLE001 - one bad op must not kill the patch
            _reject(result, operation, f"{type(exc).__name__}: {exc}")

    if result.changed:
        if reflow:
            reflow_document(document, template)
        document.touch()
    return result
