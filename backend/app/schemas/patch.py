"""AI edit patches.

The editor agent must return operations, never a whole document. Every patch is
validated by Pydantic before it is applied.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.blocks import BlockType

_AI = ConfigDict(extra="ignore")


class NewBlock(BaseModel):
    """Payload for insert_block / replace_block."""

    model_config = _AI

    type: BlockType
    content: dict[str, Any] = Field(default_factory=dict)
    style: dict[str, Any] = Field(default_factory=dict)


class UpdateBlockOp(BaseModel):
    model_config = _AI

    type: Literal["update_block"] = "update_block"
    block_id: str
    content: dict[str, Any] | None = None
    style: dict[str, Any] | None = None
    layout: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> "UpdateBlockOp":
        if self.content is None and self.style is None and self.layout is None:
            raise ValueError("update_block requires at least one of content/style/layout")
        return self


class DeleteBlockOp(BaseModel):
    model_config = _AI

    type: Literal["delete_block"] = "delete_block"
    block_id: str


class InsertBlockOp(BaseModel):
    model_config = _AI

    type: Literal["insert_block"] = "insert_block"
    block: NewBlock
    after_block_id: str | None = None
    before_block_id: str | None = None
    page_number: int | None = None

    @model_validator(mode="after")
    def _anchor_required(self) -> "InsertBlockOp":
        if not any([self.after_block_id, self.before_block_id, self.page_number]):
            raise ValueError(
                "insert_block requires after_block_id, before_block_id or page_number"
            )
        return self


class ReplaceBlockOp(BaseModel):
    model_config = _AI

    type: Literal["replace_block"] = "replace_block"
    block_id: str
    block: NewBlock


class ReplaceImageOp(BaseModel):
    model_config = _AI

    type: Literal["replace_image"] = "replace_image"
    block_id: str
    prompt: str
    caption: str | None = None
    alt: str | None = None
    # When set, reclassifies the block (e.g. a stale "diagram" that should
    # now be "concept_experience") instead of just redrawing the same kind
    # with a new prompt - see EDITOR_SYSTEM's replace_image guidance.
    kind: str | None = None
    diagram_kind: str | None = None
    # "" | "textbook" - see ImageContent.illustration_style. Only meaningful
    # when the block ends up with kind == "illustration".
    illustration_style: str | None = None
    # The exact part-labels the regenerated image/diagram must show,
    # spelled correctly (see ImageService's own `expected_labels` QA gate).
    # Left unset keeps the block's existing labels untouched (the common
    # case: a correction fixes spacing/overlap/a wrong symbol, not what's
    # being labelled at all); set this only when the instruction itself is
    # about a label being wrong, missing or needing to be added/removed.
    expected_labels: list[str] | None = None


class UpdateStyleOp(BaseModel):
    model_config = _AI

    type: Literal["update_style"] = "update_style"
    block_id: str
    style: dict[str, Any]


PatchOperation = Annotated[
    Union[
        UpdateBlockOp,
        DeleteBlockOp,
        InsertBlockOp,
        ReplaceBlockOp,
        ReplaceImageOp,
        UpdateStyleOp,
    ],
    Field(discriminator="type"),
]

SUPPORTED_OPERATIONS = (
    "update_block",
    "delete_block",
    "insert_block",
    "replace_block",
    "replace_image",
    "update_style",
)


class DocumentPatch(BaseModel):
    model_config = ConfigDict(extra="allow")

    operations: list[PatchOperation] = Field(default_factory=list)
    reasoning: str = ""
    notes: str = ""


class AiEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    selected_block_ids: list[str] = Field(min_length=1)
    instruction: str = Field(min_length=1, max_length=4000)
    apply: bool = True
    regenerate_images: bool = True


class AiEditResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    document_id: str
    version: int
    applied: bool
    patch: DocumentPatch
    applied_operations: list[str] = Field(default_factory=list)
    rejected_operations: list[dict[str, Any]] = Field(default_factory=list)
    # A real, confirmed bug this closes: a `replace_image` whose regeneration
    # ultimately failed every bounded attempt (structured diagram/concept
    # spec AND the raster-illustration fallback chain behind it) used to
    # leave the block with no image at all ("Image not generated yet") even
    # though it had a perfectly good one a moment ago - `applied_operations`
    # already said "replace_image:block_id" by the time generation even
    # started (the patch itself - clearing the old spec reference and
    # pointing at the new prompt - always applies cleanly; only the
    # regeneration that follows can fail), so the chat reply claimed success
    # on a block the reader then found blank. See DocumentService.ai_edit's
    # own snapshot/restore comment - a block listed here had its PREVIOUS,
    # working image restored instead of being left blank, and the chat
    # reply should say so plainly rather than repeating "applied".
    images_failed: list[str] = Field(default_factory=list)
    # Per-block_id list of content keys that actually changed value for an
    # `update_block` operation (see PatchResult.changed_fields's own
    # docstring for the real bug this closes) - lets the caller say exactly
    # which fields changed instead of a blanket "updated", e.g. a Learning
    # Objectives block edit that only touched `items` and left `intro`
    # alone. A block absent here had no content-key change.
    changed_fields: dict[str, list[str]] = Field(default_factory=dict)
    pages: int = 0
