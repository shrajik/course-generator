"""Apply `app.course.text_case.to_sentence_case` to every short label a
`DiagramSpec` carries - the one shared place both the `diagram` pipeline
(app.services.diagram_service) and the `concept_experience` pipeline
(app.services.concept_visual_service) call, so casing is consistent across
every diagram/SmartArt/infographic kind instead of being decided separately
by whichever prompt generated that one visual.

Deliberately limited to fields that are genuinely short labels (see
module docstring on `app.course.text_case` for why `detail`/`description`
free-text fields are excluded), and deliberately NOT touching anything
that isn't display text: `id`, `shape_role`, `color`/`color_role`, `icon`,
`anchor`, `role`, `source`/`target` (node-id references), `expression`
(a Python-style math expression, never prose), `type` (an enum value from
RELATIONSHIP_TYPES) and every other structural/identifier field are left
completely alone.

Same calling convention as `app.services.visual_consistency`'s
`apply_diagram_consistency`/`apply_concept_consistency`: mutates `spec` in
place and returns True iff it actually changed something, so the caller
knows whether a (cheap, deterministic, zero-AI-call) re-render is needed.
"""

from __future__ import annotations

from app.course.text_case import to_sentence_case
from app.schemas.diagram import DiagramSpec


def apply_sentence_case(spec: DiagramSpec) -> bool:
    changed = False

    def set_if_changed(obj: object, field: str) -> None:
        nonlocal changed
        value = getattr(obj, field)
        if not value:
            return
        cased = to_sentence_case(value)
        if cased != value:
            setattr(obj, field, cased)
            changed = True

    for field in (
        "title", "x_label", "y_label", "matrix_x_label", "matrix_y_label",
        "matrix_x_low", "matrix_x_high", "matrix_y_low", "matrix_y_high",
        "balance_left_label", "balance_right_label",
    ):
        set_if_changed(spec, field)

    for node in spec.nodes:
        set_if_changed(node, "label")
    for edge in spec.edges:
        set_if_changed(edge, "label")
    for shape in spec.shapes:
        set_if_changed(shape, "label")
        set_if_changed(shape, "sublabel")
    for state in spec.states:
        set_if_changed(state, "caption")
    for entity in spec.entities:
        set_if_changed(entity, "label")
    for step in spec.steps:
        set_if_changed(step, "label")
    for concept_state in spec.concept_states:
        set_if_changed(concept_state, "label")
    for transition in spec.transitions:
        set_if_changed(transition, "label")
    for interaction in spec.interactions:
        set_if_changed(interaction, "trigger_label")
    for function in spec.functions:
        set_if_changed(function, "label")
    for series in spec.series:
        set_if_changed(series, "label")
    for criterion in spec.decision_criteria:
        set_if_changed(criterion, "name")

    return changed
