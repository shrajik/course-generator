"""Block type registry.

A block is `type + content + style + layout`. `content` is stored as a plain dict
inside the Course Document so the future editor can patch arbitrary keys, but it
is *validated* against a registered Pydantic model for its type.

Adding a new block type = add an enum member + a content model + one registry
entry + one renderer branch. Nothing else in the pipeline needs to change.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class BlockType(str, Enum):
    # --- required by the POC spec ------------------------------------------
    HEADING = "heading"
    PARAGRAPH = "paragraph"
    IMAGE = "image"
    QUOTE = "quote"
    CALLOUT = "callout"
    CODE = "code"
    CODE_CELL = "code_cell"
    TABLE = "table"
    QUIZ = "quiz"
    EXERCISE = "exercise"
    CASE_STUDY = "case_study"
    STORY = "story"
    TIP = "tip"
    WARNING = "warning"
    SUMMARY = "summary"
    DIVIDER = "divider"
    # --- extensions used by the two templates ------------------------------
    LEARNING_OBJECTIVES = "learning_objectives"
    CHALLENGE = "challenge"
    REFLECTION = "reflection"
    # A generic bulleted/numbered list for the MIDDLE of ordinary chapter
    # prose - e.g. "AWS IAM policy types: 1. Managed 2. Inline 3. ..." - the
    # one enumeration shape every OTHER list-shaped block type
    # (learning_objectives/reflection/summary/exercise/case_study) is
    # deliberately scoped away from, since each of those names a specific
    # pedagogical role. Before this existed, a writer wanting to enumerate
    # something mid-chapter had no block whose content model held an
    # `items` array, so it had no choice but to spell the numbering out as
    # literal "1. ... 2. ... 3. ..." text inside a PARAGRAPH/CALLOUT's single
    # `text` string - real, confirmed client complaint: that renders as one
    # run-on sentence with no hanging indent, so a wrapped line (or any
    # per-point explanation) does not visually align under its own number.
    LIST = "list"

    @classmethod
    def values(cls) -> list[str]:
        return [member.value for member in cls]


TEXTUAL_BLOCK_TYPES = {
    BlockType.PARAGRAPH,
    BlockType.QUOTE,
    BlockType.TIP,
    BlockType.WARNING,
    BlockType.STORY,
}

# TEXTUAL_BLOCK_TYPES plus BlockType.LIST, for the few checks (plagiarism,
# fact-checking) whose charter is "every piece of generated prose", not just
# blocks shaped as a single `text` string - see `extractable_text` below,
# which is what actually reads a LIST block's `items` for them. LIST is kept
# out of TEXTUAL_BLOCK_TYPES itself so every other caller (reading-time
# estimates, pacing heuristics, style-guide scans, "likely restated content"
# detection) that unconditionally does `block.content.get("text")` on a
# TEXTUAL_BLOCK_TYPES block keeps working exactly as before - a LIST block
# has no `text` field at all, so including it there would make every one of
# those silently read an empty string instead of raising anything.
TEXT_BEARING_BLOCK_TYPES = TEXTUAL_BLOCK_TYPES | {BlockType.LIST}

# A block that carries real visual weight on the page (as opposed to text
# that merely mentions or introduces a visual) - shared between the reviewer
# (chapter-level pacing, see app.agents.reviewer) and the layout engine
# (page-level pagination, see app.course.document.layout) so both mean
# exactly the same thing by "visual".
VISUAL_BLOCK_TYPES = {BlockType.IMAGE, BlockType.TABLE, BlockType.CODE, BlockType.CODE_CELL}


class _Content(BaseModel):
    """Content models tolerate unknown keys so the editor can add metadata."""

    model_config = ConfigDict(extra="allow")


class HeadingContent(_Content):
    text: str
    level: int = Field(default=2, ge=1, le=4)


class ParagraphContent(_Content):
    text: str


class ImageContent(_Content):
    purpose: str = ""
    prompt: str = ""
    caption: str = ""
    alt: str = ""
    # A purely decorative picture carries no information, so it gets alt=""
    # (screen readers skip it) instead of an invented description.
    decorative: bool = False
    path: str | None = None  # relative to the course directory
    asset_id: str | None = None
    generated: bool = False
    error: str | None = None
    # Intrinsic pixel size of the generated asset, used by the layout engine.
    width: int | None = None
    height: int | None = None
    # "illustration" (default) renders `prompt` through the image model as a
    # raster picture. "diagram" renders it as a structured, on-theme SVG -
    # see app.services.diagram_service - for flow charts, SmartArt-style
    # lists, hierarchies and other content where exact labels matter.
    kind: str = "illustration"
    # Optional hint for which DiagramSpec shape this should be (e.g.
    # "concept_map", "flow_chart") - see app.schemas.diagram.DIAGRAM_KINDS.
    # Only meaningful when kind == "diagram"; ignored otherwise. Empty means
    # DiagramService free-decides, same as before this field existed.
    diagram_kind: str = ""
    # Only meaningful when kind == "illustration". "" (default) keeps the
    # template's own image_guidance (flat/decorative style, unchanged
    # behaviour). "textbook" is for a companion picture placed ALONGSIDE a
    # diagram/concept_experience visual for the same concept - an actual
    # scientifically/technically accurate illustration (anatomy, an
    # experiment apparatus, a molecular structure) rather than a decorative
    # or flat-vector graphic - see ImageService.build_prompt. "section_intro"
    # is the small (~4:3, 400x300) illustration that opens a section - the
    # writer places it as that section's first block, immediately before its
    # first paragraph, and app.course.document.layout pairs the two so the
    # PDF export floats the image left of that paragraph's own text (see
    # layout.flow_blocks and render_document_html); the in-app editor has no
    # float/wrap concept, so it simply renders it as an ordinary small block,
    # stacked on top of the paragraph via a higher z_index rather than beside
    # it.
    illustration_style: str = ""
    # Only meaningful when illustration_style == "textbook". The exact short
    # labels (if any) the image is expected to render as text - the ground
    # truth ImageService's post-generation text check compares the image's
    # actual rendered text against (image models garble baked-in text often
    # enough that this is checked automatically, not assumed correct - see
    # ImageService._verify_generated_text). Leave empty for an illustration
    # that isn't meant to have any text in it at all.
    expected_labels: list[str] = Field(default_factory=list)
    # The exact plain-text governing equation this illustration depicts (see
    # app.agents.prompts' "FORMULA BLOCK" guidance), e.g. "F = m * a" or
    # "E = m * c^2" - ASCII operators only (`*`, `/`, `^` for exponent, `_`
    # for subscript), never LaTeX/Unicode, so app.services.formula_qa can
    # parse it deterministically. Distinct from `expected_labels` (which
    # covers each symbol's DEFINITION text, e.g. "F = force") - this is the
    # equation ITSELF, the one thing nothing in this pipeline previously
    # checked for mathematical correctness (only the rendered glyphs'
    # spelling, via `text_verified` above). "" means no formula is depicted
    # - every existing illustration is unaffected by this field's presence.
    formula_expression: str = ""
    # The honest, final word on whether `formula_expression` was confirmed
    # correct against a known reference - see formula_qa.evaluate_formula's
    # own docstring for the full contract. `None` means nothing was
    # checkable (no `formula_expression`, or no reference to check it
    # against - genuinely different from `False`, which means a check RAN
    # and found a real mismatch). Never silently treated as "correct" just
    # because an image was generated.
    formula_verified: bool | None = None
    # The honest, final word on whether the delivered image's text passed
    # `_verify_generated_text` - `None` means nothing was promised to check
    # (no expected_labels, or a non-illustration kind), `True` means it
    # passed a real check, `False` means every bounded attempt (including
    # the guaranteed-effort text-free ones) still came back with incorrect
    # text - see ImageService._generate_with_text_check. Never silently
    # absent just because generation "succeeded" - a caller (the editor, a
    # future course-quality audit) can tell "verified" from "shipped
    # anyway" instead of assuming every generated image is correct.
    text_verified: bool | None = None
    # MOM Phase 2 (quality audit follow-up) - a bounded, deduplicated summary
    # of the REAL structured QA issues the diagram/concept-visual generation
    # pipeline already produces (RenderQAIssue/DiagramQAIssue - see
    # app.services.diagram_service.generate_for_block and
    # app.services.concept_visual_service.generate_for_block, the only two
    # places this is ever written), captured at the exact point those
    # pipelines decide to fall back or ship anyway - never reconstructed from
    # log text. Each entry: {"type": <stable reason code>, "detail": <short
    # description>, "resolution": <what ultimately happened to this block>}.
    # Empty list (not None) when nothing was ever flagged - the common case.
    visual_qa_findings: list[dict] = Field(default_factory=list)
    # Production risk follow-up (fail-closed publication gate): True only
    # when `path is None` because ImageService deliberately OMITTED a
    # CONFIRMED-bad image (text/relevance failed every bounded retry
    # attempt) - never because nothing has been generated yet (that case
    # leaves this False, same as before this field existed) and never
    # because of a genuine technical/provider failure (that case sets
    # `error` instead - see ImageService's own fail-closed publication gate
    # docstring for why the two must stay separate: `error` is what
    # quality_framework's unrelated, always-"blocker" `image_generation_
    # failed` finding keys off, and a QA omission must never trip that).
    # Exists solely so app.course.document.layout.image_generation_failed
    # can give a QA omission the same compact "Visual unavailable"
    # placeholder a technical failure gets, instead of silently falling
    # into the "simply not generated yet, reserve its full slot" case - a
    # real, confirmed defect (a QA-omitted image reserved ~382pt, the same
    # as a normal image, instead of the intended 36pt strip) this field
    # exists to fix. ImageService resets this to False on every attempt
    # that does NOT end in a QA omission (a genuine failure, or a
    # successful ship), so a stale True from an earlier failed render of
    # the same block never survives a later, different outcome.
    omitted_after_qa_failure: bool = False
    # Edit Visuals Part 2 (text-overlay editor) - a separate, client-
    # rendered layer of positioned labels over a text-free raster
    # illustration; never baked into the picture itself, never requires
    # regenerating the image to edit. Empty by default - every existing
    # block/course is unaffected. Only meaningful for kind == "illustration";
    # diagram/concept_experience/toc already have their own labelling.
    overlay_labels: list["OverlayLabel"] = Field(default_factory=list)
    # Wikimedia Commons first-priority sourcing (see
    # ImageService._try_wikimedia_image) - "generated" (default) means an AI
    # image model drew this; "wikimedia" means a real, licensed Commons
    # image was found, validated and used instead, and the AI model was
    # never called for this block. Every existing block predates this field
    # and defaults to "generated", so nothing already generated is
    # reinterpreted.
    image_source: str = "generated"
    # The remaining fields are only ever populated when image_source ==
    # "wikimedia" - blank for every AI-generated image, same "only
    # meaningful for X" convention illustration_style/expected_labels
    # already use above. `source_url` is the Commons File: description page
    # (what an attribution link should point to); `wikimedia_title` is that
    # same page's own title (e.g. "File:Mitosis diagram.svg") - kept
    # separately as the stable cache key app.services.storage_service's
    # Wikimedia cache is keyed on, since a file can be renamed/moved on
    # Commons but this field is only ever read back, never re-resolved.
    source_url: str = ""
    license_name: str = ""
    license_url: str = ""
    # A short, pre-formatted credit line (see
    # WikimediaCandidate.attribution_text) - rendered by the frontend
    # directly under the existing caption, never fabricated beyond what
    # Commons' own metadata stated.
    attribution_text: str = ""
    wikimedia_title: str = ""


class OverlayLabel(BaseModel):
    """One positioned label drawn over a text-free illustration - see
    ImageContent.overlay_labels. `x_pct`/`y_pct` (0-100) are percentages of
    the image's own rendered rect, not the (possibly larger, letterboxed)
    outer block box - both the editor and the exported PDF size an inner
    wrapper to the image's real contain-fit rect via CSS `aspect-ratio`
    (see app.render.templates.course.html.j2 and ImageBlock.tsx), so a
    percentage here always lands on the same picture pixel in both."""

    model_config = ConfigDict(extra="ignore")

    id: str = ""
    text: str = ""
    x_pct: float = 50.0
    y_pct: float = 50.0
    style: str = "label"  # "title" | "callout" | "label"
    # "" (default) = the style's own default colour; any other value must be
    # a real "#rgb"/"#rrggbb" hex to take effect (same validate-at-use
    # convention as DiagramNode.color from the flowchart editor).
    color: str = ""


class QuoteContent(_Content):
    text: str
    attribution: str = ""


class CalloutContent(_Content):
    title: str = ""
    text: str
    variant: str = "info"  # info | note | did_you_know | motivation | humour


class CodeContent(_Content):
    language: str = "text"
    code: str
    caption: str = ""


class CodeExecution(BaseModel):
    """The recorded result of running a code cell.

    Mirrors the executor's normalised result (see code-executor/app/models.py)
    plus `source`, a snapshot of the code that produced it. A cell is only
    allowed to show its output while `source` still equals its current code -
    see `execution_is_current` - so output can never be presented as if it
    belonged to code it did not come from.
    """

    model_config = ConfigDict(extra="allow")

    status: Literal["success", "error", "timeout"]
    language: str = ""
    stdout: str = ""
    stderr: str = ""
    execution_time: float = 0.0
    phase: Literal["compile", "run"] | None = None
    exit_code: int | None = None
    truncated: bool = False
    # The exact code that was run.
    source: str = ""


class CodeCellContent(_Content):
    """An executable code cell.

    Distinct from `code`, which stays a static, non-runnable sample. The
    writer chooses which fits; the user chooses when a cell runs. `execution`
    is only ever set by the Run action - the AI never writes it, so output is
    never fabricated.
    """

    language: str = "python"
    code: str = ""
    caption: str = ""
    execution: CodeExecution | None = None
    # Correctness check follow-up (quality-governance, Phase 3.8B) - a
    # HUMAN-declared expected stdout value, never writer-supplied: the
    # writer prompt (app.agents.prompts.code_cell_guidance) explicitly
    # forbids inventing output ("an output you invent could be wrong"), so
    # this field must only ever be set by a course author through the
    # existing manual document-save path (PUT /api/documents/{document_id}
    # already persists any additional content key - see _Content's own
    # extra="allow" docstring), never by generation. `None` (the default)
    # means no expectation was declared - ReviewerAgent._verify_code_cells
    # then behaves exactly as before this field existed.
    expected_stdout: str | None = None


def execution_is_current(content: dict[str, Any]) -> bool:
    """True when the cell's stored output belongs to its current code.

    Compared against the stored code snapshot rather than a hash: it is exact,
    needs no shared hashing scheme between the editor and the renderer, and
    code cells are small enough that keeping the snapshot is cheap.
    """
    execution = content.get("execution")
    if not isinstance(execution, dict):
        return False
    # A fragment of a cell split across pages for printing holds only a slice
    # of the code, so it is compared against the whole cell's code instead
    # (`cell_code`). Stored cells never carry it - see layout.split_code_cell.
    code = content.get("cell_code", content.get("code"))
    return (
        execution.get("source") == code
        and (execution.get("language") or content.get("language")) == content.get("language")
    )


class TableRow(BaseModel):
    model_config = ConfigDict(extra="allow")
    cells: list[str] = Field(default_factory=list)


class TableContent(_Content):
    caption: str = ""
    columns: list[str] = Field(default_factory=list)
    rows: list[TableRow] = Field(default_factory=list)


class QuizQuestion(BaseModel):
    model_config = ConfigDict(extra="allow")
    question: str
    kind: str = "multiple_choice"  # multiple_choice | true_false | short_answer
    options: list[str] = Field(default_factory=list)
    answer: str = ""
    explanation: str = ""


class QuizContent(_Content):
    title: str = "Knowledge Check"
    questions: list[QuizQuestion] = Field(default_factory=list)


class ExerciseContent(_Content):
    title: str = "Exercise"
    instructions: str
    steps: list[str] = Field(default_factory=list)
    hints: list[str] = Field(default_factory=list)
    expected_outcome: str = ""
    difficulty: str = "medium"  # easy | medium | hard


class CaseStudyContent(_Content):
    title: str = "Case Study"
    context: str = ""
    challenge: str = ""
    actions: list[str] = Field(default_factory=list)
    outcome: str = ""
    lessons: list[str] = Field(default_factory=list)


class StoryContent(_Content):
    title: str = ""
    text: str
    takeaway: str = ""


class TipContent(_Content):
    text: str
    title: str = "Pro Tip"


class WarningContent(_Content):
    text: str
    title: str = "Common Mistake"


class SummaryContent(_Content):
    title: str = "Summary"
    key_takeaways: list[str] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)


class DividerContent(_Content):
    pass


class ListContent(_Content):
    """Shared shape for objectives / reflection / any bulleted block."""

    title: str = ""
    items: list[str] = Field(default_factory=list)
    intro: str = ""
    # Only meaningful for BlockType.LIST (learning_objectives/reflection
    # always render as bullets, unaffected by this field's presence). False
    # (default) renders `items` as a bulleted <ul>; True renders a numbered
    # <ol> - for a sequence where the order itself is part of the meaning
    # (e.g. "first configure X, then Y, then Z"), as opposed to an
    # unordered set of related points.
    ordered: bool = False


CONTENT_MODELS: dict[BlockType, type[_Content]] = {
    BlockType.HEADING: HeadingContent,
    BlockType.PARAGRAPH: ParagraphContent,
    BlockType.IMAGE: ImageContent,
    BlockType.QUOTE: QuoteContent,
    BlockType.CALLOUT: CalloutContent,
    BlockType.CODE: CodeContent,
    BlockType.CODE_CELL: CodeCellContent,
    BlockType.TABLE: TableContent,
    BlockType.QUIZ: QuizContent,
    BlockType.EXERCISE: ExerciseContent,
    BlockType.CASE_STUDY: CaseStudyContent,
    BlockType.STORY: StoryContent,
    BlockType.TIP: TipContent,
    BlockType.WARNING: WarningContent,
    BlockType.SUMMARY: SummaryContent,
    BlockType.DIVIDER: DividerContent,
    BlockType.LEARNING_OBJECTIVES: ListContent,
    BlockType.CHALLENGE: ExerciseContent,
    BlockType.REFLECTION: ListContent,
    BlockType.LIST: ListContent,
}


def content_model_for(block_type: BlockType) -> type[_Content]:
    try:
        return CONTENT_MODELS[block_type]
    except KeyError as exc:  # pragma: no cover - guarded by the enum
        raise KeyError(f"No content model registered for block type {block_type}") from exc


def validate_content(block_type: BlockType, content: dict[str, Any]) -> dict[str, Any]:
    """Validate + normalise a content dict for the given block type."""
    model = content_model_for(block_type)
    return model.model_validate(content or {}).model_dump(mode="json")


def merge_content(
    block_type: BlockType, current: dict[str, Any], patch: dict[str, Any]
) -> dict[str, Any]:
    """Shallow merge then re-validate; used when applying editor patches."""
    merged = {**(current or {}), **(patch or {})}
    return validate_content(block_type, merged)


def extractable_text(block_type: BlockType, content: dict[str, Any]) -> str:
    """The one span of prose a plagiarism/fact-check pass should read for
    this block - see TEXT_BEARING_BLOCK_TYPES' own docstring for why this
    exists instead of every caller doing `content.get("text")` directly. A
    BlockType.LIST block has no `text` field at all (its content is
    `items`); every other TEXT_BEARING_BLOCK_TYPES member has exactly one
    `text` string, unchanged. Joined with ". " (not a bare space) so two
    adjacent items never fuse into what looks like one run-on sentence to a
    downstream word/sentence-boundary check."""
    if block_type == BlockType.LIST:
        return ". ".join(str(item).strip() for item in content.get("items", []) if str(item).strip())
    return str(content.get("text") or "")


def register_block_type(name: str, model: type[_Content]) -> BlockType:  # pragma: no cover
    """Escape hatch for runtime extension (plugins, experiments)."""
    member = BlockType(name)
    CONTENT_MODELS[member] = model
    return member
