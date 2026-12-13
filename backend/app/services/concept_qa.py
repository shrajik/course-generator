"""Quality gate for a `concept_experience` visual spec - the concept-level
counterpart to `app.services.diagram_qa`'s geometry/blueprint checks for
`schematic`.

Two layers, run in order (see the approved plan at
C:\\Users\\Dell\\.claude\\plans\\linear-wobbling-puppy.md for the full design):

1. Deterministic structural QA (Python, no LLM call, always runs first) -
   entity/step/state presence appropriate to the declared `representation`
   (see `_representation_plausible` - never blindly trusts the planner's
   representation choice), instance-value distinctness, a single-line
   `technical_signature`, non-empty `learning_objectives`/`core_message`/
   `validation_criteria`, label/description length caps, corrupted-text
   detection (see `_looks_garbled`, reused from `diagram_qa`), and the
   "default state is already complete" check that structurally guarantees
   no-click-required rendering. `representation`-aware throughout: every
   check names which of
   the 11 REPRESENTATION_TYPES families it applies to, never hardcoded to
   Java or any other single subject.
2. Semantic QA (one GPT-5-mini structured call, only runs once layer 1
   passes - a Layer-1 failure never spends a Layer-2 call) - grades the
   spec's own `learning_objectives`, `core_message` and `validation_criteria`
   against the structured spec itself, never rendered pixels - no vision
   model, matching `diagram_qa`'s existing no-vision-model constraint.
   Supplements layer 1, never replaces it. When the caller has a
   `source_excerpt` (the course's own chapter prose - diagram-correctness
   audit follow-up), this layer also grounds `contradicts_source_text`/
   `unsupported_claims` against it, and a deterministic numeric/identifier
   check (reusing `app.services.numeric_consistency_qa`, same as the
   sibling `diagram` pipeline's `diagram_content_qa`) runs first and
   short-circuits on a confirmed mismatch - before this, `structure_correct`
   was the only factual-correctness judgment this module had, and it never
   saw what the course itself actually says.

Reuses `DiagramQAIssue`/`DiagramQAResult` from `diagram_qa` rather than
duplicating them - both are already generic (reason/detail strings), not
schematic-specific.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field

from app.core.config import Settings, get_settings
from app.schemas.diagram import DiagramSpec, VisualEntity
from app.services.diagram_content_qa import CONTRADICTS_SOURCE_TEXT, SOURCE_GROUNDING_UNSUPPORTED
from app.services.diagram_qa import DiagramQAIssue, DiagramQAResult, GARBLED_TEXT, _looks_garbled
from app.services.numeric_consistency_qa import (
    IDENTIFIER_VALUE_NEEDS_REVIEW,
    find_identifier_value_issues,
    find_numeric_contradictions,
)
from app.services.openai_service import AIClient, get_ai_client

# --- structural (layer 1) failure reasons -----------------------------------
MISSING_ENTITY = "missing_entity"
NO_INSTANCE_VARIATION = "no_instance_variation"
MULTILINE_TECHNICAL_SIGNATURE = "multiline_technical_signature"
INCOMPLETE_DEFAULT_STATE = "incomplete_default_state"
MISSING_LEARNING_OBJECTIVES = "missing_learning_objectives"
TOO_DENSE = "too_dense"
GENERIC_VISUAL = "generic_visual"
DANGLING_TRANSITION = "dangling_transition"
DISCONNECTED_CONCEPTS = "disconnected_concepts"
RELATIONSHIP_LABEL_TOO_VERBOSE = "relationship_label_too_verbose"

# --- semantic (layer 2) failure reasons -------------------------------------
CONCEPT_NOT_CLEAR = "concept_not_clear"
CORE_MESSAGE_NOT_DELIVERED = "core_message_not_delivered"
WRONG_RELATIONSHIP = "wrong_relationship"
# Root-cause fix (production course audit, ThermoDynamics/doc_a2f5625a7fd9):
# `_looks_garbled` (Layer 1, reused from diagram_qa) only catches homoglyph/
# replacement-character corruption by construction - its own docstring says
# so explicitly - so an ordinary scrambled-but-all-Latin typo ("coniJt"
# instead of "and", "mullivtrabile" instead of "multivariable", both real,
# confirmed cases found in a shipped concept_experience card) sails through
# Layer 1 untouched. `diagram_content_qa.py` already closed this exact gap
# for its own kind family via a `text_legible` LLM judgment; this was never
# ported to concept_experience's own semantic check below, so the same typo
# class that diagram/flow_chart content is now protected against could still
# reach a concept_experience card completely unchecked.
TEXT_NOT_LEGIBLE = "text_not_legible"
# Learning-effectiveness follow-up (diagram quality audit, Phase 2/6 of the
# "big 5" deferred items): two new judgments piggybacked onto this SAME
# existing semantic-critique call (no new LLM call). Distinct reason strings
# from diagram_content_qa's own matching checks - REQUIRED, not stylistic,
# see that module's own comment on `AUDIENCE_MISMATCH`/`UNNECESSARILY_
# COMPLEX` for why a shared string would be genuinely ambiguous to
# `quality_framework._visual_qa_source`'s dispatch.
AUDIENCE_MISMATCH = "concept_audience_mismatch"
UNNECESSARY_COMPLEXITY = "concept_unnecessary_complexity"

_LABEL_LENGTH_CAP = 40  # characters - "short, a few words", not a sentence
# Looser than _LABEL_LENGTH_CAP since a real short fact ("flattens at high
# H, saturation limits") can reasonably run a little longer than a label,
# but still bounded - a property exists to name ONE short attribute, never
# to carry a theorem statement, a formula, or a free-form description. A
# real, confirmed failure mode this catches: entities whose `properties`
# held values like "closed loop with oriented boundary and small surface"
# or keys like "Ghost duplicate: reverse n -> Phi changes sign" - both
# sailed straight through the old label-only length check and rendered as
# literal "key : value" text dumped into a plain card.
_PROPERTY_KEY_LENGTH_CAP = 30
_PROPERTY_VALUE_LENGTH_CAP = 60
# A cap on HOW MANY properties one entity card may carry, not just how long
# each one reads - a real, confirmed complaint distinct from the per-field
# length checks above: an entity can pass every individual key/value length
# check and still render as a dense wall of 6+ property:value bullets inside
# one rectangular card (the "Entity (Schema)"/"LangGraph pilot schema" case -
# field-group boxes like "Assertion" carrying value/confidence/method/source
# all at once). A card exists to introduce the most important few facts
# about one thing, not to be a full field catalog - a reader who needs the
# complete list belongs in the surrounding course text instead.
_MAX_PROPERTIES_PER_ENTITY = 4
# A cap on HOW MANY entities a "comparison" table may have as its COLUMNS -
# distinct from `_MAX_PROPERTIES_PER_ENTITY` above, which caps the table's
# ROWS. A real, confirmed production case (10 compared entities - Logits,
# Temperature scaling, Softmax, Greedy, Sampling, Top-k, Top-p, Beam search,
# Determinism/Diversity, Speed/Compute - almost entirely sparse "-"
# placeholder cells) rendered as a severely squeezed, text-wrapping/clipped
# mess: `_comparison_table_html`'s `table-layout:fixed` splits a fixed
# overall width evenly across every column, so each one of 10 columns got
# well under a tenth of the table's width - nowhere near enough for even a
# two-word header like "Temperature scaling" to lay out on one line. A
# comparison table is for a FEW things on the SAME criteria, not a wide
# sparse catalogue; past this cap a learner is better served by a plain
# multi-row list (representation="object") than an unreadably narrow table.
_MAX_COMPARISON_ENTITIES = 5
# `VisualStep.description`/`VisualState.description` are deliberately allowed
# to run a full sentence longer than a label (the renderer's own
# `estimate_pixel_size` auto-scales a visual down to fit exactly this case -
# see test_height_is_capped_even_for_many_steps_with_long_descriptions, which
# treats a ~113-character sentence as "the kind a real chapter would actually
# write"), so this cap sits well above that already-accepted length and only
# catches a description that has grown into multiple sentences / near-
# paragraph length, not an ordinary one-sentence caption.
_DESCRIPTION_LENGTH_CAP = 220
# Representations where a learner comparing concrete instances is central to
# the whole point - the only ones instance-count/variation checks apply to.
_INSTANCE_DRIVEN_REPRESENTATIONS = ("object", "comparison", "data_structure", "before_after")
_METAPHOR_FRIENDLY_REPRESENTATIONS = ("object", "spatial")
_SEQUENCE_REPRESENTATIONS = ("process", "sequence", "pipeline", "timeline", "cycle")
_ENTITY_BASED_REPRESENTATIONS = (
    "object", "data_structure", "comparison", "code_visualization", "spatial", "before_after",
    "decision_tree",
)


# ---------------------------------------------------------------------------
# Layer 1: deterministic structural QA
# ---------------------------------------------------------------------------


def _effective_representation(spec: DiagramSpec) -> str:
    """The representation this QA pass judges the spec against - mirrors
    `concept_experience_renderer.render_concept_experience_html`'s own
    dispatch fallback, which this file previously diverged from: a real,
    confirmed case (the model's structured response simply omitted
    `representation`) showed QA defaulting a blank value straight to
    "object" while the renderer's `_render_object` is itself relationship-
    aware and already renders exactly this case as a proper hub/network
    concept-map (not a flat card grid) whenever `relationships` is
    populated. Judging it as "object" anyway demanded a template-role
    entity the spec correctly didn't have, failing good content for the
    wrong reason and masking whether any of this module's other checks
    even run. Only the blank-value fallback changes here - a genuinely
    unrecognised non-blank value still falls through to "object" via the
    renderer's own last-resort default, unchanged."""
    representation = spec.representation.strip()
    if representation:
        return representation
    if spec.relationships:
        return "relationship"
    return "object"


def _structural_issues(spec: DiagramSpec) -> list[DiagramQAIssue]:
    issues: list[DiagramQAIssue] = []
    representation = _effective_representation(spec)

    if not spec.learning_objectives:
        issues.append(DiagramQAIssue(
            MISSING_LEARNING_OBJECTIVES,
            "Set at least one `learning_objectives` entry - what should a learner be able to "
            "explain after seeing this visual?",
        ))
    if not spec.core_message.strip():
        issues.append(DiagramQAIssue(
            MISSING_LEARNING_OBJECTIVES,
            "Set `core_message` - the one short, quotable sentence this visual should deliver.",
        ))
    if not spec.validation_criteria:
        issues.append(DiagramQAIssue(
            MISSING_LEARNING_OBJECTIVES,
            "Set at least one `validation_criteria` entry - a checkable assertion for what this "
            "visual must show.",
        ))

    if "\n" in spec.technical_signature:
        issues.append(DiagramQAIssue(
            MULTILINE_TECHNICAL_SIGNATURE,
            "`technical_signature` must be a single line - never a multi-line code block or "
            "anything resembling a code screenshot.",
        ))

    issues.extend(_representation_plausible(spec, representation))

    if representation in _METAPHOR_FRIENDLY_REPRESENTATIONS and not spec.visual_metaphor.strip():
        issues.append(DiagramQAIssue(
            GENERIC_VISUAL,
            f"A {representation} visual usually needs a concrete, everyday `visual_metaphor` - "
            "none is set, so this risks reading as a generic labelled diagram instead of a "
            "beginner-friendly one.",
        ))

    if representation in _INSTANCE_DRIVEN_REPRESENTATIONS:
        issues.extend(_instance_issues(spec, representation))

    if representation in ("relationship", "spatial"):
        issues.extend(_relationship_structure_issues(spec))

    if representation == "state_machine":
        issues.extend(_state_machine_issues(spec))

    long_labels = [
        e.label for e in spec.entities if len(e.label) > _LABEL_LENGTH_CAP
    ] + [
        s.label for s in spec.steps if len(s.label) > _LABEL_LENGTH_CAP
    ] + [
        st.label for st in spec.concept_states if len(st.label) > _LABEL_LENGTH_CAP
    ]
    if long_labels:
        issues.append(DiagramQAIssue(
            TOO_DENSE,
            f"Some labels are too long (over {_LABEL_LENGTH_CAP} characters, e.g. "
            f"'{long_labels[0][:60]}...') - keep every label/property/action short, this is a "
            "visual, not a passage of prose.",
        ))

    long_property_keys = [
        key for e in spec.entities for key in e.properties
        if len(key) > _PROPERTY_KEY_LENGTH_CAP
    ]
    long_property_values = [
        value for e in spec.entities for value in e.properties.values()
        if len(str(value)) > _PROPERTY_VALUE_LENGTH_CAP
    ]
    if long_property_keys or long_property_values:
        example = (long_property_keys or long_property_values)[0]
        issues.append(DiagramQAIssue(
            TOO_DENSE,
            "Some entity `properties` read like a sentence, formula or theorem statement "
            f"instead of a short attribute (e.g. '{str(example)[:60]}...') - a property is one "
            "short fact (\"color: Red\"), never a full description. If this content doesn't "
            "reduce to short facts, it likely isn't a fit for this representation at all - "
            "reconsider the entity/property breakdown or the representation choice.",
        ))

    overloaded_entities = [
        e.label.strip() or e.id for e in spec.entities if len(e.properties) > _MAX_PROPERTIES_PER_ENTITY
    ]
    if overloaded_entities:
        issues.append(DiagramQAIssue(
            TOO_DENSE,
            f"Some entities carry more than {_MAX_PROPERTIES_PER_ENTITY} properties (e.g. "
            f"'{overloaded_entities[0]}') - a card should introduce only the most important few "
            "facts about one thing, not a full field catalog. Trim each entity to its "
            f"{_MAX_PROPERTIES_PER_ENTITY} most essential properties, split it into several "
            "smaller entities, or move the rest into the surrounding course text.",
        ))

    long_descriptions = [
        s.description for s in spec.steps if len(s.description) > _DESCRIPTION_LENGTH_CAP
    ] + [
        st.description for st in spec.concept_states if len(st.description) > _DESCRIPTION_LENGTH_CAP
    ]
    if long_descriptions:
        issues.append(DiagramQAIssue(
            TOO_DENSE,
            f"Some step/state descriptions are too long (over {_DESCRIPTION_LENGTH_CAP} "
            f"characters, e.g. '{long_descriptions[0][:60]}...') - a description is a short "
            "caption, not a multi-sentence passage; move longer explanation into the "
            "surrounding course text instead.",
        ))

    garbled_texts = sorted({
        value for e in spec.entities
        for value in (e.label, *e.properties.keys(), *(str(v) for v in e.properties.values()))
        if value and _looks_garbled(value)
    } | {
        value for s in spec.steps for value in (s.label, s.description) if value and _looks_garbled(value)
    } | {
        value for st in spec.concept_states for value in (st.label, st.description)
        if value and _looks_garbled(value)
    })
    if garbled_texts:
        issues.append(DiagramQAIssue(
            GARBLED_TEXT,
            "These contain corrupted, garbled text rather than real words: "
            f"{', '.join(repr(g) for g in garbled_texts[:3])}. Rewrite them as plain, "
            "correctly spelled English text.",
        ))

    return issues


def _representation_plausible(spec: DiagramSpec, representation: str) -> list[DiagramQAIssue]:
    """Point 8 of the approved plan - never blindly trust the planner's
    representation choice. If the declared `representation` structurally
    requires content the spec doesn't have, that's a real, retryable issue,
    not a silent mismatch discovered only at render time."""
    if representation in _SEQUENCE_REPRESENTATIONS:
        if not spec.steps and not spec.concept_states:
            return [DiagramQAIssue(
                MISSING_ENTITY,
                f'representation="{representation}" needs at least one `steps` entry (an ordered '
                "sequence) - none is set.",
            )]
        return []
    if representation == "state_machine":
        if not spec.concept_states:
            return [DiagramQAIssue(
                MISSING_ENTITY,
                'representation="state_machine" needs at least one `concept_states` entry - none is set.',
            )]
        return []
    if representation in ("relationship", "hierarchy", "decision_tree"):
        if len(spec.entities) < 2 and not spec.relationships:
            return [DiagramQAIssue(
                MISSING_ENTITY,
                f'representation="{representation}" needs at least 2 entities or at least 1 declared '
                f"relationship - found {len(spec.entities)} entities and {len(spec.relationships)} relationships.",
            )]
        return []
    if representation in _ENTITY_BASED_REPRESENTATIONS:
        issues: list[DiagramQAIssue] = []
        if not spec.entities:
            issues.append(DiagramQAIssue(
                MISSING_ENTITY, f'representation="{representation}" needs at least one entity - none is set.',
            ))
        if representation == "code_visualization" and not spec.technical_signature.strip():
            issues.append(DiagramQAIssue(
                MISSING_ENTITY, 'representation="code_visualization" needs a non-blank `technical_signature`.',
            ))
        return issues
    # A genuinely unrecognised representation value - fall back to the same
    # blanket "some structure must exist" safety net every kind of spec
    # needs, matching the renderer's own "falls back to object, never a
    # crash" contract.
    if not (spec.entities or spec.steps or spec.concept_states):
        return [DiagramQAIssue(
            MISSING_ENTITY,
            f'The visual has no entities, steps or states for representation="{representation}" - add '
            "whichever structure this representation actually needs.",
        )]
    return []


def _instance_issues(spec: DiagramSpec, representation: str) -> list[DiagramQAIssue]:
    issues: list[DiagramQAIssue] = []
    templates = [e for e in spec.entities if e.role == "template"]
    instances = [e for e in spec.entities if e.role != "template"]

    if representation == "object" and not templates:
        issues.append(DiagramQAIssue(
            MISSING_ENTITY,
            'An object visual needs one entity with role="template" (the blueprint/class) - use '
            'representation="comparison" instead for a template-less row of peer entities.',
        ))
    if len(instances) < 2:
        issues.append(DiagramQAIssue(
            MISSING_ENTITY,
            f"Add at least 2 instance-role entities (found {len(instances)}) so a learner can "
            "compare real examples.",
        ))
    if representation == "comparison" and len(instances) > _MAX_COMPARISON_ENTITIES:
        issues.append(DiagramQAIssue(
            TOO_DENSE,
            f"This comparison has {len(instances)} entities as columns - more than "
            f"{_MAX_COMPARISON_ENTITIES} makes every column too narrow to read (headers and "
            "cell text wrap or clip). Either compare only the most essential "
            f"{_MAX_COMPARISON_ENTITIES} or fewer, or switch representation to \"object\" so "
            "they read as a plain list instead of a cramped table.",
        ))
    if len(instances) >= 2:
        # Root-cause fix (names-only rendering, see concept_experience_
        # renderer._names_only_list_html and the plan at
        # linear-wobbling-puppy.md): a names-only instance list (every
        # `properties` dict empty) is now an intentional, properly rendered
        # shape - a compact tag list, not a defect - so it must not be
        # judged against this check at all. Comparing signatures only among
        # entities that actually HAVE properties keeps this check's real
        # purpose (catch genuinely duplicated property *content*, as in
        # test_identical_instance_properties_are_caught) without incidentally
        # rejecting every bare list on the unrelated grounds that several
        # empty dicts happen to be "identical".
        with_properties = [e for e in instances if e.properties]
        signatures = {tuple(sorted(e.properties.items())) for e in with_properties}
        if len(with_properties) >= 2 and len(signatures) < len(with_properties):
            issues.append(DiagramQAIssue(
                NO_INSTANCE_VARIATION,
                "Two or more instance entities have identical property values - give each a "
                "genuinely different value so the distinction between them is actually visible.",
            ))
        empty_props = [e.id for e in instances if e.properties and not any(v.strip() for v in e.properties.values())]
        if empty_props:
            issues.append(DiagramQAIssue(
                INCOMPLETE_DEFAULT_STATE,
                f"These instance entities have no populated property values yet: "
                f"{', '.join(empty_props)} - the default state must already be a complete "
                "picture, not filled in only after an interaction.",
            ))
        # A real, confirmed failure mode: a math/physics topic with several
        # genuinely distinct sub-concepts (Gauss' theorem, Stokes' theorem,
        # a B-vs-H saturation curve, a unit-normal sign convention) got
        # modelled as "instances" that share not one single property name -
        # each one is really its own separate idea with its own ad hoc
        # schema, not a real instance of a common template/concept, which is
        # exactly what rendered as a row of disconnected, unrelated-looking
        # cards. See _entities_share_no_common_property's own docstring for
        # why an empty intersection is a safe, conservative signal.
        if _entities_share_no_common_property(instances):
            issues.append(DiagramQAIssue(
                DISCONNECTED_CONCEPTS,
                "These entities share NOT ONE common property between them - they read as several "
                "unrelated ideas crammed into one visual (e.g. one entity has 'formula'/'equation', "
                "another has 'plot', another has 'label'/'color'), not real instances of one shared "
                "concept. Pick ONE clear, specific concept this visual actually teaches and represent "
                "only that - drop every entity that doesn't genuinely belong to it, even if it was "
                "part of the same source material.",
            ))
    return issues


def _entities_share_no_common_property(entities: list[VisualEntity]) -> bool:
    """True when 2+ of `entities` have properties, and there is not a
    single property NAME shared by every one of them - the same check used
    for "instance" entities (see `_instance_issues`) and for "relationship"/
    "spatial" entities (see `_relationship_structure_issues`), since the
    underlying question is identical either way: are these really facets of
    ONE concept, or several unrelated ideas crammed into one visual? Real
    instances/components of one concept (Car objects, HTTP responses, stack
    frames, nodes in a genuine mechanism) always share at least one common
    attribute name - a completely empty intersection is a strong,
    conservative signal this spec violates "one concept per visual" rather
    than a borderline call."""
    key_sets = [set(e.properties.keys()) for e in entities if e.properties]
    return len(key_sets) >= 2 and not set.intersection(*key_sets)


# A relationship `type` repeated across this many (or more) edges, accounting
# for at least half of all of them, reads as the model reaching for the same
# generic word rather than naming each connection's real, specific
# relationship - two real, confirmed cases in generated course data: a
# "LangChain Core Components" diagram with "connected to" on 4 of 5 edges
# between heterogeneous entities, and an "Event Loop & Task Interleaving"
# diagram with "points to" on 3 of its edges. The planner's own prompt
# (visual_planner.py) already names this exact smell in prose - nothing
# downstream enforced it until now. Thresholded on BOTH a minimum count and
# a majority share so a hub that is genuinely, meaningfully all "manages" or
# "causes" (every edge actually is that same real relationship) isn't
# false-flagged - only "most connectors say the same uninformative thing".
_GENERIC_RELATIONSHIP_LABEL_MIN_COUNT = 3

# The same metadata-concatenation pattern `app.services.diagram_service`'s
# own `edge_label_verbosity_issues` checks for the SVG diagram family - a
# relationship label built by mechanically joining a relationship name with
# provenance/confidence/metadata markers (e.g. "raised by · prov · conf")
# instead of writing one short natural phrase. Defined locally rather than
# imported from `diagram_service` - this module stays a lightweight, pure
# QA module (no AIClient/StorageService dependency, see its own docstring),
# and importing the heavier orchestration module here would be the wrong
# dependency direction; the actual check is a few lines of regex, cheap
# enough to keep in sync by hand if either ever needs to change.
_VERBOSITY_DELIMITER_RE = re.compile(r"[·•|]|::|\s/\s")
_VERBOSITY_FIELD_TAG_RE = re.compile(r"[a-zA-Z][a-zA-Z_ ]*\s*[:=]\s*[a-zA-Z]")
_MAX_RELATIONSHIP_TYPE_WORDS = 4


def _relationship_label_verbosity_issue(rel_type: str) -> str | None:
    text = rel_type.strip()
    if not text:
        return None
    if _VERBOSITY_DELIMITER_RE.search(text):
        return f'relationship type "{text}" joins multiple segments with a delimiter - write ONE natural phrase instead'
    if _VERBOSITY_FIELD_TAG_RE.search(text):
        return f'relationship type "{text}" reads as a field-name/value tag, not a relationship phrase'
    word_count = len(text.split())
    if word_count > _MAX_RELATIONSHIP_TYPE_WORDS:
        return f'relationship type "{text}" is {word_count} words - must be at most {_MAX_RELATIONSHIP_TYPE_WORDS}'
    return None


def _relationship_structure_issues(spec: DiagramSpec) -> list[DiagramQAIssue]:
    """Deliberately does NOT reuse `_entities_share_no_common_property` here
    the way `_instance_issues` does - confirmed, via a real false positive
    while adding this check, that the signal doesn't transfer: an "object"
    visual's instances are meant to share one schema (Car objects all have
    color/speed), but a "relationship" visual's entities are meant to be
    DIFFERENT kinds of things connected by a real relationship (a genuinely
    good SQL JOIN spec has an `orders` table with a `customer_id` property
    and a `customers` table with an `id` property - zero shared property
    names, and entirely correct). The actual, real-data-confirmed smell for
    this representation is specifically the generic/repeated label below."""
    issues: list[DiagramQAIssue] = []
    if spec.relationships:
        # Real, confirmed gap this closes: entity/step labels already get a
        # hard length cap (_LABEL_LENGTH_CAP above); a relationship's own
        # `type` - the text actually drawn on the connector - never did,
        # unlike its own sibling checks here. See
        # _relationship_label_verbosity_issue's own comment for the exact
        # failure mode (metadata-tag concatenation) this catches.
        for rel in spec.relationships:
            verbosity_issue = _relationship_label_verbosity_issue(rel.type)
            if verbosity_issue:
                issues.append(DiagramQAIssue(
                    RELATIONSHIP_LABEL_TOO_VERBOSE,
                    f"Connector {verbosity_issue}. Rewrite it as a short natural phrase (e.g. "
                    "'depends on', 'generates', 'references') - never repeat provenance, confidence, "
                    "timestamps or IDs on the label itself; give that detail its own property/entity "
                    "instead, or leave it out.",
                ))
        type_counts: dict[str, int] = {}
        for rel in spec.relationships:
            rel_type = rel.type.strip().lower()
            if rel_type:
                type_counts[rel_type] = type_counts.get(rel_type, 0) + 1
        total = len(spec.relationships)
        worst_type, worst_count = max(type_counts.items(), key=lambda kv: kv[1], default=("", 0))
        if worst_count >= _GENERIC_RELATIONSHIP_LABEL_MIN_COUNT and worst_count >= total * 0.5:
            issues.append(DiagramQAIssue(
                GENERIC_VISUAL,
                f"The relationship type '{worst_type}' is repeated across {worst_count} of {total} "
                "connections - when most connectors say the same generic thing, that's a sign these "
                "entities don't have a real, specific relationship to diagram. Either give each "
                "connection its own specific, meaningful label, or pick a representation this content "
                "actually needs (process/hierarchy/cycle if there's an order or structure, not a loose "
                "relationship web).",
            ))
    return issues


def _state_machine_issues(spec: DiagramSpec) -> list[DiagramQAIssue]:
    issues: list[DiagramQAIssue] = []
    state_ids = {s.id for s in spec.concept_states if s.id}
    if not state_ids:
        issues.append(DiagramQAIssue(
            MISSING_ENTITY, "A state_machine visual needs at least one `concept_states` entry.",
        ))
        return issues
    dangling = [t for t in spec.transitions if t.from_state not in state_ids or t.to_state not in state_ids]
    if dangling:
        names = ", ".join(f"{t.from_state}->{t.to_state}" for t in dangling[:3])
        issues.append(DiagramQAIssue(
            DANGLING_TRANSITION,
            f"These transitions reference a state that doesn't exist among concept_states: {names}.",
        ))
    return issues


# ---------------------------------------------------------------------------
# Layer 2: semantic QA (one GPT-5-mini structured call)
# ---------------------------------------------------------------------------


class CriterionVerdict(BaseModel):
    model_config = ConfigDict(extra="ignore")

    criterion: str = ""
    passed: bool = True
    detail: str = ""


class ConceptCritique(BaseModel):
    """Structured grading of a concept_experience spec against its own
    stated objectives/message/criteria - never against rendered pixels."""

    model_config = ConfigDict(extra="ignore")

    objective_verdicts: list[CriterionVerdict] = Field(default_factory=list)
    core_message_delivered: bool = True
    core_message_detail: str = ""
    criteria_verdicts: list[CriterionVerdict] = Field(default_factory=list)
    structure_correct: bool = True
    structure_detail: str = ""
    # Diagram-correctness audit (informational, not just visual, per the
    # "abhi jo flowcharts bne rhe h ... wrong bhi bn rhe h" request): mirrors
    # diagram_content_qa.ContentCritique's own `contradicts_source_text`/
    # `unsupported_claims` fields exactly - before this, `structure_correct`
    # above was the ONLY factual-correctness judgment concept_experience ever
    # got, and it is a zero-shot opinion with no access to what THIS course's
    # own text actually says (see `_critique_user_prompt`'s own prompt - it
    # never received a brief or source excerpt at all), unlike the sibling
    # `diagram` (SVG) pipeline which has had this grounding since the
    # Canonical Visual Spec milestone. Stay at the safe default (no claim)
    # whenever no `source_excerpt` was given to check against - see
    # `_critique_user_prompt`'s own conditional.
    contradicts_source_text: bool = False
    contradicts_source_text_detail: str = ""
    unsupported_claims: list[str] = Field(default_factory=list)
    # Mirrors diagram_content_qa.ContentCritique.text_legible - see
    # TEXT_NOT_LEGIBLE's own module-level comment for why this needs its own
    # LLM judgment rather than relying on the deterministic Layer-1 check.
    text_legible: bool = True
    text_legible_detail: str = ""
    # Learning-effectiveness follow-up (see AUDIENCE_MISMATCH/
    # UNNECESSARY_COMPLEXITY above) - `True` means "fine", same polarity as
    # `core_message_delivered`/`structure_correct`/`text_legible` above,
    # never inverted.
    audience_match: bool = True
    audience_match_detail: str = ""
    complexity_appropriate: bool = True
    complexity_appropriate_detail: str = ""


CRITIQUE_SYSTEM = """\
You are a rigorous learning-experience reviewer grading a small static
teaching visual's SPECIFICATION (structure only - entities, steps, states,
labels) against the goals it declares for itself. You never see a rendered
image; judge only whether the given structure, as described, would actually
achieve each stated objective for a learner at the stated level. This
visual is one motionless picture - there is no interaction to grade.

For EACH entry in `learning_objectives`, decide whether the spec's own
entities/steps/states actually support achieving it - not whether the
objective is well-written, whether the STRUCTURE delivers it. Do the same
for EACH entry in `validation_criteria`.

Also judge:
- `core_message_delivered`: does the structure (not just the text of
  core_message itself) actually make that message obvious?
- `structure_correct`: are the entities/relationships/steps/states an
  accurate, sensible representation of the concept (not factually wrong,
  not missing something essential a beginner would need)?
- `text_legible`: is every label/description/property value spelled
  correctly and readable as real words - not a typo a proofreader would
  immediately flag (e.g. "coniJt" instead of "and", "mullivtrabile" instead
  of "multivariable"), not a word with swapped/dropped/duplicated letters,
  and not a sentence whose words are present but scrambled out of readable
  order. This is a LANGUAGE-CORRECTNESS check only, distinct from every
  judgment above - grade it even when everything else about the spec is
  excellent, and set `text_legible_detail` to the exact bad text found when
  `text_legible` is false.
- `audience_match`: given the stated LEARNER LEVEL, is this visual's
  vocabulary and structure genuinely appropriate - not too advanced
  (unexplained jargon, a structure a learner at that level couldn't follow)
  and not condescending for a more advanced level? Set this false only for a
  real, specific mismatch.
- `complexity_appropriate`: does every entity/step/state/property actually
  serve `core_message`/the learning objectives, or does the spec carry extra
  structure that doesn't teach anything beyond what's needed - clutter that
  makes the visual harder to read without making it teach more? A rich but
  genuinely necessary structure is appropriate; one padded with tangential
  detail is not. Set this false only for genuine, specific excess, never
  because the visual is merely detailed.

Be specific and concrete in every `detail` - name exactly what's missing or
wrong, in one sentence, never a generic "could be better."
"""

# Appended to CRITIQUE_SYSTEM only when a source excerpt is actually
# available (see `_critique_user_prompt`'s own conditional) - mirrors
# diagram_content_qa's `_GROUNDING_QUESTION` exactly, same wording/intent,
# applied to a concept_experience spec's entities/steps/states instead of a
# diagram's nodes/edges. Without this, `structure_correct` above is the
# visual's only factual-correctness check, and it has no access to what this
# course's own text actually says about the concept - it can only judge
# self-consistency against the spec's own invented objectives.
_GROUNDING_QUESTION = """

Also judge source-grounding: the course's own written text (given below as
SOURCE TEXT) describes this concept. Does this visual's entities/steps/
states/properties state anything that DIRECTLY CONTRADICTS something the
source text says (not merely absent from it - a reasonable illustrative
detail a textbook author would add is NOT a contradiction)? Set
`contradicts_source_text` true only for a genuine, specific conflict, and
name it exactly in `contradicts_source_text_detail`. Separately, list in
`unsupported_claims` any specific fact a property/label clearly states that
the source text simply does not address either way (neither confirms nor
denies) - leave this empty if every claim is either confirmed by the source
text or is ordinary, reasonable illustrative elaboration. IMPORTANT: this is
judging CONSISTENCY with the course's own text, never independent
scientific truth - if the source text itself were wrong, that is a
different problem this judgment does not cover."""


def _critique_user_prompt(spec: DiagramSpec, *, source_excerpt: str = "") -> str:
    objectives = "\n".join(f"- {o}" for o in spec.learning_objectives) or "(none)"
    criteria = "\n".join(f"- {c}" for c in spec.validation_criteria) or "(none)"
    entities = "\n".join(
        f"- {e.id} (role={e.role}): properties={e.properties}, actions={e.actions}" for e in spec.entities
    ) or "(none)"
    steps = "\n".join(f"- {s.order}. {s.label}: {s.description}" for s in spec.steps) or "(none)"
    source_block = (
        f"\n\nSOURCE TEXT (the course's own ground truth to check consistency against - "
        f"not an external authority, just what this course itself already says):\n{source_excerpt}"
        if source_excerpt.strip() else ""
    )
    return f"""\
CONCEPT: {spec.concept}
REPRESENTATION: {spec.representation}
LEARNER LEVEL: {spec.learner_level or "(not specified)"}
CORE MESSAGE: {spec.core_message}
VISUAL METAPHOR: {spec.visual_metaphor or "(none)"}

LEARNING OBJECTIVES:
{objectives}

VALIDATION CRITERIA:
{criteria}

ENTITIES:
{entities}

STEPS:
{steps}
{source_block}
Grade this specification.
"""


def _numeric_contradiction_issues(spec: DiagramSpec, source_excerpt: str) -> tuple[list[DiagramQAIssue], list[DiagramQAIssue]]:
    """The same deterministic, zero-API-call check `diagram_content_qa.
    _numeric_contradiction_issues` already runs for the sibling `diagram`
    pipeline, applied to a concept_experience spec's entities/steps/states
    instead of nodes/edges - a no-op whenever there's no `source_excerpt` to
    check against. Returns `(confirmed, review)` for the same reason that
    function's own docstring gives: a CONFIRMED mismatch short-circuits the
    LLM critique entirely (stronger evidence than that call's own judgment),
    an AMBIGUOUS short-identifier case rides along and merges with whatever
    the LLM critique separately decides."""
    if not source_excerpt.strip():
        return [], []
    claim_text = "\n".join(
        part for part in (
            spec.title,
            spec.core_message,
            *(
                f"{e.label} " + " ".join(f"{k}: {v}" for k, v in e.properties.items())
                for e in spec.entities
            ),
            *(f"{s.label} {s.description}" for s in spec.steps),
            *(f"{st.label} {st.description}" for st in spec.concept_states),
        ) if part and part.strip()
    )
    confirmed = [
        DiagramQAIssue(issue.reason, issue.detail, deterministic=True)
        for issue in find_numeric_contradictions(claim_text, source_excerpt)
    ]
    review: list[DiagramQAIssue] = []
    for issue in find_identifier_value_issues(claim_text, source_excerpt):
        if issue.reason == IDENTIFIER_VALUE_NEEDS_REVIEW:
            review.append(DiagramQAIssue(issue.reason, issue.detail, deterministic=False))
        else:
            confirmed.append(DiagramQAIssue(issue.reason, issue.detail, deterministic=True))
    return confirmed, review


async def _semantic_issues(
    spec: DiagramSpec, *, ai: AIClient, settings: Settings, source_excerpt: str = "",
) -> list[DiagramQAIssue]:
    """The ONLY producer of `DiagramQAIssue` in this module (and the only
    LLM-judged one across diagram_qa.py + concept_qa.py combined) that is
    NOT a deterministic check - see `DiagramQAIssue.deterministic`'s own
    docstring. Every issue built here explicitly sets `deterministic=False`,
    never the class default, since an AI model's opinion about this spec's
    conceptual correctness must never be mistaken downstream for a Python
    structural check's proven fact. The one exception is the numeric-
    contradiction check right below, which IS deterministic and short-
    circuits this function's own LLM call entirely when confirmed - same
    contract `diagram_content_qa.evaluate_content` already uses."""
    numeric_confirmed, numeric_review = _numeric_contradiction_issues(spec, source_excerpt)
    if numeric_confirmed:
        return numeric_confirmed

    critique = await ai.structured(
        schema=ConceptCritique,
        system=CRITIQUE_SYSTEM + (_GROUNDING_QUESTION if source_excerpt.strip() else ""),
        user=_critique_user_prompt(spec, source_excerpt=source_excerpt),
        model=settings.concept_visual_model,
        purpose=f"concept_qa:{spec.concept}",
        phase="image",
    )
    issues: list[DiagramQAIssue] = []
    for verdict in critique.objective_verdicts:
        if not verdict.passed:
            issues.append(DiagramQAIssue(
                CONCEPT_NOT_CLEAR,
                f"Learning objective not achievable from this spec: \"{verdict.criterion}\" - {verdict.detail}",
                deterministic=False,
            ))
    if not critique.core_message_delivered:
        issues.append(DiagramQAIssue(
            CORE_MESSAGE_NOT_DELIVERED,
            critique.core_message_detail or "The structure doesn't actually deliver `core_message`.",
            deterministic=False,
        ))
    for verdict in critique.criteria_verdicts:
        if not verdict.passed:
            issues.append(DiagramQAIssue(
                CONCEPT_NOT_CLEAR,
                f"Validation criterion failed: \"{verdict.criterion}\" - {verdict.detail}",
                deterministic=False,
            ))
    if not critique.structure_correct:
        issues.append(DiagramQAIssue(
            WRONG_RELATIONSHIP,
            critique.structure_detail or "The entity/relationship structure doesn't correctly represent the concept.",
            deterministic=False,
        ))
    if critique.contradicts_source_text:
        issues.append(DiagramQAIssue(
            CONTRADICTS_SOURCE_TEXT,
            critique.contradicts_source_text_detail
            or "This visual depicts something that contradicts the course's own text.",
            deterministic=False,
        ))
    if critique.unsupported_claims:
        issues.append(DiagramQAIssue(
            SOURCE_GROUNDING_UNSUPPORTED,
            "The course's own text doesn't address: " + "; ".join(critique.unsupported_claims[:5]),
            deterministic=False,
        ))
    if not critique.text_legible:
        issues.append(DiagramQAIssue(
            TEXT_NOT_LEGIBLE,
            critique.text_legible_detail
            or "This visual's labels contain misspelled or scrambled text.",
            deterministic=False,
        ))
    if not critique.audience_match:
        issues.append(DiagramQAIssue(
            AUDIENCE_MISMATCH,
            critique.audience_match_detail
            or "This visual's complexity/vocabulary doesn't suit the stated learner level.",
            deterministic=False,
        ))
    if not critique.complexity_appropriate:
        issues.append(DiagramQAIssue(
            UNNECESSARY_COMPLEXITY,
            critique.complexity_appropriate_detail
            or "This visual includes structure that doesn't serve its core message or objectives.",
            deterministic=False,
        ))
    # Merged in, never short-circuited - see `_numeric_contradiction_issues`'s
    # own docstring on why an ambiguous short-identifier finding must still
    # let this LLM critique run, rather than replacing it.
    issues.extend(numeric_review)
    return issues


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------


async def evaluate_concept_experience(
    spec: DiagramSpec, *, ai: AIClient | None = None, settings: Settings | None = None,
    source_excerpt: str = "",
) -> DiagramQAResult:
    """A no-op pass for every kind except `concept_experience`. Layer 1
    always runs; Layer 2 only runs (spending one LLM call) if Layer 1 found
    nothing wrong - a structurally broken spec is never worth grading
    semantically, and this keeps the common "obviously incomplete" retry
    case free.

    `source_excerpt` (diagram-correctness audit follow-up): the course's own
    chapter prose for this block, when the caller has it - see
    `ImageService.chapter_section_context`'s own docstring for where this
    comes from. Threaded all the way into `_semantic_issues`' source-
    grounding judgment and numeric-contradiction check; blank (the default)
    is always a safe no-op, same degrade-gracefully contract `diagram_
    content_qa.evaluate_content` already keeps for the sibling pipeline."""
    if spec.normalised_kind() != "concept_experience":
        return DiagramQAResult()

    structural = DiagramQAResult(issues=_structural_issues(spec))
    if not structural.passed:
        return structural

    semantic = await _semantic_issues(
        spec, ai=ai or get_ai_client(), settings=settings or get_settings(), source_excerpt=source_excerpt,
    )
    return DiagramQAResult(issues=[*structural.issues, *semantic])
