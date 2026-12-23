"""Results of checking a course's actual images and diagrams against its text.

See app.services.visual_review. Every AI judgement is tri-state - True,
False or None (not judged) - and a check only passes when the judgements it
needs are explicitly True. A missing answer is reported as unchecked, never
as a pass.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

_AI = ConfigDict(extra="ignore")

CheckStatus = Literal["passed", "failed", "unchecked", "skipped"]


class ImageAssessment(BaseModel):
    """What a vision model reports after looking at one generated picture."""

    model_config = _AI

    depicts: str = ""  # what the picture actually shows, in plain words
    relevant_to_topic: bool | None = None
    matches_text: bool | None = None  # shows what the neighbouring text explains
    misleading: bool | None = None  # True = could teach something wrong
    necessary: bool | None = None  # adds teaching value beyond the text
    text_in_image_correct: bool | None = None  # None when the picture has no text
    labels_and_arrows_correct: bool | None = None  # for a picture meant as a diagram
    # Only meaningful for a `illustration_style: "textbook"` picture - None for
    # every other kind. MAI-Image-2.6 (and every other raster provider this
    # pipeline uses) has no negative-prompt/style parameter at the API level
    # (see azure_mai_image_provider.py's own research notes) - the flat
    # 2D vector, no-photorealism, no-3D-render, nothing-cropped-at-the-edge
    # style contract (image_service.TEXTBOOK_ILLUSTRATION_GUIDANCE) lives
    # entirely in prompt text with no model-level enforcement, so this is
    # the only check that can catch the model drifting toward a
    # photorealistic/3D/cropped result despite that instruction - a real,
    # confirmed gap: nothing previously verified the STYLE contract was
    # actually followed, only relevance/text/misleading-ness.
    style_compliant: bool | None = None
    problems: list[str] = Field(default_factory=list)
    better_prompt: str = ""  # a corrected brief for regenerating it


FindingSeverity = Literal["critical", "major", "minor"]


class DiagramFinding(BaseModel):
    """Phase D content-correctness audit, Layer 2: one SPECIFIC problem
    with a diagram's labels or relationships - structured enough to tell a
    reviewer exactly what to look at and how badly it matters, rather than
    a bare prose sentence (`missing`/`wrong` used to be `list[str]` before
    this). Replaces `DiagramAssessment.missing`/`wrong`'s string entries.

    `severity` follows the request's own rubric exactly:
    - `critical`: a technically incorrect concept or relationship that
      fundamentally misrepresents the topic (the wrong relationship
      DIRECTION, e.g. an AWS IAM diagram showing Resource -> Trust Policy
      when the real relationship runs the other way, is exactly this -
      both labels individually existing in the source text does not make
      the relationship between them correct).
    - `major`: an unsupported claim, an incorrect dependency, or a
      misleading relationship - wrong enough to confuse a reader, short of
      fundamentally misrepresenting the whole topic.
    - `minor`: an incomplete label, a terminology inconsistency, or a
      missing contextual detail - never enough on its own to withhold or
      regenerate a diagram that is otherwise sound (see `diagram_verdict`'s
      own docstring: a diagram is never auto-rejected for minor issues
      alone)."""

    model_config = _AI

    description: str = ""  # what's wrong, in one plain sentence
    affected: str = ""  # the exact node or edge label this concerns
    severity: FindingSeverity = "major"
    correction: str = ""  # what it should say/show instead


class DiagramAssessment(BaseModel):
    """What a model reports after comparing a rendered diagram's content with its text."""

    model_config = _AI

    represents_text: bool | None = None  # shows the same concept/process the text explains
    labels_correct: bool | None = None  # names, terms and spellings match the text
    arrows_correct: bool | None = None  # directions and relationships are right
    missing: list[DiagramFinding] = Field(default_factory=list)  # parts/steps the text has but the diagram lacks
    wrong: list[DiagramFinding] = Field(default_factory=list)  # wrong labels, arrows or relationships
    problems: list[str] = Field(default_factory=list)
    correction: str = ""  # what the diagram must show instead


class VisualCheck(BaseModel):
    """The verdict on one image block, and what was done about it."""

    model_config = ConfigDict(extra="forbid")

    block_id: str
    chapter_id: str = ""
    page_number: int = 0
    section: str = ""
    kind: str = "illustration"
    status: CheckStatus = "unchecked"
    problems: list[str] = Field(default_factory=list)
    depicts: str = ""
    duplicate_of: str = ""  # block id of the picture this one repeats
    action: Literal["none", "regenerated", "flagged"] = "none"
    # After a fix: whether the regenerated visual passed its re-check.
    fixed: bool | None = None
    note: str = ""


class VisualReviewReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str
    course_id: str
    checked_at: str
    checks: list[VisualCheck] = Field(default_factory=list)

    def counts(self) -> dict[str, int]:
        counts = {"passed": 0, "failed": 0, "unchecked": 0, "skipped": 0, "regenerated": 0, "fixed": 0}
        for check in self.checks:
            counts[check.status] += 1
            if check.action == "regenerated":
                counts["regenerated"] += 1
            if check.fixed:
                counts["fixed"] += 1
        return counts

    def warnings(self) -> list[str]:
        out: list[str] = []
        for check in self.checks:
            if check.status == "failed":
                where = f"page {check.page_number}" + (f', "{check.section}"' if check.section else "")
                done = " (regenerated, still needs review)" if check.action == "regenerated" else ""
                out.append(f"Visual check ({where}): {'; '.join(check.problems[:2]) or 'problem found'}{done}")
        unchecked = sum(1 for check in self.checks if check.status == "unchecked")
        if unchecked:
            out.append(f"Visual check: {unchecked} visual(s) could not be checked and need a look by hand.")
        return out
