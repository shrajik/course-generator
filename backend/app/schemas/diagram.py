"""Structured diagram specification.

A diagram is authored by the model as *structure* (nodes/edges), never as
pixels or markup - `app.render.diagram_renderer` turns it into SVG
deterministically. This is what makes flow charts, SmartArt-style lists,
hierarchies and conceptual diagrams reliable: labels can never be garbled the
way a diffusion image model garbles text.
"""

from __future__ import annotations

import ast
import re

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

_AI = ConfigDict(extra="ignore")

# Diagram-correctness audit, real production case: a generated
# architecture_diagram's node `detail` text came back from the model as
# e.g. "label_note: Human access (people)", or - the model folding a whole
# multi-item list into one string, one leaked token per item -
# "bullet1: Policy Simulator or one action at a time; bullet2: Verify
# caller identity before testing" - the model's own internal authoring
# vocabulary for ITS structured output (this module's own field names,
# like `sublabel`, or the "bulletN" convention several other kinds already
# use for a list folded into one string) leaking verbatim into the
# field's actual VALUE instead of being used as the field name alone.
# Every one of these rendered as literal, meaningless text inside a box -
# a real, confirmed defect readers see directly, not a cosmetic one.
# Matched conservatively (only these specific, distinctly-technical
# tokens, never a bare "note:" or "caption:" that could legitimately
# start a real sentence) and at EVERY such occurrence - at the very start
# of the string, or right after a "; "/", " item separator - not just the
# first, since one leaked `detail` string commonly has one such token per
# folded-in list item, confirmed by the real case above where the second
# one ("bullet2:") sat mid-string, past the first semicolon, not at the
# very start.
_LEAKED_META_PREFIX = re.compile(
    r"(^|[;,]\s*)(?:label[_ ]?note|sub[_ ]?label|bullet[_ ]?\d+)\s*:\s*", re.IGNORECASE
)


def _strip_leaked_authoring_prefix(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return _LEAKED_META_PREFIX.sub(r"\1", value)


def _coerce_null_strings_to_default(cls: type[BaseModel], data: Any) -> Any:
    """A structured-output model occasionally emits an explicit JSON `null`
    for a field that doesn't apply to this particular spec/node/edge (e.g.
    `graph_type`/`x_label`/`y_label` on a flow_chart, which has no graph at
    all) rather than omitting it - valid JSON, but every field in this
    module is declared as a plain `str` (never `str | None`, so an absent
    field already defaults to "" on its own), so Pydantic rejected the
    whole diagram over one cosmetic `null`. A real, confirmed case: an
    otherwise-fine flow_chart repair attempt was discarded and the block
    left permanently blank purely because of this. Coerces any such `None`
    back to that field's own string default before validation runs -
    never touches a field that's genuinely meant to accept `None` (every
    `... | None` field in this module, e.g. `x_pct`/`gantt_start` overrides,
    is untouched, since its annotation isn't bare `str`)."""
    if not isinstance(data, dict):
        return data
    for name, field in cls.model_fields.items():
        if field.annotation is str and name in data and data[name] is None:
            data[name] = field.default if isinstance(field.default, str) else ""
    return data


def _parses(expression: str) -> bool:
    """Cheap, dependency-free syntax check (stdlib `ast` only - this module
    stays free of any app.render/app.services import, same as every other
    schema module) used only to reject an obviously-malformed function
    expression at is_usable() time, before the raster-illustration fallback
    would otherwise be reached. The actual safe, whitelisted evaluation at
    render time is app.render.graph_math.safe_eval - this check is a cheaper
    pre-filter, not a substitute for it."""
    try:
        ast.parse(expression, mode="eval")
        return True
    except (SyntaxError, ValueError):
        return False

DIAGRAM_KINDS = (
    "flow_chart",
    "process",
    "cycle",
    "hierarchy",
    "comparison",
    "smart_art",
    "conceptual",
    "concept_map",
    "schematic",
    "concept_experience",
    "data_flow_diagram",
    "er_diagram",
    "swimlane",
    "graph",
    "pyramid",
    "matrix",
    "radial_mindmap",
    "venn",
    "chevron_process",
    "timeline",
    "staircase_process",
    "balance_comparison",
    "nested_circles",
    "network_mesh",
    "decision_tree",
    "fishbone",
    "layered_diagram",
    "gantt_chart",
    "funnel",
    "honeycomb",
    "puzzle_pieces",
    "gears_process",
    "donut_segments",
    "pie_wedge",
    "wavy_journey_path",
    "progress_rings",
    "orbit_diagram",
    "bridge_process",
    "chain_links",
    "flower_petal",
    "hourglass_diagram",
    "org_chart",
    "spectrum",
    "iceberg",
    "feedback_loop_process",
    "causal_loop",
    "input_process_output",
    "ranked_bars",
    "acronym_breakdown",
    "bowtie_diagram",
    # circuit_schematic: real wire/node electrical topology - a STRUCTURE
    # (which terminals are actually tied to which node), not a sequence. See
    # its own comment below RELATIONSHIP_KINDS.
    "circuit_schematic",
    # raci_matrix/decision_matrix/quadrant_bubble_chart/kanban_board/
    # sipoc_diagram/value_chain/gauge_chart/tree_map/sankey_flow: see each
    # one's own comment in RELATIONSHIP_KINDS/SEQUENTIAL_KINDS below for why
    # it joins the family it joins.
    "raci_matrix",
    "decision_matrix",
    "quadrant_bubble_chart",
    "kanban_board",
    "sipoc_diagram",
    "value_chain",
    "gauge_chart",
    "tree_map",
    "sankey_flow",
    # architecture_diagram: real system/cloud/network architecture with
    # components GROUPED INSIDE bigger boxes (services inside a VPC inside
    # an account) - a genuinely different family from every other kind
    # here, which draw one flat shape per node: this one draws CONTAINERS
    # that visually hold their own children, via `DiagramNode.parent_id`/
    # `shape_role == "container"` (see those fields' own docstrings). A
    # STRUCTURE (which things are grouped where, and how they connect), not
    # a sequence - joins RELATIONSHIP_KINDS below.
    "architecture_diagram",
    # periodic_table: the real, fixed 118-element grid (app.render.
    # periodic_table_data) - a REFERENCE, not a structure or a sequence the
    # model authors at all (same reasoning `toc` is never AI-authored -
    # app.course.document.builder's TOC page - applied here: a periodic
    # table has exactly one scientifically correct layout, so the model
    # only ever supplies WHICH cells to highlight/annotate via `nodes`,
    # never the grid itself). Root-cause fix (production course audit): two
    # real courses generated a periodic table as a raster `illustration`
    # instead, and the image model fabricated plausible-looking but
    # chemically WRONG pictures - duplicated element symbols, duplicated/
    # wrong group numbers - which no existing check caught (text-legibility
    # and topical-relevance QA, not scientific-correctness QA). Joins
    # neither SEQUENTIAL_KINDS nor RELATIONSHIP_KINDS below, same reasoning
    # "graph" already documents - it's a third family, not a sequence or an
    # arbitrary labelled-relationship network.
    "periodic_table",
    # strategy_diamond: Hambrick & Fredrickson's "strategy diamond" - one
    # central premise (e.g. "Economic Logic") with its supporting elements
    # (Arenas, Differentiators, Vehicles, Staging & Pacing, ...) arranged
    # evenly around it, each joined to the centre by a line - a STRUCTURE
    # (what supports the central premise), not a sequence. Joins
    # RELATIONSHIP_KINDS below.
    "strategy_diamond",
    # stage_gate_process/phased_process/converging_arrows/sequence_diagram:
    # four compact alternatives to a long plain flow_chart, added so a
    # genuinely multi-step technical procedure (several checkpoints, several
    # phases, several parallel approaches converging on one result, or a
    # multi-actor request/response exchange) never has to be crammed into
    # one oversized single-file box-and-arrow chain just because flow_chart
    # was the only kind that could express it - a real, confirmed complaint
    # ("itne bde flow chart ache ni lgte" - a flowchart this big doesn't
    # look good). See each one's own comment in SEQUENTIAL_KINDS/
    # RELATIONSHIP_KINDS below for which family it joins.
    "stage_gate_process",
    "phased_process",
    "converging_arrows",
    "sequence_diagram",
    # flow_network: the real, structural fix for a genuine gap -
    # `data_flow_diagram` whose real connections branch, merge or loop back
    # (see `DiagramService._dfd_branching_issue`) had exactly ONE escape
    # hatch before this existed: retry into `swimlane`, which needs 2+
    # distinct lanes/actors - content with no natural actor/role grouping
    # at all (a pure algorithm, a decision cascade, a state machine with no
    # "who does this" dimension) could still fail THAT too, leaving
    # withholding as the only outcome even though the content's own
    # connections were perfectly real and drawable. Researched against
    # real-world precedent rather than invented from scratch: a layered/
    # leveled DAG (the universal way CI/CD and data-pipeline tools draw
    # branching, merging, looping workflows - Jenkins, Airflow, Mermaid's
    # own default `graph` layout). UNCONSTRAINED by topology or lane count -
    # see `is_usable()`'s generic fallback below, which only requires real
    # edges - so this is always a genuine, correctly-drawn option for ANY
    # branching/merging/looping content, guaranteeing this family of content
    # is never withheld purely for lack of a shape that fits.
    # STRUCTURES (what connects to what), not sequences - joins
    # RELATIONSHIP_KINDS below, same family as network_mesh/decision_tree.
    #
    # `radial_flow` (a radial/circular flow - Microsoft's own "Radial
    # Cluster"/"Radial List" SmartArt relationship layout - used to fill the
    # same role for an ecosystem/interconnection diagram with no implied
    # top-to-bottom narrative) is now RESTRICTED (real, confirmed client
    # feedback: its look read as visually weaker next to the newer smart_art
    # wheel styles built for the same "several related things around a
    # centre" shape - see DiagramService.DIAGRAM_SYSTEM's own restriction
    # bullet). `flow_network` alone now covers this family's "never withheld
    # for lack of a shape" guarantee when the real directed edges matter;
    # `smart_art` covers it when they don't. The kind stays registered
    # (never removed) only so an existing radial_flow diagram's own
    # correction/regeneration can still pin to it, same as `swimlane`.
    "flow_network",
    "radial_flow",
    # canary_deploy: a real, confirmed gap (the client's own pasted spec
    # explicitly asked for this and blue_green_deploy by name) - gradual,
    # OBSERVED traffic shift from an old version to a new one across a few
    # stages (5% -> 25% -> 50% -> 100%), a genuinely different visual
    # metaphor (a traffic-split bar per stage - see `_layout_canary_
    # deploy`) from every other ordered kind here, none of which carry a
    # real proportion per step. Joins SEQUENTIAL_KINDS below - the stages
    # happen strictly in this order over time.
    "canary_deploy",
    # blue_green_deploy: two environments that exist AT THE SAME TIME (one
    # live, one standby) with traffic routed to whichever is currently
    # active - a STRUCTURE (which one is live right now, and the routing
    # between them), not a time sequence of steps that happen one after
    # another - same reasoning `hourglass_diagram`'s "two opposing
    # categorisations, not a time sequence between them" already documents.
    # Joins RELATIONSHIP_KINDS below.
    "blue_green_deploy",
    # class_diagram: a real, confirmed gap (research-driven - see UML class
    # diagram notation) - genuine OOP/software-design structure (a class's
    # own attributes/methods compartments, inheritance/implements/
    # composition/aggregation between classes) that NO other kind actually
    # draws: `hierarchy`/`architecture_diagram` have no attribute/method
    # compartments or UML relationship markers at all, and `er_diagram`'s
    # diamond-relationship notation is for DATA entities, not CODE classes.
    # A STRUCTURE (which classes relate to which, and how), not a
    # sequence - joins RELATIONSHIP_KINDS below. See DiagramNode.class_
    # attributes/class_methods and DiagramEdge.label's own docstrings for
    # the exact authoring convention.
    "class_diagram",
    # organic_mindmap: a real, confirmed gap left behind by `radial_
    # mindmap`'s own restriction above - that kind is still registered but
    # steered away from on fresh generation, and nothing else in this
    # module draws the genuinely different Buzan-style visual language a
    # brainstorm/overview topic calls for: short KEYWORD labels sitting
    # directly ON a curved, tapering branch line (never inside a circle or
    # box), colour-coded per main branch and inherited by its own sub-
    # branches, radiating organically outward from one central topic.
    # `radial_mindmap`'s own circle-and-spoke look is a structurally
    # different metaphor (every idea boxed and explicitly wired), not a
    # substitute. A STRUCTURE (a topic and its branching sub-ideas), not a
    # sequence - joins RELATIONSHIP_KINDS below.
    "organic_mindmap",
)

# Root-cause fix (kind-selection drift, confirmed twice this session: a
# newly-added kind silently missing its own mention in one of the two
# model-facing prompts that need to know about it - `app.agents.prompts.
# WRITER_SYSTEM`, which decides WHICH kind to request, and
# `app.services.diagram_service.DIAGRAM_SYSTEM`, which tells the
# spec-authoring model HOW to actually build one). A real, confirmed case
# when this registry was introduced: 7 kinds (`conceptual`, `spectrum`,
# `iceberg`, `feedback_loop_process`, `causal_loop`, `input_process_output`,
# `ranked_bars`) had a full authoring bullet in `DIAGRAM_SYSTEM` but were
# NEVER mentioned in `WRITER_SYSTEM` at all - meaning the model that decides
# which kind to request could never have picked them, regardless of how
# well `DIAGRAM_SYSTEM` would have handled one. `test_diagram_service.py`'s
# drift-guard test asserts every kind in `DIAGRAM_KINDS` is mentioned by
# name in BOTH prompt strings, with exactly the two deliberate, documented
# exceptions below - not a loophole, a reviewed list, so a future exception
# has to be added here explicitly (and explain why) rather than the test
# just silently stop checking a kind.
DIAGRAM_KIND_PROMPT_DRIFT_EXCEPTIONS = {
    # A pre-existing alias for `concept_map` (identical renderer/dispatch -
    # see `_layout_concept_wheel`'s own `kind in ("concept_map",
    # "conceptual")` dispatch) kept only so a document saved under the old
    # name still renders - never something new content should be authored
    # as, so neither prompt ever needs to tell a model to pick it.
    "conceptual",
    # Not authored through this file's `diagram_kind` pipeline at all -
    # `image_kind: concept_experience` is a separate, purpose-built system
    # (`app.services.concept_visual_service`) for one nameable technical
    # concept (a class/object, a data structure, a protocol handshake);
    # `WRITER_SYSTEM` tells the model to pick it explicitly BEFORE it would
    # ever reach `diagram_kind`/`DIAGRAM_SYSTEM`, so `DIAGRAM_SYSTEM` itself
    # never needs its own mention of it.
    "concept_experience",
}

# "graph" is its own, third family - neither a sequence nor a labelled-box
# relationship, so it deliberately joins neither SEQUENTIAL_KINDS nor
# RELATIONSHIP_KINDS below. _kind_conflicts (app.services.diagram_service)
# only ever flags a conflict for a hint that IS in one of those two tuples,
# so leaving "graph" out of both is what keeps it safely inert there.
# periodic_table joins neither for the same reason - see its own comment in
# DIAGRAM_KINDS above.

# Kinds that show a SEQUENCE (steps happen in this order) - as opposed to
# concept_map, which shows a STRUCTURE (things and how they relate, with no
# implied order). Used to detect when the model picked a sequential kind for
# what was actually requested as a relationship diagram - see
# DiagramService._kind_family_matches. data_flow_diagram and swimlane are
# both sequential (data/work moves from node to node, across lanes for
# swimlane); er_diagram is a structure (entities and their relationships
# have no inherent order), so it joins RELATIONSHIP_KINDS instead.
SEQUENTIAL_KINDS = (
    "flow_chart", "process", "cycle", "data_flow_diagram", "swimlane", "chevron_process", "timeline",
    "staircase_process", "gantt_chart",
    # funnel: stages narrow top-to-bottom in a fixed order (the top of the
    # funnel happens before the bottom) - a real sequence, not just a
    # pyramid-style size ordering (see "pyramid"'s own comment below on
    # that distinction). gears_process: numbered, left-to-right steps of
    # one mechanism, same ordered-sequence reasoning as chevron_process.
    "funnel", "gears_process",
    # wavy_journey_path: numbered milestones along a roadmap, in order.
    # bridge_process: numbered steps crossing the bridge, in order.
    # chain_links: each link depends on/follows the one before it (a chain
    # of causation/dependency, not a static set) - same reasoning as
    # funnel above, not a size/importance ordering.
    "wavy_journey_path", "bridge_process", "chain_links",
    # feedback_loop_process: a linear sequence of steps, same ordered
    # reasoning as "process" - it just ALSO draws one explicit "revise and
    # go back" return edge partway through, unlike "cycle" (which loops
    # back to the very first step every time by definition).
    # input_process_output: input happens, then processing, then output -
    # a genuine three-stage time sequence, not a static structure.
    "feedback_loop_process", "input_process_output",
    # kanban_board: columns are ordered workflow STAGES (To Do -> In
    # Progress -> Done) a card moves through left to right, over time - same
    # "stages happen in this order" reasoning swimlane already documents,
    # just one shared board instead of per-actor lanes.
    # sipoc_diagram: Suppliers -> Inputs -> Process -> Outputs -> Customers
    # is a fixed, ordered process-mapping sequence - same reasoning
    # input_process_output already documents, just five stages instead of
    # three.
    # value_chain: Porter's primary activities run in a fixed left-to-right
    # order (inbound logistics -> operations -> outbound logistics ->
    # marketing & sales -> service) ending in a margin - same ordered-chain
    # reasoning chevron_process already documents.
    # sankey_flow: a quantity actually MOVES from a left-column node to a
    # right-column node - a real flow over time/stages, same reasoning
    # data_flow_diagram already documents, not a static structure.
    "kanban_board", "sipoc_diagram", "value_chain", "sankey_flow",
    # stage_gate_process: stages run left-to-right in a fixed order, with an
    # explicit gate/checkpoint between consecutive stages - same ordered-
    # chain reasoning chevron_process/bridge_process already document.
    # phased_process: phases run top-to-bottom in a fixed order, and the
    # steps within one phase run left-to-right in a fixed order - the same
    # "stages happen in this order" reasoning swimlane/kanban_board already
    # document, just grouped into phases instead of per-actor lanes or
    # workflow columns.
    # sequence_diagram: messages happen strictly in time order, top to
    # bottom (the classic UML sequence-diagram convention) - as sequential
    # as a diagram gets.
    "stage_gate_process", "phased_process", "sequence_diagram",
    # canary_deploy: see its own comment in DIAGRAM_KINDS above - stages
    # happen strictly in this order over time (a real, observed traffic
    # shift), same ordered-chain reasoning as stage_gate_process.
    "canary_deploy",
)
RELATIONSHIP_KINDS = (
    "concept_map", "conceptual", "hierarchy", "schematic", "er_diagram", "matrix", "radial_mindmap", "venn",
    "balance_comparison", "nested_circles", "network_mesh", "decision_tree", "fishbone",
    # honeycomb/puzzle_pieces: a set of related components with no inherent
    # before/after order - the same reasoning "concept_map" already
    # documents (a STRUCTURE, not a SEQUENCE).
    "honeycomb", "puzzle_pieces",
    # donut_segments/pie_wedge: categories that together make up one whole,
    # with no inherent order. progress_rings: a set of independent metrics,
    # not a sequence. orbit_diagram/flower_petal: a central theme and its
    # surrounding related sub-topics, same "structure, not sequence"
    # reasoning as concept_map/radial_mindmap. hourglass_diagram: two
    # opposing framings (cost/value, before/after as CATEGORIES, not a time
    # sequence between them) - same reasoning balance_comparison already
    # documents. org_chart: a role tree with depth, same reasoning
    # hierarchy already documents.
    "donut_segments", "pie_wedge", "progress_rings", "orbit_diagram", "flower_petal",
    "hourglass_diagram", "org_chart",
    # spectrum: positions along a continuum, with no inherent before/after
    # order between the labelled positions themselves (a political
    # spectrum, a pH scale) - a STRUCTURE, same reasoning as matrix.
    # iceberg: visible/hidden layers of ONE idea, not a time sequence -
    # same reasoning hourglass_diagram's "categories, not a sequence"
    # already documents. causal_loop: cause-and-effect relationships
    # between factors (which can themselves cycle back on each other) -
    # a STRUCTURE of causal links, same reasoning network_mesh already
    # documents, not an ordered procedure. ranked_bars: a set of factors
    # ordered by MAGNITUDE (importance/frequency/score), not by when they
    # happen - same "ordered but not a sequence of steps" reasoning
    # "pyramid" documents below, close enough to this family to join it
    # rather than stand alone a third time.
    "spectrum", "iceberg", "causal_loop", "ranked_bars",
    # acronym_breakdown: the letters of a named acronym (PEST, SWOT, SMART)
    # have a fixed CONVENTIONAL order (the acronym's own spelling), not a
    # time sequence of steps that happen one after another - same "ordered
    # but not a sequence of steps" reasoning as ranked_bars/pyramid just
    # above, not a process diagram.
    "acronym_breakdown",
    # bowtie_diagram: causal links (causes->event->consequences, barriers
    # sitting on those links) are a STRUCTURE of relationships, same
    # reasoning causal_loop/network_mesh already document above - not a
    # time sequence of steps happening one after another.
    "bowtie_diagram",
    # circuit_schematic: which terminals are actually wired to which shared
    # node is a STRUCTURE (a parallel pair ties two components to the SAME
    # two nodes; a series pair does not) - there's no time order between
    # "component A" and "component B" sitting on the same circuit, the same
    # reasoning network_mesh/concept_map already document above.
    "circuit_schematic",
    # architecture_diagram: containment (what's grouped where) plus
    # connections between leaf components is a STRUCTURE, same reasoning
    # er_diagram/network_mesh already document above - not a sequence of
    # steps that happen one after another in time.
    "architecture_diagram",
    # raci_matrix: a role x task responsibility GRID with no inherent
    # before/after order between tasks - same reasoning `matrix`/
    # `comparison` already document, just RACI-coded cells instead of free
    # text.
    # decision_matrix: a weighted criteria x option scoring GRID - same
    # "structure, not sequence" reasoning as raci_matrix just above.
    # quadrant_bubble_chart: items plotted at real (x, y) positions in a
    # labelled 2D field - same reasoning `matrix`'s own 4-quadrant case
    # already documents, just continuous positions instead of 4 fixed
    # cells.
    # gauge_chart: one or more independent metric readings on their own
    # dial - same "a set of independent metrics, not a sequence" reasoning
    # `progress_rings` already documents.
    # tree_map: nested rectangles sized by proportion - a containment
    # STRUCTURE with no inherent order between sibling rectangles, same
    # reasoning `nested_circles`/`architecture_diagram` already document,
    # just area-encoded instead of ring/box-encoded.
    "raci_matrix", "decision_matrix", "quadrant_bubble_chart", "gauge_chart", "tree_map",
    # strategy_diamond: see its own comment in DIAGRAM_KINDS above - a
    # central premise and its supporting elements, not a time sequence.
    "strategy_diamond",
    # converging_arrows: several independent sources/approaches/causes
    # funnel into ONE shared result - the sources themselves have no
    # before/after order relative to each other (they're parallel
    # alternatives, not steps of one procedure), same "a STRUCTURE of
    # causal links" reasoning bowtie_diagram/causal_loop already document.
    "converging_arrows",
    # flow_network/radial_flow: see their own comment in DIAGRAM_KINDS above
    # - a STRUCTURE of real connections (which node feeds which, including a
    # genuine branch, merge or loop-back), same "a relationship IS its
    # connections" reasoning network_mesh/er_diagram already document.
    "flow_network", "radial_flow",
    # blue_green_deploy: see its own comment in DIAGRAM_KINDS above - two
    # environments that both exist right now (one live, one standby), not
    # a time sequence of steps.
    "blue_green_deploy",
    # class_diagram: see its own comment in DIAGRAM_KINDS above - which
    # classes relate to which (inheritance/composition/aggregation/
    # association), not a time sequence of steps.
    "class_diagram",
    # organic_mindmap: see its own comment in DIAGRAM_KINDS above - one
    # central topic branching into related sub-ideas, same "a central
    # theme and its surrounding related sub-topics" reasoning
    # orbit_diagram/flower_petal/radial_mindmap already document, not a
    # time sequence of steps.
    "organic_mindmap",
)
# "pyramid" deliberately joins neither tuple, the same reasoning "graph"
# already documents above: its layers have a top-to-bottom ORDER (narrowest
# to widest, or the reverse for a funnel) but aren't a sequence of STEPS that
# happen one after another in time - so a sequential-vs-relationship hint
# conflict check (_kind_conflicts, app.services.diagram_service) shouldn't
# flag it against either family.


def max_nodes_for(kind: str) -> int:
    """The node-count ceiling `is_usable()` enforces for a given
    `normalised_kind()` - shared with `DiagramService` (which needs the same
    number to tell "too few nodes to be a real diagram" apart from "too many
    nodes, worth a consolidation retry" - see
    DiagramService._exceeds_node_cap) so the two never drift apart."""
    if kind in ("er_diagram", "architecture_diagram"):
        # architecture_diagram: containers themselves count as nodes too
        # (unlike most RELATIONSHIP_KINDS members, where every node is a
        # visible "thing" in its own right) - a realistic architecture
        # diagram might have 2-4 nested containers plus 10-15 leaf
        # components, well past the generic ceiling sized for one flat
        # structure of visible things. Same number er_diagram already
        # uses for the same "grouping/attribute nodes multiply the count"
        # reasoning.
        return 24
    if kind == "puzzle_pieces":
        # app.render.diagram_renderer._layout_puzzle_pieces draws a FIXED
        # ~130px-wide piece per node in a single growing-wider row (like
        # chevron_process) - unlike honeycomb (more nodes only add rows,
        # never width), more pieces here directly shrinks the effective
        # on-page font once the canvas is displayed at CONTENT_WIDTH. 6 is
        # the largest count that still clears MIN_READABLE_PX
        # (app.services.diagram_render_qa) at that kind's own label size -
        # confirmed by the same math RING_LABEL_SIZE's own comment uses.
        return 6
    if kind == "gears_process":
        # Same reasoning as puzzle_pieces just above - a single row that
        # grows wider per node (app.render.diagram_renderer._layout_gears_
        # process). 5 is the largest count that still clears
        # MIN_READABLE_PX at this kind's own label size.
        return 5
    if kind in ("progress_rings", "chain_links", "donut_segments"):
        # A single row (progress_rings/chain_links, same "grows wider per
        # node" reasoning as puzzle_pieces/gears_process above) or a ring
        # whose per-segment label space shrinks as segments are added
        # (donut_segments) - 6 is the largest count that still clears
        # MIN_READABLE_PX for each of these at their own label size.
        return 6
    if kind == "pie_wedge":
        return 7
    if kind == "orbit_diagram":
        # One node per concentric ring - more than a handful of rings
        # around one hub reads as clutter, not clarity.
        return 5
    if kind == "bridge_process":
        # A fixed-width arch (app.render.diagram_renderer._layout_bridge_
        # process) - more steps only cram the same arc tighter, never add
        # width the way a straight row would.
        return 5
    if kind == "wavy_journey_path":
        # A long wave with many milestones reads as clutter, not a clean
        # roadmap - 8 is the largest count this kind stays legible at.
        return 8
    if kind == "timeline":
        # _layout_timeline sizes each card to its own longest WORD so a
        # label is never force-broken mid-word (see the card-width sizing
        # loop's own comment) - the tradeoff is that the row's total width
        # grows with both node count and label length, unlike a
        # fixed-width-per-node kind. Confirmed via `validate_rendered_svg`:
        # 6 real-world milestone words (e.g. "Planning"/"Launch"/
        # "Support") stay clean, 7 already drops below the 11px
        # readability floor once scaled to the page - 6 is the safe cap.
        return 6
    if kind == "flower_petal":
        return 7
    if kind == "hourglass_diagram":
        # Split across two halves (see _layout_hourglass_diagram's own
        # docstring) - 6 total keeps each half at a readable 3-ish layers.
        return 6
    if kind == "spectrum":
        # A single horizontal line with labels alternating above/below it
        # (see _layout_spectrum) - more than a handful of positions
        # crowds the one line they all share.
        return 8
    if kind == "acronym_breakdown":
        # A single row of fixed-size hexagons (see
        # _layout_acronym_breakdown) - real acronyms this kind targets
        # (PEST=4, SWOT=4, SMART=5, PESTEL=6, ADDIE=5) rarely exceed 8
        # letters; past that, a single-row chain reads as clutter rather
        # than a quick acronym breakdown.
        return 8
    if kind == "radial_flow":
        # A numbered circle per node, evenly spaced on a growing ring (see
        # `_layout_radial_flow`) - more nodes only make the ring (and its
        # canvas) wider, never the per-circle font bigger; confirmed via
        # `validate_rendered_svg` that 9 circles is the first count whose
        # label text drops below the 11px readability floor once the
        # canvas is scaled to fit the page, while 8 stays clean.
        return 8
    if kind == "bowtie_diagram":
        # One shared event + a cause fan + a consequence fan + up to two
        # barrier stacks (see _layout_bowtie_diagram) - all drawn from the
        # SAME flat `nodes` list split by `shape_role`/`lane`, so the cap
        # covers every role combined: 1 event, ~4 causes, ~4 consequences,
        # ~2+2 barriers is a realistic, still-readable real-world bowtie.
        return 14
    if kind == "causal_loop":
        # A ring of factors with curved, polarity-labelled arrows between
        # them (see _layout_causal_loop) - the same crowding reasoning
        # network_mesh/orbit_diagram already apply to a circular layout,
        # tightened further since every edge here also carries a visible
        # +/- badge the ring must leave room for. 6, not the 7 tried
        # first - a real, confirmed case: many long-span edges (crossing
        # several other factors' own positions on the ring, not just
        # adjacent ones) on a dense 7-factor loop could still clip a node
        # the curve had to route near, however much the curve's own bow
        # grows with chord length. VisualPlanner's own guidance keeps the
        # EDGE COUNT sparse too (favour a single loop plus a small number
        # of real cross-links over a dense arbitrary graph).
        return 6
    if kind == "input_process_output":
        # Three zones (input/process/output, see _layout_ipo) sharing one
        # canvas width - the generic SEQUENTIAL_KINDS ceiling of 14 would
        # cram far more steps into the narrower "process" zone than it
        # can stay legible at.
        return 9
    if kind == "circuit_schematic":
        # Unlike every other RELATIONSHIP_KINDS member, this one routinely
        # draws SEVERAL independent circuit panels at once (e.g. "valid
        # series" / "valid parallel" / two invalid variants side by side -
        # see DiagramNode.lane's circuit_schematic meaning) - the generic 9-
        # node ceiling was sized for ONE structure, not a small multiple of
        # 3-5 junction nodes each. 30 comfortably covers a handful of small
        # (<=6-node) panels without opening the door to one sprawling,
        # illegible single circuit.
        return 30
    if kind == "gauge_chart":
        # A row of side-by-side semicircular dials (see _layout_gauge_chart)
        # - same "a single row that grows wider per node" reasoning
        # progress_rings already documents above, same cap.
        return 6
    if kind == "tree_map":
        # The whole point of a treemap is showing MANY proportional
        # categories at once, so this earns a higher ceiling than the
        # generic 9, closer to the SEQUENTIAL_KINDS allowance - a smaller
        # minority-share tile simply not having room for its OWN label is
        # the normal, expected treemap convention every real treemap tool
        # uses (it still shows its own coloured area, plus its name/detail
        # in the Key table below - see _draw_treemap_tile's own 200px
        # label-safe-width gate), not a defect this cap needs to avoid.
        return 16
    if kind == "stage_gate_process":
        # A single row that grows wider per node, gates included (see
        # _layout_stage_gate_process) - same "grows wider per node" reasoning
        # gears_process/puzzle_pieces already document, same style of cap.
        return 7
    if kind == "phased_process":
        # Phases stack vertically (steps within one phase grow wider), so
        # this earns a higher ceiling than a single-row kind - closer to the
        # generic SEQUENTIAL_KINDS allowance, same reasoning tree_map's own
        # higher-than-generic cap documents for a different shape.
        return 12
    if kind == "converging_arrows":
        # A fixed-width apex fan (see _layout_converging_arrows) - the same
        # shape bowtie_diagram's own cause-side fan already uses, same cap
        # reasoning (one result + a realistic number of sources).
        return 7
    if kind == "sequence_diagram":
        # Nodes here are ACTORS/lifelines, not messages - a single row of
        # actor headers that grows wider per actor, same "grows wider per
        # node" reasoning gears_process/puzzle_pieces document, tightened
        # further since more actors also means more criss-crossing message
        # arrows between them. Messages (edges) are NOT capped here -
        # max_edges_for's own default (10_000) already applies, since a
        # realistic exchange between a handful of actors can easily need
        # more messages than actors.
        return 5
    if kind == "canary_deploy":
        # A single row that grows wider per stage (see _layout_canary_
        # deploy) - same "grows wider per node" reasoning gears_process/
        # puzzle_pieces document above. Confirmed via `validate_rendered_
        # svg`: 5 is the largest count that still clears MIN_READABLE_PX
        # at this kind's own box sizing, while 6 already drops below it -
        # a real canary rollout rarely needs more than a handful of
        # traffic-percentage checkpoints anyway.
        return 5
    if kind == "blue_green_deploy":
        # The whole point is exactly TWO environments (see _layout_blue_
        # green_deploy's own docstring) - a third+ card has nowhere
        # meaningful to go in this shape (no third "colour" in the
        # convention, no second router arrow drawn for it).
        return 2
    if kind == "organic_mindmap":
        # Unlike `radial_mindmap` (which flattens anything past its own
        # 2-level ring onto the nearest ring-1 ancestor), this kind lays
        # out genuine arbitrary-depth branching - more sub-ideas still
        # read cleanly since each is just a short keyword riding its own
        # thin curved branch, not a boxed node competing for layout space.
        # 14 matches `bowtie_diagram`'s own "more nodes, still readable"
        # precedent above, well past the generic default of 9.
        return 14
    if kind == "flow_network":
        # Real, confirmed gap: with no entry here, this kind fell through
        # to the generic default of 9 below - but `flow_network` exists
        # specifically to replace `swimlane` for content a simple sequence
        # can't express (genuine branching, multi-parent convergence,
        # skip-ahead, loop-back - see this kind's own prompt section), so
        # it routinely NEEDS more nodes than a plain sequential chain to
        # say anything real: a realistic CI/CD release pipeline or a
        # zero-trust access flow with several converging revocation
        # triggers both confirmed at 13-14 nodes on a genuine, otherwise
        # clean generation - the 9-node cap forced BOTH into a needless
        # consolidation retry purely on count, independent of model
        # quality. 16, not just the generic SEQUENTIAL_KINDS ceiling of
        # 14 - a branching/converging DAG's own layered-row layout stays
        # legible past a plain chain's own "wall of boxes" complaint
        # (`flow_chart`/`process`'s own tighter cap just above exists for
        # exactly that complaint, which doesn't apply here: several
        # nodes share a row instead of stacking one long single-file
        # column), so a little more headroom than a pure sequence is
        # safe.
        return 16
    if kind in ("flow_chart", "process", "data_flow_diagram"):
        # A real, confirmed complaint ("itne bde flow chart ache ni lgte" -
        # a flowchart this big doesn't look good): the generic SEQUENTIAL_
        # KINDS ceiling of 14 let a single-file box-and-arrow chain grow to
        # 10-13 nodes and still ship as ONE diagram, well past where it
        # reads as clear rather than a wall of boxes - and well past the
        # point where stage_gate_process/phased_process/converging_arrows/
        # sequence_diagram (see DIAGRAM_KINDS' own comment on why those
        # four exist) would have been the better shape. 9 is tight enough
        # that the model's own consolidation retry (DiagramService) fires,
        # naming those four kinds as the preferred fix, well before a chain
        # gets unwieldy - and _linear_chain_split still splits a genuine
        # pure chain losslessly if the model ships one anyway.
        # data_flow_diagram shares this same cap, not the generic 14 (a real,
        # confirmed instance of the identical complaint: a 12-node DFD chain
        # of large ~260px process circles reads as even MORE of "a wall of
        # boxes" than a flow_chart would at the same node count, since each
        # DFD node is physically bigger - see _layout_dfd/_DFD_PROCESS_R).
        # DFD has no stage_gate_process-style alternate shape to switch to
        # (its own entity/store/process typing is a distinct notation, not a
        # generic sequential chain), so only the split path applies to it -
        # see _LINEAR_SPLITTABLE_KINDS, which _layout_dfd's own "deliberately
        # linear, never branching" contract makes provably safe to extend to.
        return 9
    if kind in SEQUENTIAL_KINDS:
        return 14
    return 9


# Edge-count ceiling - the counterpart `max_nodes_for` never had. A
# real, confirmed gap: `max_nodes_for` stops a relationship-shaped diagram
# from accumulating too many NODES, but nothing ever stopped it from wiring
# an edge between every pair of nodes the model could think to relate -
# "not every relationship deserves a visible arrow" (the request's own
# phrasing) had no code backing it at all, only a prompt request for
# causal_loop specifically to "keep the loop sparse." Scoped to the three
# kinds whose own prompt sections explicitly invite a RICH web of labelled
# relationships (concept_map, er_diagram, network_mesh) - every other
# relationship kind (hierarchy, comparison, venn, fishbone, decision_tree...)
# is already structurally bounded by its own shape (a tree has at most
# node_count - 1 edges; a comparison/venn has a small fixed few) and needs
# no separate ceiling. Scaled to node count rather than a flat number -
# a 24-node er_diagram legitimately needs more edges than a 4-node one - with
# a floor so a small diagram still gets room for every relationship it
# plausibly needs.
#
# Tightened from the original 1.5x/floor-6 (confirmed too loose by a real
# client complaint): a 6-node "AWS IAM Authorization Model" diagram with 8
# edges - already more than half of all 15 possible pairs on 6 nodes -
# sailed through the old cap (max(6, round(6*1.5)) == 9) and rendered as a
# genuinely confusing wall of crossing/converging arrows ("too many arrows,
# confusing" - the client's own words). 1.5x/floor-6 was sized for how many
# relationships a model could plausibly WANT to express; it never asked how
# many a reader could still follow at a glance. 1.2x/floor-4 keeps the same
# "scales with node count, floor for small diagrams" shape but pulls the
# ceiling down to roughly what a clean ring/mesh layout can actually show
# without becoming spaghetti - the same 6-node case now caps at 7, so 8
# relationships forces a real consolidation retry instead of rendering as-is.
def max_edges_for(kind: str, node_count: int) -> int:
    """The edge-count ceiling `DiagramService`'s own corrective retry
    enforces for a given `normalised_kind()` and labelled-node count - see
    this function's own module-level comment for why only these three
    kinds get one. `node_count` is the number of LABELLED nodes (same
    convention `max_nodes_for`'s own caller already uses), not `len(nodes)`."""
    if kind in ("concept_map", "er_diagram", "network_mesh", "flow_network", "radial_flow"):
        return max(4, round(node_count * 1.2))
    return 10_000  # effectively unbounded - this kind's own shape already bounds it


# The small, topic-agnostic vocabulary of drawable primitives a "schematic"
# diagram is built from - see SchematicShape. Generic on purpose, and NOT
# physics-specific: "block" is a magnet, a battery, a beaker, a cell wall or
# any two-part rectangular object; "circle" is a cell, an atom/nucleus, a
# planet, a seed or any round object (with an optional smaller labelled
# circle inside it - a nucleus, an embryo, a core); "coil" is a wound coil, a
# spring or a coiled tube/intestine; "gauge" is any dial/meter reading;
# "arrow" is a motion/direction/reaction-progress indicator; "label" is a
# standalone annotation.
#
# Deliberately no "flow" (field lines/current/airflow as a fan of curved
# lines) - retired after it kept producing overlapping/garbled diagrams in
# real courses: its label is positioned purely from its own rotation/length
# with zero awareness of any sibling shape (see the old _draw_flow), so two
# nearby flow shapes (or a flow shape near a gauge/label) reliably collide,
# and the QA geometry check (app.services.diagram_qa) only ever validated
# each shape's own small declared box, never that derived label position -
# so this failure mode shipped straight through the one bounded retry
# without ever being caught. A field/flux/current-direction/wave
# visualization is exactly what image_kind: illustration (illustration_style:
# "textbook") is for instead - a real picture, not a labelled shape - see
# app.services.diagram_service/app.agents.prompts. Any shape already
# persisted with type "flow" from before this change still renders safely:
# _draw_shape falls back to "block" for anything outside SHAPE_TYPES.
SHAPE_TYPES = ("block", "circle", "coil", "gauge", "arrow", "label")


class DiagramNode(BaseModel):
    model_config = _AI

    id: str = ""
    label: str = ""
    detail: str = ""
    # hierarchy: depth (0 = root). concept_map: 0 = the central/focal thing
    # being explained, >=1 = a labelled component/relationship around it.
    # radial_mindmap: same convention as concept_map - 0 = the one central
    # topic (the hub), >=1 = a branch at that depth from the centre (a
    # branch's own children, if any, connect to it via `edges`, same as
    # hierarchy). organic_mindmap: same convention and same `edges`
    # authoring direction (edge.source = parent, edge.target = child) as
    # radial_mindmap - 0 = the one central topic, >=1 = a branch at that
    # depth. Unlike radial_mindmap this kind does NOT flatten anything past
    # 2 levels - genuine arbitrary depth (3, 4+ levels of sub-branches) is
    # the whole point, see _layout_organic_mindmap. pyramid: this node's
    # own layer order top-to-bottom as
    # given in `nodes` is what's actually drawn (`level` itself is ignored)
    # - listed here only so a model that sets it anyway does no harm.
    # nested_circles: same as pyramid - `nodes` order IS the nesting order
    # (nodes[0] = outermost/broadest ring, nodes[-1] = innermost/most
    # specific), `level` itself ignored.
    # iceberg: 0 = above the waterline (visible), >=1 = below it (hidden) -
    # a deeper level draws progressively WIDER, the classic "the visible
    # part is only the tip" shape. Nodes sharing a level stack within it in
    # `nodes` order.
    # Ignored by other kinds.
    level: int = 0
    # Which shape this node draws as - meaning is kind-specific, ignored by
    # every kind that doesn't mention it below:
    # data_flow_diagram: "" (default) = process (rounded box), "entity" =
    #   external entity (sharp-cornered box), "store" = data store - a
    #   plain, fully-bordered rectangle like "entity", told apart only by
    #   its own colour (see diagram_renderer._node_block's own docstring
    #   on why it is no longer drawn as an open-ended box).
    # er_diagram: "" (default) = entity (sharp-cornered box), "relationship"
    #   = a relationship between two entities (diamond), "attribute" = a
    #   single field belonging to one entity or relationship (oval) - see
    #   `parent_id`.
    # balance_comparison: "left" or "right" - which column this row
    #   belongs to (e.g. "left" = cost/con, "right" = value/pro). ""
    #   (default) falls back to position: the first half of `nodes` is the
    #   left column, the rest is the right column.
    # input_process_output: "input"/"process"/"output" - which of the
    #   three zones this node belongs to; "" (default) falls back to
    #   "process", so a model that only labels the real input(s) and
    #   output(s) still places everything else sensibly in the middle.
    # circuit_schematic: "" (default) = a real electrical junction, drawn as
    #   a small labelled dot that wires/components (see DiagramEdge.label)
    #   actually connect to. "caption" = NOT an electrical node at all - a
    #   verdict/explanation node for its own panel (see `lane`), drawn as
    #   text under that panel instead of a dot; never touched by an edge.
    #   `label` holds its short verdict ("Valid", "Invalid - extra branch"),
    #   `detail` the one-sentence reason why. At most one caption node per
    #   lane is drawn; declare it anywhere in `nodes` - position doesn't
    #   matter, only `lane` grouping does.
    # architecture_diagram: "container" = a grouping box (an AWS account, a
    #   VPC, an application tier) that visually holds its own children -
    #   see `parent_id`. "" (default) = a real leaf component.
    # stage_gate_process: "gate" = a checkpoint/validation diamond between
    #   two stages (e.g. "Review passes?", "Schema valid?") - drawn smaller
    #   and in a distinct accent colour from an ordinary stage, the same
    #   "this one node is a decision, not a step" distinction flow_chart's
    #   own diamond already draws. "" (default) = an ordinary stage box.
    # converging_arrows: "result" = the single shared outcome every other
    #   node funnels into - at most one per diagram; "" (default) = a
    #   source/approach/cause feeding that result. No node tagged "result"
    #   falls back to treating the LAST node in `nodes` as the result (the
    #   same "never a hard failure" fallback architecture_diagram's own
    #   `parent_id` cycle-handling already follows), so a model that forgets
    #   the tag still gets a sensible diagram rather than none at all.
    # class_diagram: "interface" = this class is a UML interface, not a
    #   concrete class - drawn with a small "«interface»" stereotype line
    #   above its own name (the real UML convention). "abstract" = an
    #   abstract class - its own name is drawn in italics (the real UML
    #   convention for an abstract class/method). "" (default) = an
    #   ordinary concrete class.
    # swimlane: "exit" = a negative/rejecting terminal outcome (e.g. "Deny",
    #   "Access denied", "Request failed") - drawn as a red pill, and NEVER
    #   placed at its own natural grid row: every edge that targets it gets
    #   its own small duplicate copy of this node, drawn beside its own
    #   source (same row, one short horizontal connector), so a result
    #   several different steps can independently reach never collapses
    #   multiple incoming rails onto one shared box. "pass" = a positive/
    #   successful terminal outcome (e.g. "Allow", "Approved") - drawn as a
    #   green pill, but placed and connected exactly like an ordinary node
    #   (it may still have its own onward edge, e.g. to a logging step).
    #   "" (default) = an ordinary process step, a plain box with a subtle
    #   rounded corner. A purely structural, model/editor-set signal -
    #   colour and shape are never inferred from words in the node's own
    #   `label`, which wouldn't generalise past a fixed list of English
    #   keywords.
    shape_role: str = ""
    # er_diagram only, and only meaningful when shape_role == "attribute":
    # the id of the entity/relationship node this attribute belongs to -
    # positions it orbiting that node instead of taking a place in the main
    # entity/relationship row.
    # architecture_diagram: the id of the CONTAINER node (shape_role ==
    # "container") this node - itself a container or a leaf component - is
    # nested inside. Blank = a top-level node, drawn directly on the canvas
    # rather than inside any box. A container may itself set `parent_id` to
    # an outer container, nesting as deep as the brief needs.
    # Ignored by every other kind and shape_role.
    parent_id: str = ""
    # swimlane only: which lane/column (a role, actor or system - e.g.
    # "User", "System", "Database") this node belongs to. Lanes are drawn
    # left to right in the order they're first seen across `nodes`. Every
    # node needs one for a sensible layout; a blank lane groups with any
    # other blank-lane nodes into its own column.
    # circuit_schematic: which independent circuit PANEL this junction (or
    # "caption", see `shape_role`) belongs to - e.g. "valid_series" vs
    # "invalid_parallel" for a multi-scenario comparison. Panels are drawn
    # left to right, wrapping into new rows, in the order first seen across
    # `nodes` - the SAME convention swimlane already uses for its own lanes,
    # just one circuit per "lane" instead of one actor's column. A blank
    # lane on every node (the common single-circuit case - nothing being
    # compared) draws one plain, unpanelled circuit with no header.
    # phased_process: which PHASE (e.g. "Design", "Build", "Launch") this
    # step belongs to - phases stack top to bottom in the order first seen
    # across `nodes`, and a phase's own steps run left to right in that same
    # `nodes` order, the SAME "first-seen order across nodes" convention
    # swimlane/circuit_schematic already use for their own groupings, just
    # stacked vertically instead of side by side.
    lane: str = ""
    # Edit Visuals (flowchart editor) - flow_chart/process only. "" (default)
    # keeps diagram_renderer.role_of()'s existing in/out-degree + label-text
    # auto-detection exactly as it was before this field existed; one of
    # "start"/"process"/"decision"/"end" overrides it explicitly, letting a
    # person re-type a node's role from the editor without renaming it to a
    # magic word like "Start"/"End".
    role: str = ""
    # Optional "#rrggbb"/"#rgb" hex override of the role's default fill/
    # stroke pair - "" (default, or anything that doesn't parse as a real
    # hex colour) keeps the existing fixed _FLOW_ROLE_COLORS palette exactly
    # as it was before this field existed.
    # periodic_table: an optional "#rrggbb"/"#rgb" highlight fill for ONE
    # real element's cell, identified by `id` (its symbol, e.g. "Na" -
    # case-insensitive, matched against app.render.periodic_table_data's
    # real dataset; an id that isn't a real element symbol is simply
    # ignored, never an error). `label` is unused (the cell already shows
    # the real symbol); `detail`, if set, is this highlight's one-line
    # reason, shown in a small legend below the grid. A periodic_table spec
    # with NO nodes at all still draws the complete, correct, unhighlighted
    # grid - highlighting is purely optional annotation, never what makes
    # the table usable (see DiagramSpec.is_usable's own periodic_table
    # case).
    color: str = ""
    # gantt_chart only: this task's own bar, in whatever time unit the
    # brief uses (day/week/sprint number - never a literal calendar date,
    # this is a relative schedule chart, not a date-aware one).
    # gantt_start: how many units after the project's own start this task
    # begins. gantt_duration: how many units it spans. Both ignored by
    # every other kind.
    gantt_start: float = 0.0
    gantt_duration: float = 1.0
    # smart_art/chevron_process/funnel/honeycomb/puzzle_pieces/
    # architecture_diagram (leaf components only, never a "container")/
    # flow_chart (only some of flow_chart's several rotating visual styles
    # - step_cards, scurve - actually draw it; harmless on the others) -
    # optional small pictogram drawn inside this node's own shape, the same
    # "icon badge" look real presentation-software SmartArt uses (see
    # app.render.diagram_renderer._ICON_DRAWERS for the exact supported
    # keywords - any other value, or blank, simply draws no icon; never an
    # error). Ignored by every other kind.
    icon: str = ""
    # progress_rings: this node's own stat, 0-100. A percentage has no
    # honest place in `label` (which stays the short metric NAME) or
    # `detail` (free text, not a number this renderer can trust to parse) -
    # a dedicated, explicitly-numeric field, same reasoning `gantt_start`/
    # `gantt_duration` already use for their own kind-specific numbers.
    # spectrum: this node's own POSITION along the continuum, 0 (the low
    # end) to 100 (the high end) - same "a number has no honest place in
    # `label`" reasoning. ranked_bars: this bar's own magnitude, 0-100 (a
    # score/frequency/importance - whatever the brief's ranking is actually
    # by), drawn as the bar's length; bars sort automatically by this value,
    # highest first, so the model never has to pre-sort `nodes` itself.
    # None (not 0.0) when the model didn't set one, so the renderer can
    # tell "genuinely 0%"/0-valued from "nothing given" and fall back
    # sensibly (an empty progress ring; an even spread along the spectrum;
    # a ranked_bars node sorted last) rather than silently drawing a
    # confident-looking 0. Ignored by
    # every other kind.
    # quadrant_bubble_chart only: this item's real position along the
    # DiagramSpec.matrix_x_label/matrix_y_label axes, 0 (the low end) to 100
    # (the high end) - same "a number has no honest place in `label`"
    # reasoning `value_pct` below already uses for its own kinds. None (not
    # 0.0) when a position genuinely wasn't given, so the renderer can tell
    # "plot this at 0" from "skip this item" the same way `value_pct`
    # already does. `value_pct` doubles as this item's bubble SIZE for this
    # kind (0-100, optional - a blank size falls back to one uniform
    # radius). Ignored by every other kind.
    x_pct: float | None = None
    y_pct: float | None = None
    value_pct: float | None = None
    # flow_chart only (process/decision shapes - _layout_standard_
    # flowchart): a manual pixel override of this ONE node's own box size,
    # set by the editor's per-shape drag-resize (FlowchartEditor.tsx), not
    # by the writer prompt. None (not 0.0) on every node the model/writer
    # produces, and on every other diagram kind - the renderer keeps
    # auto-fitting the box to its label exactly as before
    # (_ideal_process_box_size/_ideal_decision_box_size) whenever this is
    # unset, so nothing about an existing course's own layout changes.
    # When set, the renderer draws the box at this size instead and lets
    # _fit_boxed_text re-wrap/re-shrink the label to the new dimensions -
    # the same "box drives the text, not the other way around" rule the
    # renderer already applies everywhere, just with the box size coming
    # from the person instead of from the label's own length. Clamped to a
    # safe range at render time (see _clamp_node_size_override) - a value
    # this field alone can't be trusted to keep sane after a sloppy drag.
    # class_diagram: same editor-only provenance and "box drives the
    # text" rule, applied to a class's own compartment box
    # (_layout_class_diagram/_class_box_size) instead of a flowchart
    # process box - every new diagram kind this session adds must stay
    # drag-resizable like every existing one, not a one-off exception.
    width: float | None = None
    height: float | None = None
    # flow_chart only (process/decision shapes), same editor-only
    # provenance as width/height above: a manual override of this ONE
    # node's own label font size in px, set by the editor's per-shape
    # "Text size" control, not by the writer prompt. None (not 0.0) on
    # every node the model/writer produces, and on every other diagram
    # kind - the renderer keeps using STANDARD_FLOWCHART_LABEL_SIZE
    # (shrunk only if _fit_boxed_text can't otherwise fit the label)
    # exactly as before whenever this is unset. When set, this becomes
    # _fit_boxed_text's starting size for this node only - it can still
    # shrink further if the box is too small for even this size, but it
    # never grows past _MAX_NODE_FONT_OVERRIDE. Independent of width/
    # height above: enlarging the box alone does not change this, and
    # setting this alone does not change the box's own size. class_diagram:
    # same editor-only provenance, overrides this class's own name/
    # attribute/method text size instead of a flowchart label.
    font_size: float | None = None
    # class_diagram only: this class's own attribute compartment, one
    # already-formatted line per entry (e.g. "+ id: int", "- name: String",
    # "# balance: float") - the real UML visibility-symbol convention
    # (+public, -private, #protected, ~package), typed directly into the
    # line rather than a separate field, the same "a line is a line" rule
    # DiagramEdge.label's own circuit_schematic/causal_loop prefix-tag
    # convention already uses elsewhere in this module. A line that starts
    # with the literal word "static " (stripped before display) draws
    # underlined, matching UML's own static-member convention. Ignored by
    # every other kind.
    class_attributes: list[str] = Field(default_factory=list)
    # class_diagram only: this class's own method/operation compartment,
    # same one-line-per-entry convention as `class_attributes` just above
    # (e.g. "+ getBalance(): float", "# validate(): bool"). A line that
    # starts with the literal word "abstract " (stripped before display)
    # draws in italics, matching UML's own abstract-method convention.
    # Ignored by every other kind.
    class_methods: list[str] = Field(default_factory=list)
    # comparison only: a short criterion-name -> value mapping - the
    # structured columns this node's own column fills in the comparison
    # table (rows = the union of every node's property keys, in first-seen
    # order; columns = the nodes themselves - see app.render.diagram_
    # renderer._layout_comparison_table). Use the SAME criterion names
    # across every node being compared so they line up as real table rows;
    # a node missing a key some other node sets simply shows "-" in that
    # cell, never an error. Leave `detail` blank when using `properties` -
    # a comparison reads as a scannable table, not a paragraph-per-item
    # card, which is exactly what free-flowing `detail` text used to
    # produce (root-cause fix - a real, confirmed complaint: every
    # comparison rendered as a grid of text-paragraph cards instead of a
    # real table). Ignored by every other kind.
    properties: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls(cls, data: Any) -> Any:
        data = _coerce_null_strings_to_default(cls, data)
        if isinstance(data, dict):
            for field in ("label", "detail"):
                if field in data:
                    data[field] = _strip_leaked_authoring_prefix(data[field])
        return data


class DiagramEdge(BaseModel):
    model_config = _AI

    source: str = ""
    target: str = ""
    # causal_loop only: starts with "+" for a reinforcing link (more of the
    # source causes more of the target, e.g. "+ drives up") or "-" for a
    # balancing one (more of the source causes LESS of the target, e.g.
    # "- reduces"); the leading sign is pulled out and drawn as its own
    # bold +/- badge on the arrow, the rest of the string (if any) still
    # renders as the edge's own explanatory text. A label with neither
    # leading sign draws no polarity badge, never a crash - the same
    # "missing content degrades gracefully" contract every other optional
    # field in this module already keeps.
    # circuit_schematic only: a leading component tag, same "parse a prefix
    # off the front of a generic field" convention causal_loop's +/- just
    # above already uses, so this wire/component distinction needed no new
    # schema field at all. "R:<value>" draws a resistor zigzag ("R:220Ω"),
    # "C:<value>" a capacitor ("C:100nF"), "L:<value>" an inductor coil,
    # "V:<value>" or "B:<value>" a battery/voltage source ("V:9V"),
    # "SW"/"SW:<value>" a switch (open gap). The text after the colon (if
    # any) is drawn as the component's own value label. Anything else -
    # blank, or no recognised tag - draws a plain wire with that full string
    # (if non-blank) as a small label beside it; never a crash on an
    # unrecognised tag. See app.render.diagram_renderer._parse_circuit_
    # component for the exact parsing rule.
    # class_diagram only: the SAME "parse a prefix off the front of a
    # generic field" convention as circuit_schematic/causal_loop just
    # above, so this needed no new schema field either. A leading tag
    # (case-insensitive, up to its own colon) picks the real UML
    # relationship line style: "extends:" or "inherits:" - generalisation
    # (solid line, hollow triangle pointing at the PARENT/superclass -
    # `target` is the parent, `source` the child). "implements:" -
    # realisation (dashed line, hollow triangle at the interface, same
    # direction). "composes:" - composition (solid line, filled diamond at
    # the WHOLE/container end - `source` is the whole). "aggregates:" -
    # aggregation (solid line, hollow diamond at the whole end, same
    # direction). Anything else - blank, or no recognised tag - draws a
    # plain association line with that full string (if non-blank) as a
    # small label beside it; never a crash on an unrecognised tag. See
    # app.render.diagram_renderer._parse_class_relation for the exact
    # parsing rule.
    label: str = ""
    # Manual per-badge size override, set only by the editor's own per-shape
    # drag-resize (never by the writer) - meaningful ONLY for a genuine
    # branch's own condition pill (flow_network's chain-link badge,
    # decision_tree's/flow_chart's own branch badge; see
    # `_decision_branch_badge`). A real, confirmed gap: those badges are
    # drawn from an EDGE's own label, not a DiagramNode, so they had no
    # size-override field at all even once every box-shaped DiagramNode
    # already had one (`DiagramNode.width`/`height`) - the client's own
    # "every node, including these, must be drag-resizable" request.
    # `None` on either (the overwhelming common case) keeps the badge's
    # existing auto-fit-to-its-own-text sizing exactly as it always was.
    width: float | None = None
    height: float | None = None
    # The edge's own semantic outcome, for `app.render.diagram_renderer.
    # _layout_edge_table`'s "From | To | Condition"-style chip colouring
    # (a branching flow_chart/process/decision_tree too large to render as
    # boxes-and-arrows - see DiagramSpec.render_as_table) ONLY - unused by
    # every normal boxes-and-arrows style, which keeps drawing every
    # branch/badge exactly as it always has. "fail" (a rejection, error, or
    # retry/loop-back outcome) draws red; "shortcut" (a fast-path branch
    # bypassing later steps) draws amber; "" (the default - an ordinary
    # forward step) draws blue, same as any value this function doesn't
    # recognise - a real, deliberate choice, never a guess at the edge's
    # meaning from its own label text (see that function's own docstring):
    # an un-annotated edge (every edge authored before this field existed,
    # or whose real outcome the author never flagged) must read as the
    # ordinary/default case, not be miscoloured by a heuristic scan of
    # words like "invalid"/"retry" that happen to appear in its label.
    edge_kind: str = ""

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls(cls, data: Any) -> Any:
        return _coerce_null_strings_to_default(cls, data)


class DecisionCriterion(BaseModel):
    """One scored column of a `decision_matrix` - see
    `DiagramSpec.decision_criteria`. `weight` is relative, not a strict
    percentage (e.g. 40/30/30 and 4/3/3 score identically) - the renderer
    normalises every criterion's weight by their sum before computing each
    option's weighted total, so a model never has to pre-normalise its own
    weights to add up to 100."""

    model_config = _AI

    name: str = ""
    weight: float = 1.0


# --- graph/chart (kind == "graph") -------------------------------------------


class GraphFunction(BaseModel):
    """One plotted curve, only meaningful when DiagramSpec.graph_type ==
    "function". `expression` is a Python-style expression of `x` (e.g.
    "x**2", "sin(x)") evaluated safely by app.render.graph_math.safe_eval -
    never passed to eval()/exec()."""

    model_config = _AI

    expression: str = ""
    label: str = ""


class GraphSeries(BaseModel):
    """One bar/line series, only meaningful when DiagramSpec.graph_type is
    "bar" or "line". `values` must have exactly one entry per
    DiagramSpec.categories, in the same order."""

    model_config = _AI

    label: str = ""
    values: list[float] = Field(default_factory=list)


# The semantic-relationship vocabulary a schematic's `DiagramSpec.relationships`
# entries use - purely for validation (see app.services.diagram_qa) and for
# matching a canonical blueprint's expected structure (see
# app.render.visual_blueprints). Layout is unaffected by these: a shape's
# actual position still comes only from its own `anchor` field. Several of
# these read like anchor keywords (inside/above/below/left_of/right_of)
# because the same spatial relationship is often worth stating twice - once
# as *where* a shape sits (anchor, used by the layout engine) and once as
# *what it means* (relationships, used for validation) - but a relationship
# never has to have a matching anchor, and vice versa.
RELATIONSHIP_TYPES = (
    "inside",
    "contains",
    "connected_to",
    "attached_to",
    "above",
    "below",
    "left_of",
    "right_of",
    "passes_through",
    "surrounds",
    "contacts",
    "points_to",
    "flows_into",
    "rotates_around",
    "between",
)


class SchematicRelationship(BaseModel):
    """One semantic relationship between two schematic components, e.g.
    `brush CONTACTS commutator`. Declarative only - it documents *what is
    true*, not where anything is drawn; see RELATIONSHIP_TYPES."""

    model_config = _AI

    source: str = ""
    type: str = ""
    target: str = ""


ANNOTATION_PRIORITIES = ("critical", "important", "optional")
# Ordering used to decide what survives DiagramSpec.max_annotations when a
# semantically-authored schematic proposes more secondary objects than fit -
# see app.render.schematic_layout. Lower index = kept first.
_PRIORITY_RANK = {name: rank for rank, name in enumerate(ANNOTATION_PRIORITIES)}

SIZE_CLASSES = ("small", "medium", "large")

# The anchor grammar a semantically-authored shape's `anchor` field uses -
# see app.render.schematic_layout.resolve_schematic_layout for how each is
# turned into an actual x/y. "<id>" refers to another shape's `id` in the
# same state.
ANCHOR_KEYWORDS = ("center", "orbit", "left_of", "right_of", "above", "below", "inside")


class SchematicShape(BaseModel):
    """One drawable primitive in a `schematic` diagram - a real illustrated
    component (a coil, a magnet, a meter, field lines) rather than a labelled
    box.

    Two ways to position a shape, kept simultaneously for backward
    compatibility (see app.render.schematic_layout):

    1. Legacy / coordinate-authored: set `x`/`y`/`width`/`height` directly
       (0..1 fraction of the panel). This is what hand-built specs (tests,
       the pre-blueprint mock) already do, and continues to render exactly
       as before - nothing here changes that path.
    2. Semantic / blueprint-authored: leave `x`/`y` at their defaults and set
       `role`/`anchor`/`priority`/`size` instead. A shape is treated as
       semantically-authored the moment ANY shape in the same state sets
       `anchor` or `role` - `resolve_schematic_layout` then computes real
       x/y/width/height for the whole state deterministically, the same way
       the model authors nodes/edges (not pixels) for every other diagram
       kind. This is the path new LLM output uses; see DIAGRAM_SYSTEM.
    """

    model_config = _AI

    type: str = "block"  # one of SHAPE_TYPES
    id: str = ""
    x: float = 0.5  # 0..1, centre position within the panel (legacy path)
    y: float = 0.5
    width: float = 0.22  # 0..1, meaning depends on type (legacy path)
    height: float = 0.22
    label: str = ""
    # block: the second half's label (e.g. a magnet's other pole). circle: a
    # smaller labelled circle drawn inside it (e.g. a cell's nucleus, an
    # atom's core). gauge: the reading shown under the dial. Unused by other
    # types.
    sublabel: str = ""
    rotation: float = 0.0  # degrees: arrow direction / gauge needle angle
    intensity: float = 0.5  # 0..1: gauge deflection magnitude. Unused by other types.
    # arrow: id of another shape in the same state to point toward - takes
    # priority over `rotation` when it resolves.
    target_id: str = ""

    # --- semantic / blueprint-authored fields (all optional; see docstring) ---
    # "primary" = the one focal subject of the diagram (there should be
    # exactly one per state); "secondary" = everything else. Leave "" on a
    # legacy/coordinate-authored shape.
    role: str = ""
    # One of ANCHOR_KEYWORDS, optionally with ":<other shape's id>" - e.g.
    # "center", "orbit:magnet", "left_of:coil", "above:ammeter". Empty means
    # "not semantically placed" (legacy path) unless another shape in the
    # same state has already opted the state into the semantic path, in
    # which case empty defaults to orbiting the primary shape.
    anchor: str = ""
    # Annotation budget priority - see ANNOTATION_PRIORITIES and
    # DiagramSpec.max_annotations. Only consulted on the semantic path.
    priority: str = "important"
    # Relative size class mapped to a concrete width/height by
    # schematic_layout - see SIZE_CLASSES. Empty means "use width/height as
    # given" (legacy path).
    size: str = ""
    # One of app.render.textbook_palette.COLOR_ROLES (e.g. "current",
    # "magnetic_field", "positive") - a semantic role, never a raw hex value;
    # the renderer resolves it against the centralized palette. Empty means
    # "use the theme's default schematic colors", which is exactly today's
    # rendering - this is what keeps every legacy/coordinate-authored shape
    # visually unchanged.
    color_role: str = ""
    # The color_role a nested "inside:<this shape's id>" child shape carried
    # before app.render.schematic_layout._merge_inside_anchors folded it into
    # this shape's own `sublabel` (see that field above) - lets the inner
    # nested circle (a nucleus inside a cell, a core inside an atom) keep its
    # own distinct semantic color instead of inheriting the parent's. Set
    # automatically by the merge step; a model should never set this
    # directly - a directly-authored `sublabel` (e.g. a gauge's caption or a
    # block's second half) has no separate nested shape to carry a color
    # from, so this stays blank and the parent's own `color_role` is used
    # for both, exactly as before this field existed.
    sublabel_color_role: str = ""


class SchematicState(BaseModel):
    """One snapshot of a schematic - e.g. "before" / "after", "at rest" /
    "in motion". A single-state schematic just uses DiagramSpec.shapes and
    never needs this; use `states` (2 or more) for a before/after comparison,
    rendered as stacked, captioned panels."""

    model_config = _AI

    caption: str = ""
    shapes: list[SchematicShape] = Field(default_factory=list)


# --- concept_experience: a beginner-oriented, static visual for a single
# named concept (e.g. "java_class_and_object"), distinct from schematic's
# illustrated-apparatus vocabulary above. See
# app.render.concept_visual_blueprints for the canonical registry and
# app.render.concept_experience_renderer for how a spec becomes markup. Only
# meaningful for kind == "concept_experience"; every field here defaults to
# empty/None, so nothing above this line is affected by its existence.

# How a concept_experience spec gets turned into markup - proposed by the
# planner, but overridden deterministically by a known concept_visual_blueprints
# entry when one exists (same "model proposes, blueprint constrains" pattern
# visual_type/BLUEPRINT_REGISTRY already uses for schematic). Named for what
# each strategy actually produces, not for a specific graphics technology
# assumption: "deterministic_interactive_html" is self-contained HTML+CSS
# (entity cards, connectors) - not SVG shapes; despite the name it renders a
# static picture, no script and no buttons (see
# app.render.concept_experience_renderer's module docstring).
GENERATION_STRATEGIES = (
    "deterministic_svg",
    "deterministic_interactive_html",
    "gpt_image",
    "hybrid",
)

# Which *shape* of visual best teaches this concept - a domain-agnostic
# dispatch key `app.render.concept_experience_renderer` uses to pick a
# renderer function, chosen from what the concept itself needs (an object
# with instances, an ordered structure, a step sequence, a relationship
# graph, ...), never from which subject it belongs to. Distinct from
# `GENERATION_STRATEGIES` (a *technology* choice - svg/html/image/hybrid)
# and from `concept` (an *identity* key - which registered blueprint, if
# any). See app.render.concept_visual_blueprints and the approved plan for
# the full rationale. Three families have a real, dedicated renderer
# ("object", "data_structure", "process") - every other value renders
# through a documented compatibility fallback onto one of those three (see
# `_REPRESENTATION_RENDERERS` in app.render.concept_experience_renderer),
# never a failure. Four more have their own dedicated renderer too -
# "comparison" (a real table, not a fallback), "timeline", "before_after"
# and "cycle" (a repeating "process" that visibly loops back to its first
# step) - listed separately below for that reason, though they follow the
# exact same "never a failure" contract. "decision_tree" is a documented
# alias onto "hierarchy"/"object", not a new renderer - a branching
# decision is exactly that shape (entities + labelled relationship edges).
REPRESENTATION_TYPES = (
    "object",              # a template/blueprint entity + real instances (a class and its objects,
                            # a microservice) - or, for relationship-style content, a template-less
                            # row of entities (optionally connected by `relationships`)
    "data_structure",      # ordered/structured entities + operations (a stack, a queue, a linked list)
    "process",             # ordered steps, optionally played through (a CI/CD pipeline, an auth flow)
    "sequence",             # a strict linear walkthrough (an algorithm's execution order, a protocol
                            # handshake) - renders the same way as "process"
    "state_machine",       # named states + transitions (TCP states, an order's lifecycle)
    "relationship",        # entities + relationships, no strong sequence (a SQL join, a microservice
                            # topology, an ER diagram) - renders via "object" + relationship connector lines
    "hierarchy",           # parent/child structure (OSI layers, class inheritance, an org chart) -
                            # renders via "object" + relationship connector lines
    "comparison",          # 2+ entities compared side by side as a real table (stack vs queue, SQL vs
                            # NoSQL) - rows are the union of every entity's `properties` keys, so give
                            # every compared entity the SAME property keys (the criteria)
    "timeline",            # a chronological sequence of milestones/eras (a technology's history, a
                            # project's phases) - uses `steps`, same grammar as "process"/"sequence":
                            # put the date/era in `label` (e.g. "2015 - Docker 1.0"), the detail in
                            # `description`. Only for content that is genuinely dated/chronological -
                            # a plain ordered procedure with no time dimension is still "process"
    "before_after",        # a state transformation, not a sequence or a many-way comparison (a
                            # variable's value, a system's architecture, a metric) shown as exactly
                            # two entities: the FIRST entity in `entities` is "before", the SECOND is
                            # "after" - only set when there is a genuine, single before/after contrast
    "pipeline",            # staged data transformation (RAG, ETL, a compiler pipeline) - renders like a process
    # "spatial" is RETIRED (see VisualPlanner's CONCEPT_SYSTEM prompt for the
    # full reasoning) - it never had a real renderer, only a generic
    # "object" fallback that dumps every entity's `properties` as literal
    # "key: value" text instead of an actual structural layout. The writer
    # is steered away from ever choosing it; the renderer dispatch table
    # still maps the string to that same fallback purely so a stray/older
    # spec with this value already on it still renders instead of crashing.
    "code_visualization",  # a short technical_signature tied directly to the entity it describes
    "cycle",               # a REPEATING sequence (an ML training loop, a release cycle, a review
                            # cadence) - uses `steps`, same grammar as "process", but the last step
                            # visibly loops back to the first instead of just ending. Only for content
                            # that genuinely repeats; a one-shot procedure is still "process"
    "decision_tree",       # a branching decision path (if/else logic, a diagnostic flow) - entities
                            # are the decision points/outcomes, `relationships` are the branches, each
                            # one's `type` naming the condition (e.g. "yes"/"no", "if cache hit") -
                            # same grammar as "hierarchy", just branch-labelled
)

# A VisualEntity's role - "template" is the one class/blueprint object,
# "instance" is a real object created from it. Kept as a free string (like
# SchematicShape.role) rather than a strict enum so a future concept (e.g. an
# interface, an abstract class) can introduce its own role without a schema
# change.
ENTITY_ROLES = ("template", "instance")


class VisualEntity(BaseModel):
    """One thing shown in a concept_experience visual - generic enough to
    cover a Java class/object, a stack's frames, two things being compared,
    or a labelled part of an annotated diagram; never subject-specific.
    `properties` holds the actual instance values a learner can inspect
    (e.g. {"color": "Red"}); `actions` is a short, display-only list of
    capabilities/behaviours (e.g. "start()" for a Java method, "Divides" for
    a cell, "Repairs DNA" for an enzyme) - neither is executed, this is a
    visual spec, not code, and `actions` is deliberately not named "methods"
    so it reads naturally for any domain, not just OOP."""

    model_config = _AI

    id: str = ""
    label: str = ""
    role: str = ""  # one of ENTITY_ROLES, informally - see role docstring above
    properties: dict[str, str] = Field(default_factory=dict)
    actions: list[str] = Field(default_factory=list)
    icon: str = ""
    color_role: str = ""


class VisualStep(BaseModel):
    """One step in a `representation="process"/"sequence"/"pipeline"`
    concept_experience visual (e.g. one stage of a CI/CD pipeline, one
    message in a TCP handshake) - see DiagramSpec.steps. `order` is the
    step's position (0-based); ties are broken by list order, so it's only
    needed when steps might be reordered independently of the list
    itself."""

    model_config = _AI

    id: str = ""
    label: str = ""
    description: str = ""
    order: int = 0
    icon: str = ""
    color_role: str = ""


class VisualState(BaseModel):
    """One named state in a `representation="state_machine"`
    concept_experience visual (e.g. "No current" / "Current flows", a TCP
    connection state) - see DiagramSpec.concept_states. `entity_ids` names
    which entities are involved in/visible during this state; empty means
    "not entity-specific"."""

    model_config = _AI

    id: str = ""
    label: str = ""
    description: str = ""
    entity_ids: list[str] = Field(default_factory=list)
    icon: str = ""
    color_role: str = ""


class VisualTransition(BaseModel):
    """One edge between two `VisualState`s - see DiagramSpec.transitions."""

    model_config = _AI

    from_state: str = ""
    to_state: str = ""
    label: str = ""


class InteractionSpec(BaseModel):
    """One interaction a concept_experience visual's rendered markup offers -
    e.g. clicking the class entity, or a "Create Object"/"Reset" control.
    Declarative only: this describes *what interaction exists and on what*,
    never how it's implemented - app.render.concept_experience_renderer owns
    the actual click/hover/reset JS. `target_entity_ids` empty means "applies
    broadly" (e.g. every instance for a click-to-inspect interaction, or the
    whole visual for reset) rather than one specific entity."""

    model_config = _AI

    type: str = ""
    target_entity_ids: list[str] = Field(default_factory=list)
    trigger_label: str = ""


class DiagramSpec(BaseModel):
    model_config = _AI

    kind: str = "flow_chart"
    title: str = ""
    # Pre-generation planning follow-up (diagram quality audit, Phase 2):
    # the model's OWN upfront assessment of how much structure this content
    # genuinely needs - one of "simple" (a handful of nodes, one clear
    # idea), "moderate", or "complex" (genuinely many interconnected
    # parts) - filled in BEFORE authoring nodes/edges, the same "plan
    # before you fill in any field" discipline CONCEPT_SYSTEM already
    # requires for concept_experience. Deliberately NOT a second AI call -
    # one more field the SAME single generation call fills in, used
    # afterwards (see DiagramService.generate_for_block's own
    # `_complexity_mismatch_issue`) to catch the model's own stated intent
    # disagreeing with what it actually produced (e.g. "simple" alongside
    # 14 densely-connected nodes) - a real, checkable signal the retry
    # feedback can point at directly, not just a decorative label. "" (the
    # default - a spec built directly, e.g. in a test, without going
    # through the model) skips this check entirely, never a hard
    # requirement.
    complexity_estimate: str = ""
    # Editor-only "increase text size" control (Edit Diagram panel) - never
    # set by the AI writer/planner, always 1.0 for a freshly generated
    # diagram. A real, confirmed complaint: even a diagram that clears the
    # renderer's own readability floor can still read as cramped/small to
    # an actual reader, and the only way to get bigger text before this was
    # to edit every node label by hand. 1.0 is today's existing, unchanged
    # size; clamped to [1.0, 1.5] by the renderer - this control only ever
    # makes text BIGGER, never smaller (which could push a diagram back
    # under the readability floor). Applied uniformly by every kind that
    # shares this module's common label-drawing/box-sizing primitives
    # (`_node_block`, `_circle_node`/`_circle_node_size`, `_draw_diamond`,
    # `_draw_process_box`, `_fit_boxed_text`, `_key_table_rows`,
    # `_edge_label`, `_anchored_label`) - see render_diagram_svg's own
    # comment for exactly which kinds that covers today.
    label_scale: float = 1.0
    # Course-level style-diversity fix (see app.services.diagram_style_
    # diversity's own module docstring): "" (the default) means "pick the
    # usual deterministic, content-hash-based style" - unchanged behaviour
    # for a spec built directly (a test, the editor) without going through
    # that pass. Only ever set by DiagramService.generate_for_block, right
    # after a flow_chart/process/smart_art spec is generated, when this
    # course has already used this diagram's own naturally-picked style on
    # an EARLIER same-kind diagram - never touched for a diagram whose style
    # is forced for correctness (a genuine decision/branch flow_chart, or a
    # smart_art with under 4 nodes), and ignored by the renderer itself
    # (`_flow_chart_style`/`_smart_art_style`) unless it names one of that
    # kind's own real, currently-eligible styles - a stale or foreign value
    # here (e.g. after an edit changed node count below a style's own
    # minimum) silently falls back to the usual hash-based pick rather than
    # ever being treated as authoritative.
    style_override: str = ""
    # Phase 1 of the structure-based flow/branch layout router (see
    # diagram_renderer.py's flow_chart_layout_shape and the functions it
    # calls): False (the default) means every existing flow_chart/process/
    # decision_tree style renders exactly as before, byte-for-byte - this
    # flag exists so the new router can be developed and tested end to end
    # without touching any already-shipped diagram. Only ever set True by a
    # caller that explicitly opts a spec into the new router (a test, or a
    # later course-level rollout once Phase 1 is approved for production);
    # never set by the model itself.
    layout_router_v2: bool = False
    # Phase 1's LIMITS requirement's own guaranteed-lossless fallback (see
    # app.render.diagram_renderer._layout_edge_table's own docstring and
    # app.services.diagram_service._branching_table_fallback): True routes
    # a flow_chart/process/decision_tree spec to a plain "From | To |
    # Condition" table - one row per edge, nothing ever dropped - instead
    # of its usual boxes-and-arrows layout. Only ever set True by
    # `_branching_table_fallback`, after a genuinely branching diagram is
    # too large to render legibly and `_linear_chain_split` can't rescue
    # it either (that function's own docstring explains why a branching
    # graph can't be split by node position the way a pure chain can);
    # never set by the model itself, and a false default leaves every
    # existing diagram's rendering completely unaffected.
    render_as_table: bool = False
    nodes: list[DiagramNode] = Field(default_factory=list)
    edges: list[DiagramEdge] = Field(default_factory=list)
    # Only used when kind == "schematic": either a flat `shapes` list (one
    # static illustration) or 2+ `states` (a before/after comparison) - never
    # both populated at once.
    shapes: list[SchematicShape] = Field(default_factory=list)
    states: list[SchematicState] = Field(default_factory=list)
    # Only meaningful for a semantically-authored schematic (see
    # SchematicShape) - what a student should take away from this specific
    # visual, and how many secondary shapes it may show before annotation
    # priority starts trimming (see app.render.schematic_layout). Ignored by
    # every other kind and by a legacy/coordinate-authored schematic.
    learning_objective: str = ""
    max_annotations: int = 5
    # Names a canonical textbook visual (e.g. "electric_motor", "animal_cell")
    # - see app.render.visual_blueprints.BLUEPRINT_REGISTRY. Purely additive:
    # an unset or unrecognised visual_type is always valid and simply skips
    # blueprint defaults/validation, falling back to the generic semantic
    # schematic system exactly as before this field existed. Only meaningful
    # for kind == "schematic".
    visual_type: str = ""
    # Declarative semantic relationships between shape ids - see
    # SchematicRelationship. Only used for validation/blueprint-matching,
    # never for layout (that's `SchematicShape.anchor`'s job). Only
    # meaningful for kind == "schematic".
    relationships: list[SchematicRelationship] = Field(default_factory=list)

    # --- concept_experience fields (all optional; see VisualEntity/
    # InteractionSpec docstrings above) - only meaningful for
    # kind == "concept_experience"; every existing kind is unaffected by
    # their presence. ---
    # Names a canonical concept (e.g. "java_class_and_object") - see
    # app.render.concept_visual_blueprints.CONCEPT_BLUEPRINT_REGISTRY.
    # Purely additive, same fallback contract as `visual_type` above: an
    # unset or unrecognised concept is always valid and just skips blueprint
    # defaults, never a hard failure.
    concept: str = ""
    # Free-text/snake_case subject label (e.g. "java", "physics", "sql",
    # "biology"). METADATA ONLY - used for storage/reuse-grouping and human
    # browsing of the blueprint registry; deliberately never read by any
    # branching logic (VisualPlanner's prompt, apply_concept_blueprint_defaults,
    # concept_qa's checks) - representation/entities/steps decide behaviour,
    # not the subject name. See the approved plan's "universal architecture"
    # rationale.
    domain: str = ""
    # One of REPRESENTATION_TYPES - which shape of visual best teaches this
    # concept. See REPRESENTATION_TYPES' docstring above.
    representation: str = ""
    learner_level: str = ""
    # Planner-generated, specific objectives derived from the source content
    # - deliberately a *separate*, plural field from `learning_objective`
    # above (which stays exactly what it was: a schematic's single takeaway
    # sentence). Concept-level QA (app.services.concept_qa) grades the spec
    # against each entry here.
    learning_objectives: list[str] = Field(default_factory=list)
    # The one-sentence, punchy takeaway (e.g. "A class is a blueprint; an
    # object is a real thing built from it.") - shorter and more quotable
    # than any single `learning_objectives` entry; rendered as an on-visual
    # caption/banner.
    core_message: str = ""
    visual_metaphor: str = ""
    # A short, single-line code-like mapping (e.g. "class Car { color;
    # model; speed; start(); stop(); drive(); }") shown beside the
    # template/blueprint entity - never a multi-line code block or
    # screenshot. concept_qa's structural layer rejects anything containing
    # a newline here.
    technical_signature: str = ""
    # One of GENERATION_STRATEGIES. Empty means "not yet decided" - the
    # planner proposes a value, a known concept_visual_blueprints entry may
    # override it deterministically.
    generation_strategy: str = ""
    entities: list[VisualEntity] = Field(default_factory=list)
    # Only meaningful for representation == "data_structure". One of
    # "stack"/"queue"/"deque"/"list" (free text, not a strict enum - a blank
    # default is a safe "unspecified/ambiguous", not an error). Diagram-
    # correctness audit: `_render_data_structure` used to label every
    # structure's two ends "FRONT"/"TOP" unconditionally - factually wrong
    # for a stack, which has no "front" at all (LIFO, one active end only).
    # This field lets the renderer show the terminology that actually
    # matches what's being depicted instead of guessing from entity order
    # alone, which can't distinguish a stack from a queue.
    structure_kind: str = ""
    # Only meaningful for representation == "process"/"sequence"/"pipeline".
    steps: list[VisualStep] = Field(default_factory=list)
    # Only meaningful for representation == "state_machine". Named
    # `concept_states` (not `states`) to avoid colliding with the existing
    # `states` field above, which is schematic's own before/after panel list
    # - the two are unrelated and must stay independently addressable.
    concept_states: list[VisualState] = Field(default_factory=list)
    transitions: list[VisualTransition] = Field(default_factory=list)
    interactions: list[InteractionSpec] = Field(default_factory=list)
    # Free-text, planner-written assertions concept-level QA's semantic layer
    # grades the spec against - generated from the concept itself, not a
    # hardcoded per-concept ruleset (mirrors how `relationships` above is
    # declarative-only content, never layout).
    validation_criteria: list[str] = Field(default_factory=list)

    # --- graph/chart fields (only meaningful for kind == "graph") -----------
    graph_type: str = ""  # "function" | "bar" | "line"
    x_label: str = ""
    y_label: str = ""
    # Domain for graph_type == "function". A rendering-range default
    # (-10..10) applies when unset - see is_usable() - never an invented
    # data value, the same category as DEFAULT_IMAGE_ASPECT elsewhere in
    # this codebase.
    x_min: float | None = None
    x_max: float | None = None
    functions: list[GraphFunction] = Field(default_factory=list)
    # Shared by graph_type "bar"/"line": the x-axis groups, and one or more
    # named series with exactly one value per category.
    categories: list[str] = Field(default_factory=list)
    series: list[GraphSeries] = Field(default_factory=list)

    # --- pyramid (only meaningful for kind == "pyramid") --------------------
    # False (default): a classic pyramid - nodes[0] is the narrow APEX (top
    # layer), nodes[-1] is the widest BASE (bottom layer) - "levels of
    # importance/foundation" content (e.g. Maslow's hierarchy). True: a
    # funnel - nodes[0] is the widest TOP, nodes[-1] the narrow bottom -
    # "narrowing stages" content (e.g. a sales/conversion funnel). Same
    # renderer, same node list, just which end tapers.
    pyramid_inverted: bool = False

    # --- matrix (only meaningful for kind == "matrix") -----------------------
    # Axis titles for a 2-axis quadrant matrix (e.g. "Effort" / "Impact") -
    # only drawn when exactly 4 labelled nodes are given (one per quadrant,
    # in reading order: top-left, top-right, bottom-left, bottom-right); a
    # different node count renders as a plain labelled grid instead, with no
    # axis cross. All four blank is a plain grid even at 4 nodes - the axis
    # cross is opt-in, not inferred.
    matrix_x_label: str = ""
    matrix_y_label: str = ""
    # Endpoint labels for each axis (e.g. "Low" / "High") - purely cosmetic,
    # blank draws no endpoint tick label.
    # Also reused by "spectrum" (only meaningful for kind == "spectrum"):
    # `matrix_x_low`/`matrix_x_high` are the continuum's own two end labels
    # (e.g. "Introvert" / "Extrovert", "Acidic" / "Basic") - `matrix_x_label`
    # doubles as the spectrum's own short title drawn above the bar when
    # set. `matrix_y_*` fields are unused by spectrum.
    # Also reused by "quadrant_bubble_chart" (only meaningful for that
    # kind): `matrix_x_label`/`matrix_y_label` title each axis (e.g.
    # "Effort" / "Impact"), `matrix_x_low`/`matrix_x_high`/`matrix_y_low`/
    # `matrix_y_high` label each axis's two ends (e.g. "Low" / "High") -
    # every item's own real position along those axes is its own
    # `DiagramNode.x_pct`/`y_pct`, not these.
    matrix_x_low: str = ""
    matrix_x_high: str = ""
    matrix_y_low: str = ""
    matrix_y_high: str = ""

    # --- decision_matrix (only meaningful for kind == "decision_matrix") ---
    # The scored columns - each option (a labelled `DiagramNode`) fills in
    # its own score 0-10 for every criterion named here via
    # `DiagramNode.properties[criterion.name]` (the SAME `properties`
    # dict-column reuse convention `comparison`'s own docstring already
    # documents), so no new per-node field was needed. A missing/
    # unparseable score defaults to 5 (the neutral midpoint) rather than 0 -
    # never let one blank cell silently tank an otherwise-strong option's
    # weighted total.
    decision_criteria: list[DecisionCriterion] = Field(default_factory=list)

    # --- balance_comparison (only meaningful for kind == "balance_comparison") --
    # Headers for the two columns (e.g. "Cost" / "Value", "Cons" / "Pros") -
    # drawn above each column; blank draws no header for that side.
    balance_left_label: str = ""
    balance_right_label: str = ""

    def normalised_kind(self) -> str:
        value = (self.kind or "").strip().lower().replace(" ", "_")
        return value if value in DIAGRAM_KINDS else "smart_art"

    def is_usable(self) -> bool:
        """A diagram needs at least two labelled things to relate to each
        other, and a relationship-shaped diagram needs at least one labelled
        relationship - a bare list of boxes isn't a concept map.

        `schematic` is permanently retired - never usable, regardless of
        content. Real, confirmed failure modes: the anchor-based shape
        layout produced genuinely overlapping, unreadable results (a label
        shape landing directly on top of its own parent box's text), and a
        multi-state "before/after" comparison doubled that risk across two
        stacked panels. Rather than trust prompt guidance alone to stop the
        model from ever picking this kind, `is_usable() == False` here makes
        the EXISTING "unusable spec -> fall back to a raster illustration"
        path (see DiagramService.generate_for_block) catch it unconditionally
        - every apparatus/structure topic that used to go through schematic
        (physics, chemistry, mechanical AND biology/life-science alike) now
        reliably lands on `kind: "illustration"` with `illustration_style:
        "textbook"` instead, a real photographic-style depiction rather than
        a labelled-box schematic, regardless of what any future prompt or
        model happens to request."""
        kind = self.normalised_kind()
        if kind == "schematic":
            return False

        if kind == "concept_experience":
            # Not every representation needs entities (a pure step sequence
            # or state machine may have none) - usable as long as SOME
            # content structure is present, whichever the representation
            # actually needs.
            return bool(self.concept.strip()) and (
                len(self.entities) + len(self.steps) + len(self.concept_states) >= 1
            )

        if kind == "graph":
            if self.graph_type == "function":
                valid_functions = [f for f in self.functions if f.expression.strip() and _parses(f.expression)]
                if not valid_functions:
                    return False
                x_min = self.x_min if self.x_min is not None else -10.0
                x_max = self.x_max if self.x_max is not None else 10.0
                return x_min < x_max
            if self.graph_type in ("bar", "line"):
                if not self.categories or not self.series:
                    return False
                return all(len(s.values) == len(self.categories) for s in self.series)
            return False

        if kind == "periodic_table":
            # The grid itself is the real, fixed 118-element dataset (see
            # DIAGRAM_KINDS' own comment above) - never authored by the
            # model - so unlike every other kind checked below, an empty
            # `nodes` list (no highlights/annotations requested) is still a
            # perfectly usable, complete request, not a degenerate one.
            return True

        labelled = [n for n in self.nodes if n.label.strip()]
        # See max_nodes_for: er_diagram's node count includes attributes,
        # which multiply fast; a SEQUENTIAL kind earns a higher ceiling too
        # (a real technical pipeline can legitimately need more than 9
        # distinct steps to stay faithful to the brief - rejecting it here
        # was pushing genuinely complex-but-valid technical content onto the
        # raster illustration fallback, which has no reliable way to render
        # that many text labels); a relationship/structural kind keeps the
        # original, tighter cap.
        max_nodes = max_nodes_for(kind)
        if kind in ("flow_chart", "process") and len(labelled) > max_nodes:
            # The tightened 9-node cap above exists for a single-file,
            # same-shaped box chain (see max_nodes_for's own "itne bde flow
            # chart ache ni lgte" comment) - it was never meant to reject a
            # genuinely BRANCHING procedure (a real decision diamond with
            # more than one real outgoing path), which already reads as
            # structurally varied rather than a monotonous wall of boxes,
            # and which app.render.diagram_renderer's own decision-diamond
            # layout renders correctly well past 9 nodes (confirmed: a
            # hand-built 14-node spec - an 8-step deployment chain plus a
            # branched canary-rollout decision subflow, the exact real
            # case this fixes - rendered cleanly with 0 QA issues).
            # _linear_chain_split (DiagramService) can't rescue a branching
            # chain either (its own docstring explicitly refuses to touch
            # one), so without this exception, ANY branching flow_chart/
            # process over 9 nodes was unconditionally withheld no matter
            # how cleanly it would have actually rendered - this specific
            # block stayed permanently blank across every retry attempt.
            # Allow the looser, original SEQUENTIAL_KINDS ceiling instead,
            # but ONLY when a real branch justifies it - a long PLAIN chain
            # that merely exceeds 9 nodes still correctly fails below and
            # gets the consolidation retry / lossless split it always has.
            node_ids = [n.id for n in labelled]
            has_real_branch = len(set(node_ids)) == len(node_ids) and any(
                sum(1 for e in self.edges if e.source == nid) > 1 for nid in node_ids
            )
            if has_real_branch:
                max_nodes = max(max_nodes, 14)  # the generic SEQUENTIAL_KINDS ceiling (see max_nodes_for)
        if not (2 <= len(labelled) <= max_nodes):
            return False
        if kind == "concept_map":
            has_labelled_edge = any(e.label.strip() for e in self.edges)
            return bool(self.edges) and (has_labelled_edge or len(labelled) >= 3)
        if kind == "data_flow_diagram":
            # app.render.diagram_renderer._layout_dfd draws one arrow
            # between every CONSECUTIVE pair of labelled nodes, purely by
            # their position in `nodes` - it never looks at which nodes an
            # edge actually names. A real, confirmed bug this surfaced: a
            # model-authored spec with a genuine branch (one node with
            # several children, e.g. "decoding strategies" -> each of
            # "greedy"/"temperature"/"top-k"/...) still rendered as one
            # straight vertical chain, silently inventing a false arrow
            # between two sibling children that were never actually
            # connected. Requiring the edge set to be EXACTLY the
            # consecutive-pair chain (same reasoning DiagramService.
            # _linear_chain_split already applies before splitting one) is
            # the only way to guarantee what gets drawn is what the model
            # actually said was connected - anything else (a real branch, a
            # missing link, an edge between non-adjacent nodes) now fails
            # usability instead of silently mis-rendering, giving the model
            # a retry chance to restructure into one genuine linear
            # narrative or pick a relationship-capable kind instead.
            if not self.edges:
                return False
            ids = [n.id for n in labelled]
            if len(set(ids)) != len(ids) or not all(ids):
                return False
            required_pairs = [(ids[i], ids[i + 1]) for i in range(len(ids) - 1)]
            edge_pairs = [(e.source, e.target) for e in self.edges]
            return len(edge_pairs) == len(required_pairs) and set(edge_pairs) == set(required_pairs)
        if kind in ("er_diagram", "circuit_schematic"):
            # A relationship/circuit diagram is exactly its connections - a
            # bare list of entities/junctions with nothing wiring them
            # together isn't one, the same reasoning concept_map already
            # uses above.
            return bool(self.edges)
        if kind == "swimlane":
            # The whole point is showing work crossing roles/actors - at
            # least 2 distinct lanes, connected by something.
            lanes = {n.lane.strip() for n in self.nodes if n.lane.strip()}
            return bool(self.edges) and len(lanes) >= 2
        if kind == "venn":
            # Venn geometry only reads cleanly at 2-4 overlapping circles -
            # the generic 2..9 node-count check above is too permissive
            # here. 4 (a symmetric four-petal "flower" - see
            # `_layout_venn`'s own docstring) is the ceiling: a real,
            # confirmed distinct-design request, not an attempt at a
            # logically complete 5+ set Venn, which circles alone cannot
            # draw correctly.
            return 2 <= len(labelled) <= 4
        if kind == "iceberg":
            # The whole point is a visible/hidden split - at least one node
            # above the waterline (level 0) and at least one below it
            # (level >= 1), the same "don't fake a shape the data doesn't
            # have" reasoning concept_map/swimlane already apply above.
            return any(n.level == 0 for n in self.nodes) and any(n.level >= 1 for n in self.nodes)
        if kind == "architecture_diagram":
            # The whole point of this kind is NESTING (a container
            # genuinely grouping its own children) - a flat list of boxes
            # with no containment at all isn't an architecture diagram, it's
            # just `hierarchy`/`smart_art` with unused fields; same "don't
            # fake a shape the data doesn't have" reasoning concept_map/
            # swimlane/iceberg already apply above.
            has_container = any(n.shape_role.strip().lower() == "container" for n in self.nodes)
            has_nested_child = any(n.parent_id.strip() for n in self.nodes)
            return has_container and has_nested_child
        if kind == "bowtie_diagram":
            # The whole point is a cause -> event -> consequence shape -
            # at least one of each, same "don't fake a shape the data
            # doesn't have" reasoning iceberg/architecture_diagram already
            # apply above. Barriers are optional (a real bowtie can be
            # drawn before anyone has identified its controls yet).
            # Real, confirmed bug: this originally accepted a cause plus a
            # bare "event" tag alone (no consequence, explicit or implicit)
            # as usable - a cause feeding an event that goes nowhere isn't
            # the bowtie shape at all, just half of one. Needs an actual
            # consequence, explicit or (per _bowtie_role's own default)
            # implicit in any node that isn't tagged cause/barrier/event.
            roles = [n.shape_role.strip().lower() for n in labelled]
            return "cause" in roles and (
                "consequence" in roles
                or len(labelled) - roles.count("cause") - roles.count("barrier") - roles.count("event") > 0
            )
        if kind in ("feedback_loop_process", "causal_loop", "sankey_flow"):
            # Both pre-existing kinds are defined by their edges (the
            # loop-back step for feedback_loop_process, the causal links
            # for causal_loop) - the same "a relationship IS its
            # connections" reasoning concept_map/er_diagram/
            # data_flow_diagram already use above. sankey_flow joins them
            # for the same reason: the flow bands themselves ARE the
            # content - a bare list of nodes with nothing flowing between
            # them isn't a sankey diagram at all.
            return bool(self.edges)
        if kind == "class_diagram":
            # The whole point is OOP structure - real relationships
            # (inheritance/implements/composition/aggregation/association)
            # between classes, same "a relationship IS its connections"
            # reasoning concept_map/er_diagram/data_flow_diagram already
            # use above. A bare list of unconnected classes isn't a class
            # diagram, it's just `hierarchy`/`smart_art` with unused
            # attribute/method fields.
            return bool(self.edges)
        if kind == "organic_mindmap":
            # The whole point is a central topic branching OUT into real
            # sub-ideas - a bare center with nothing attached isn't a mind
            # map at all, same "a relationship IS its connections"
            # reasoning concept_map/class_diagram already use above.
            return bool(self.edges)
        if kind == "raci_matrix":
            # The whole point is role x task responsibility - at least one
            # node needs real `properties` columns (the role assignments),
            # same "don't fake a shape the data doesn't have" reasoning
            # concept_map/swimlane already apply above.
            return any(n.properties for n in labelled)
        if kind == "decision_matrix":
            # Needs real weighted criteria to score against - a plain list
            # of options with nothing to score them on isn't a decision
            # matrix, just `smart_art`.
            return len(self.decision_criteria) >= 2
        if kind == "quadrant_bubble_chart":
            # Needs real plotted positions - at least 2 items actually
            # placed on the field, same reasoning iceberg/architecture_
            # diagram already apply above.
            return sum(1 for n in labelled if n.x_pct is not None and n.y_pct is not None) >= 2
        if kind == "kanban_board":
            # The whole point is work crossing workflow STAGES - at least 2
            # distinct columns, same reasoning swimlane already uses above.
            lanes = {n.lane.strip() for n in self.nodes if n.lane.strip()}
            return len(lanes) >= 2
        if kind == "gauge_chart":
            # A gauge with no actual reading is just an unlabelled dial -
            # needs at least one real value_pct.
            return any(n.value_pct is not None for n in labelled)
        if kind == "tree_map":
            # Needs at least one real proportion to size tiles by - a bare
            # list with no value_pct at all isn't a treemap, just
            # `smart_art`.
            return any(n.value_pct is not None for n in labelled)
        if kind == "canary_deploy":
            # The whole point is a GRADUAL, observed traffic shift - needs
            # at least 2 stages with a real reading each, same "don't fake
            # a shape the data doesn't have" reasoning gauge_chart/tree_map
            # already apply above (a single stage has no "gradual" to show
            # at all).
            return sum(1 for n in labelled if n.value_pct is not None) >= 2
        if kind == "blue_green_deploy":
            # The whole point is exactly two environments - max_nodes_for
            # already caps this kind at 2, so this only rejects the
            # degenerate single-node case (one box with no counterpart
            # isn't a blue-green pair at all).
            return len(labelled) == 2
        if kind == "phased_process":
            # The whole point is grouping steps into multiple PHASES - at
            # least 2 distinct phases, same "don't fake a shape the data
            # doesn't have" reasoning swimlane/kanban_board already apply
            # above (a single phase is just `process`/`flow_chart`).
            lanes = {n.lane.strip() for n in labelled if n.lane.strip()}
            return len(lanes) >= 2
        if kind in ("flow_network", "radial_flow"):
            # The whole point of both is showing real connections (a
            # genuine branch/merge/loop-back) - a bare list of nodes with
            # nothing wiring them together isn't either, same "a
            # relationship IS its connections" reasoning concept_map/
            # er_diagram/network_mesh already use above.
            return bool(self.edges)
        if kind == "sequence_diagram":
            # Nodes are ACTORS/lifelines; edges are time-ordered messages
            # between them, in list order - needs at least 2 actors (already
            # covered by the generic 2..max_nodes check above) and at least
            # 1 real message, same "a relationship IS its connections"
            # reasoning concept_map/er_diagram already apply above.
            return bool(self.edges)
        return True

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls(cls, data: Any) -> Any:
        return _coerce_null_strings_to_default(cls, data)
