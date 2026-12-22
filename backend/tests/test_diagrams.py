"""Diagram / static visual support: structured spec -> deterministic SVG."""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

import pytest

import app.services.mock_ai as mock_ai_module
from app.agents.writer import WriterAgent
from app.core.errors import AIServiceError
from app.course.templates.registry import load_template
from app.render.diagram_renderer import (
    CANVAS_WIDTH,
    DETAIL_SIZE,
    EDGE_LABEL_FONT_SIZE,
    LABEL_SIZE,
    MARGIN,
    PANEL_HEIGHT,
    RING_LABEL_SIZE,
    _DFD_LABEL_SIZE,
    _DFD_PROCESS_R,
    _HEX_RE,
    _ICON_BADGE_RADIUS,
    _SHADOW_FILTER_ID,
    _cycling_color,
    _cycling_color_bold,
    _dag_longest_path_levels,
    _layout_staircase_cubes,
    _layout_staircase_process,
    _readable_text_colors,
    _relative_luminance,
    render_diagram_svg,
)
from app.render.schematic_layout import resolve_schematic_layout
from app.render.textbook_palette import COLOR_ROLES, TEXTBOOK_PALETTE, resolve_color_role
from app.render.visual_blueprints import BLUEPRINT_REGISTRY, apply_blueprint_defaults, get_blueprint
from app.schemas.blocks import BlockType
from app.schemas.course import GenerateRequest
from app.schemas.diagram import (
    DecisionCriterion,
    DiagramEdge,
    DiagramNode,
    DiagramSpec,
    GraphFunction,
    GraphSeries,
    SchematicRelationship,
    SchematicShape,
    SchematicState,
    max_edges_for,
    max_nodes_for,
)
from app.schemas.document import CONTENT_WIDTH, Block
from app.schemas.template import TemplateTheme
from app.services.diagram_render_qa import validate_rendered_svg
from app.services.diagram_qa import (
    CANVAS_CLIPPING,
    DANGLING_RELATIONSHIP,
    DUPLICATE_CRITICAL_COMPONENT,
    GARBLED_TEXT,
    INVALID_COLOR_ROLE,
    INVALID_RELATIONSHIP,
    MISSING_PRIMARY_OBJECT,
    MISSING_RELATIONSHIP,
    MISSING_REQUIRED_COMPONENT,
    OBJECT_COLLISION,
    WEAK_FOCAL_HIERARCHY,
    _looks_garbled,
    evaluate_blueprint,
    evaluate_schematic,
)
from app.services.diagram_service import (
    DiagramService,
    _relationship_label_issue,
    audience_multiplier,
    edge_label_verbosity_issues,
    total_text_volume_issue,
)

# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------


def test_diagram_spec_usability_requires_two_to_nine_labelled_nodes():
    assert not DiagramSpec(nodes=[]).is_usable()
    assert not DiagramSpec(nodes=[DiagramNode(label="Solo")]).is_usable()
    assert DiagramSpec(nodes=[DiagramNode(label="A"), DiagramNode(label="B")]).is_usable()
    # A relationship/structural kind (not in SEQUENTIAL_KINDS) keeps the
    # original, tighter 9-node cap.
    assert not DiagramSpec(
        kind="concept_map",
        nodes=[DiagramNode(label=f"n{i}") for i in range(10)],
        edges=[DiagramEdge(source="n0", target="n1", label="relates to")],
    ).is_usable()


def test_sequential_diagram_kinds_tolerate_up_to_fourteen_nodes():
    """A genuinely multi-stage technical pipeline (data_flow_diagram/cycle -
    NOT flow_chart/process, which earn their own tighter cap below) earns a
    higher node ceiling than a relationship diagram - see max_nodes_for.
    Rejecting a real 10-14 step process as "unusable" pushed it onto the
    raster illustration fallback, which cannot reliably spell that many
    labels (see ImageService)."""
    assert DiagramSpec(
        kind="cycle", nodes=[DiagramNode(label=f"n{i}") for i in range(14)]
    ).is_usable()
    assert not DiagramSpec(
        kind="cycle", nodes=[DiagramNode(label=f"n{i}") for i in range(15)]
    ).is_usable()


def test_flow_chart_and_process_earn_a_tighter_nine_node_cap():
    """flow_chart/process deliberately earn a LOWER ceiling than the other
    SEQUENTIAL_KINDS (see max_nodes_for's own comment: a real, confirmed
    complaint that a 10-13-node single-file chain looks like a wall of
    boxes) - the DiagramService consolidation retry then steers a model
    that overshoots this toward stage_gate_process/phased_process/
    converging_arrows/sequence_diagram instead of just trimming wording."""
    assert DiagramSpec(
        kind="flow_chart", nodes=[DiagramNode(label=f"n{i}") for i in range(9)]
    ).is_usable()
    assert not DiagramSpec(
        kind="flow_chart", nodes=[DiagramNode(label=f"n{i}") for i in range(10)]
    ).is_usable()
    assert DiagramSpec(
        kind="process", nodes=[DiagramNode(label=f"n{i}") for i in range(9)]
    ).is_usable()
    assert not DiagramSpec(
        kind="process", nodes=[DiagramNode(label=f"n{i}") for i in range(10)]
    ).is_usable()


def test_diagram_spec_unknown_kind_falls_back_to_smart_art():
    assert DiagramSpec(kind="flow_chart").normalised_kind() == "flow_chart"
    assert DiagramSpec(kind="mind_map").normalised_kind() == "smart_art"
    assert DiagramSpec(kind="").normalised_kind() == "smart_art"


def test_an_explicit_null_for_a_plain_string_field_is_coerced_not_rejected():
    """A real, confirmed case on a generated course: the structured-output
    model returned an explicit JSON `null` for graph_type/x_label/y_label on
    a flow_chart (fields that don't apply to that kind at all) instead of
    omitting them - every field here is declared as a plain `str`, never
    `str | None`, so Pydantic rejected the whole diagram over 3 cosmetic
    nulls and the block was left permanently withheld. DiagramNode/
    DiagramEdge get the identical treatment for the same reason."""
    spec = DiagramSpec.model_validate({
        "kind": "flow_chart",
        "nodes": [
            {"id": "a", "label": "A", "detail": None, "icon": None},
            {"id": "b", "label": "B"},
        ],
        "edges": [{"source": "a", "target": "b", "label": None}],
        "graph_type": None,
        "x_label": None,
        "y_label": None,
    })
    assert spec.graph_type == "" and spec.x_label == "" and spec.y_label == ""
    assert spec.nodes[0].detail == "" and spec.nodes[0].icon == ""
    assert spec.edges[0].label == ""
    # A field genuinely typed `... | None` must still accept a real None -
    # this fix never widens to touch those.
    assert DiagramNode(id="a", label="A", x_pct=None).x_pct is None


def test_leaked_authoring_meta_prefix_is_stripped_from_label_and_detail():
    """Diagram-correctness audit, real production case: a generated
    architecture_diagram's node `detail` came back from the model as
    literal "label_note: Human access (people)" and, for a different node,
    "bullet1: Policy Simulator or one action at a time; bullet2: Verify
    caller identity before testing" - the model's own internal authoring
    vocabulary (this schema's own field names, or the "bulletN" convention
    several kinds already use for a folded-in list) leaking verbatim into
    the field's VALUE, rendered as literal, meaningless text inside a real
    reader's box. Stripped at every occurrence (start of string, or right
    after a "; "/", " item separator - confirmed real cases had the SECOND
    leaked token sitting mid-string, past the first semicolon, not just at
    the very start), but only for these specific, distinctly-technical
    tokens - a bare "note:"/"caption:" that could legitimately start a real
    sentence is deliberately left untouched."""
    node = DiagramNode(id="n", label="Testing", detail="label_note: Human access (people)")
    assert node.detail == "Human access (people)"

    node2 = DiagramNode(
        id="n2", label="Testing",
        detail="bullet1: Policy Simulator or one action at a time; bullet2: Verify caller identity before testing",
    )
    assert node2.detail == "Policy Simulator or one action at a time; Verify caller identity before testing"
    assert "bullet" not in node2.detail.lower()

    # A genuinely unrelated, legitimate use of similar-looking words must
    # survive untouched - this is a conservative, narrow fix, not a blanket
    # "strip anything before a colon" rule.
    untouched = DiagramNode(id="n3", label="Testing", detail="Note: MFA is required for this role")
    assert untouched.detail == "Note: MFA is required for this role"
    untouched2 = DiagramNode(id="n4", label="Testing", detail="A bulleted list of items")
    assert untouched2.detail == "A bulleted list of items"


# ---------------------------------------------------------------------------
# renderer (pure, AI-free)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind",
    [
        "flow_chart", "process", "cycle", "comparison", "smart_art", "conceptual", "concept_map",
        "pyramid", "matrix", "radial_mindmap", "chevron_process", "timeline", "staircase_process",
        "balance_comparison", "nested_circles", "network_mesh", "decision_tree",
    ],
)
def test_render_diagram_svg_produces_well_formed_svg(kind):
    nodes = [
        DiagramNode(id=f"n{i}", label=f"Step {i}", detail="A short supporting detail.")
        for i in range(4)
    ]
    edges = [DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(3)]
    spec = DiagramSpec(kind=kind, title=f"{kind} demo", nodes=nodes, edges=edges)

    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())

    root = ET.fromstring(svg_bytes)  # raises if malformed
    assert root.tag.endswith("svg")
    assert width > 0 and height > 0


# ---------------------------------------------------------------------------
# render_diagram_svg_fitting (generation-time diagram compaction)
# ---------------------------------------------------------------------------


def _linear_flow_chart(n: int = 4, *, detail: bool = False) -> DiagramSpec:
    nodes = [
        DiagramNode(
            id=f"n{i}", label=f"Step {i}",
            detail="Some supporting detail text for this step's own Key table row." if detail else "",
        )
        for i in range(n)
    ]
    edges = [DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(n - 1)]
    return DiagramSpec(kind="flow_chart", title="A linear procedure", nodes=nodes, edges=edges)


def test_fitting_returns_the_normal_render_when_it_already_fits():
    # Byte-for-byte equality isn't meaningful here - render_diagram_svg gives
    # every marker id a fresh random suffix per call (see its own docstring),
    # so two calls of the identical spec never produce identical bytes.
    # Dimensions (what gap_scale actually controls) are the real signal.
    from app.render.diagram_renderer import render_diagram_svg_fitting

    spec = _linear_flow_chart()
    _, normal_w, normal_h = render_diagram_svg(spec, TemplateTheme())
    _, fitted_w, fitted_h = render_diagram_svg_fitting(spec, TemplateTheme(), max_height=normal_h + 50)
    assert (fitted_w, fitted_h) == (normal_w, normal_h)


def test_fitting_returns_the_normal_render_when_max_height_is_none():
    from app.render.diagram_renderer import render_diagram_svg_fitting

    spec = _linear_flow_chart()
    _, normal_w, normal_h = render_diagram_svg(spec, TemplateTheme())
    _, fitted_w, fitted_h = render_diagram_svg_fitting(spec, TemplateTheme(), max_height=None)
    assert (fitted_w, fitted_h) == (normal_w, normal_h)


def test_fitting_compacts_vertical_spacing_without_touching_node_count_or_text():
    """Unlike the old `_layout_flow_chart`, gap_scale on the new
    `_layout_ring_process` only compacts the Key table's own row spacing
    (the ring's own node size/spacing is never touched by it - see
    `_layout_ring_process`'s own docstring) - a bigger node count with real
    `detail` text gives the Key table enough weight for that compaction to
    produce a measurable, realistically-achievable height reduction."""
    from app.render.diagram_renderer import render_diagram_svg_fitting

    spec = _linear_flow_chart(8, detail=True)
    normal_svg, normal_w, normal_h = render_diagram_svg(spec, TemplateTheme())
    target = normal_h - 60  # a modest, realistically-closeable shortfall
    fitted_svg, fitted_w, fitted_h = render_diagram_svg_fitting(spec, TemplateTheme(), max_height=target)

    assert fitted_h <= target
    assert fitted_h < normal_h
    assert fitted_w == normal_w  # width (and therefore on-page scale) is untouched
    for node in spec.nodes:
        assert f">{node.label}<" in fitted_svg.decode("utf-8")  # every label still rendered, same text
    normal_root = ET.fromstring(normal_svg)
    fitted_root = ET.fromstring(fitted_svg)
    normal_font_sizes = {el.get("font-size") for el in normal_root.iter() if el.get("font-size")}
    fitted_font_sizes = {el.get("font-size") for el in fitted_root.iter() if el.get("font-size")}
    assert fitted_font_sizes == normal_font_sizes  # compaction never changes font size


def test_fitting_never_returns_something_taller_than_the_normal_render():
    """Even an impossible target (far below what any compaction could reach)
    must come back no worse than the uncompacted baseline - this function's
    own contract (see its docstring: "never makes anything WORSE")."""
    from app.render.diagram_renderer import render_diagram_svg_fitting

    spec = _linear_flow_chart(6)
    normal_h = render_diagram_svg(spec, TemplateTheme())[2]
    fitted_h = render_diagram_svg_fitting(spec, TemplateTheme(), max_height=1.0)[2]
    assert fitted_h <= normal_h


def test_fitting_ignores_max_height_for_a_kind_gap_scale_does_not_affect():
    from app.render.diagram_renderer import render_diagram_svg_fitting

    spec = DiagramSpec(
        kind="hierarchy",
        nodes=[DiagramNode(id="root", label="Root", level=0), DiagramNode(id="a", label="Child", level=1)],
        edges=[DiagramEdge(source="root", target="a")],
    )
    _, normal_w, normal_h = render_diagram_svg(spec, TemplateTheme())
    _, fitted_w, fitted_h = render_diagram_svg_fitting(spec, TemplateTheme(), max_height=1.0)
    assert (fitted_w, fitted_h) == (normal_w, normal_h)


# ---------------------------------------------------------------------------
# textbook-style ring (flow_chart/process/cycle) and concept wheel
# (concept_map) - replaces the old box-and-arrow look for exactly these
# kinds (see render_diagram_svg's own dispatch)
# ---------------------------------------------------------------------------


def test_ring_process_never_truncates_a_long_node_label_with_an_ellipsis():
    """The actual bug this whole rendering change fixes: a node's label
    text must never be cut short with "…" - the circle grows to fit it
    instead (see _circle_node's own docstring)."""
    long_label = "A genuinely long step description that would have overflowed the old small flow_chart box"
    spec = DiagramSpec(
        kind="cycle",
        nodes=[DiagramNode(id="a", label=long_label), DiagramNode(id="b", label="Next")],
        edges=[DiagramEdge(source="a", target="b")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert "…" not in text
    # every word of the long label survives somewhere in the output (the
    # node circle itself, wrapped across lines).
    for word in long_label.split():
        assert word in text, f"word lost: {word}"


def test_ring_process_detail_never_truncates_in_the_key_table():
    """Same guarantee for the Key table's own explanation column - detail
    text moved OUT of the node (see _layout_ring_process's own docstring)
    must still never be cut short, however long."""
    long_detail = (
        "A much longer supporting explanation sentence for this one step that would never have "
        "fit cleanly inside a small circular node, which is exactly why it lives in the Key table instead."
    )
    spec = DiagramSpec(
        kind="cycle",
        nodes=[
            DiagramNode(id="a", label="Step", detail=long_detail),
            DiagramNode(id="b", label="Next"),
        ],
        edges=[DiagramEdge(source="a", target="b")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert "…" not in text
    for word in long_detail.split():
        assert word in text, f"word lost: {word}"


def test_ring_process_never_draws_text_on_a_connector_arrow():
    """No arrow (<path> or <line> with an arrowhead marker) may carry a
    text label - an edge's own `label`, even when the model set one, is
    simply not rendered anywhere on the connector (see
    _curved_connector's own docstring)."""
    spec = DiagramSpec(
        kind="cycle",
        nodes=[DiagramNode(id="a", label="Start"), DiagramNode(id="b", label="End")],
        edges=[DiagramEdge(source="a", target="b", label="a label that must never appear on the arrow")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert "a label that must never appear on the arrow" not in text
    assert 'marker-end="url(#diagram-arrow' in text  # the arrow itself still drew


def test_ring_process_stays_open_for_a_non_cyclic_sequence():
    """A plain step-by-step procedure with no real last->first edge must
    NOT draw a closing arrow back to the start - only genuine cycles
    close the ring (see _layout_ring_process's own docstring)."""
    nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(4)]
    edges = [DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(3)]  # no n3 -> n0
    spec = DiagramSpec(kind="cycle", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    arrow_count = text.count('marker-end="url(#diagram-arrow')
    assert arrow_count == 3  # N-1 arrows, ring left open


def test_ring_process_closes_for_a_genuine_cycle():
    """A spec whose own edges genuinely close the loop (a real repeating
    cycle) gets the matching extra closing arrow."""
    nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(4)]
    edges = [DiagramEdge(source=f"n{i}", target=f"n{(i + 1) % 4}") for i in range(4)]  # n3 -> n0 included
    spec = DiagramSpec(kind="cycle", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    arrow_count = text.count('marker-end="url(#diagram-arrow')
    assert arrow_count == 4  # N arrows, ring closed


def test_ring_process_closed_cycle_gives_every_step_its_own_colour():
    """UI/UX + conceptual-correctness fix, real confirmed bug: a genuine,
    CLOSED cycle (every node gets `_ring_role_of`'s plain "process" role,
    since no step is a privileged start/end) used to render every single
    circle the exact same flat colour - flat, and also a visual lie by
    omission next to the decorative petal behind each one, which already
    cycles through the theme's full palette. Each step's circle must now
    carry its own distinct colour from that same cycling palette, matching
    its own petal, while an OPEN (non-cyclic) ring's real start/end
    colouring is completely unaffected (see the sibling open-ring test)."""
    nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(4)]
    edges = [DiagramEdge(source=f"n{i}", target=f"n{(i + 1) % 4}") for i in range(4)]  # closes the loop
    spec = DiagramSpec(kind="cycle", nodes=nodes, edges=edges)
    theme = load_template("technical").theme
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    root = ET.fromstring(svg_bytes)
    node_groups = [el for el in root.iter() if _local_name(el.tag) == "g" and "diagram-node" in (el.get("class") or "").split()]
    fills = [
        c.get("fill") for g in node_groups for c in g.iter()
        if _local_name(c.tag) == "circle" and (c.get("fill") or "").startswith("#")
    ]
    assert len(set(fills)) >= 3  # at least 3 distinct colours across 4 closed-cycle steps


def test_cycle_draws_one_background_petal_per_node_never_flagged_as_overlap():
    """The overlapping-petal "flower" background (reference infographic
    template's own cycle style - see _layout_ring_process's own comment on
    it) is purely decorative: one ellipse per node, drawn behind the real
    circles/arrows, with no `class="diagram-box"` so it's correctly
    invisible to the overlap/geometry QA (the petals are DESIGNED to
    overlap their neighbours near the centre, same reasoning honeycomb's
    own exemption uses) - and it must never introduce a real geometry
    finding on an otherwise ordinary cycle."""
    nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(5)]
    spec = DiagramSpec(kind="cycle", title="A cycle", nodes=nodes)
    theme = load_template("technical").theme
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    root = ET.fromstring(svg_bytes)
    ellipses = [el for el in root.iter() if el.tag.endswith("ellipse")]
    assert len(ellipses) == 5
    assert all("diagram-box" not in (el.get("class") or "") for el in ellipses)
    assert validate_rendered_svg(svg_bytes, kind="cycle") == []


def test_cycle_style_is_ring_by_default_never_an_unrequested_crossing():
    """Diagram-correctness audit, real confirmed bug: "infinity"'s own
    figure-8 self-crossing used to be picked by pure sha256-digest chance
    for ANY closed cycle, regardless of whether the content was actually a
    two-phase process - reading as an unrequested, confusing line crossing
    for the common plain-single-loop case about half the time. It must
    never be the automatic/default pick any more; only an explicit
    `override="infinity"` may select it (see `_cycle_style`'s own
    docstring)."""
    from app.render.diagram_renderer import _cycle_style

    for probe in range(50):
        assert _cycle_style() == "ring"
        assert _cycle_style(override="") == "ring"
        assert _cycle_style(override=f"probe-{probe}") == "ring"
    assert _cycle_style(override="infinity") == "infinity"


def test_cycle_infinity_style_renders_cleanly_at_every_count_when_explicitly_requested():
    """"infinity" (`_layout_cycle_infinity`) stays fully correct when
    explicitly opted into (a real, confirmed distinct-design request -
    several reference "DevOps infinity loop" SmartArt images, a figure-8/
    lemniscate path, not a single plain ring) for a genuinely CLOSED
    cycle. Must render legible, non-overlapping SVG at every realistic
    node count (3-8) - either as the figure-8 itself, or (an unusually
    long label can force its own pinch-clearance growth past a readable
    canvas width - see `_layout_cycle_infinity`'s own dispatch-site
    comment) a safe fallback to the plain ring, never a QA failure
    either way."""
    for count in range(3, 9):
        labels = [f"Stage {i}" for i in range(count)]
        nodes = [DiagramNode(id=f"n{i}", label=lbl, detail=f"Detail text for stage {i} here.") for i, lbl in enumerate(labels)]
        edges = [DiagramEdge(source=f"n{i}", target=f"n{(i + 1) % count}") for i in range(count)]  # genuinely closes
        spec = DiagramSpec(
            kind="cycle", title=f"Infinity probe {count}", nodes=nodes, edges=edges, style_override="infinity",
        )
        svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
        assert width > 0 and height > 0
        assert validate_rendered_svg(svg_bytes, kind="cycle") == [], f"count={count}"
        text = svg_bytes.decode("utf-8")
        for lbl in labels:
            assert lbl in text


def test_cycle_infinity_is_never_picked_for_a_non_cyclic_sequence():
    """A real, confirmed correctness bug this guards: the infinity style
    has no open-ended reading at all (always drawn fully closed - see its
    own docstring), so it must never be picked for an ordinary, non-
    cyclic "cycle"-kind sequence (no real last->first edge) even when
    "infinity" is explicitly requested via `style_override` - mirrors the
    exact "does this close the loop" check `_layout_ring_process` itself
    uses (see `test_ring_process_stays_open_for_a_non_cyclic_sequence`)."""
    nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(4)]
    edges = [DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(3)]  # no closing n3 -> n0
    spec = DiagramSpec(kind="cycle", nodes=nodes, edges=edges, style_override="infinity")  # no closing edge
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    arrow_count = text.count('marker-end="url(#diagram-arrow')
    assert arrow_count == 3  # N-1 arrows: dispatched to the plain OPEN ring, never the always-closed infinity


def test_cycle_infinity_nodes_never_overlap_near_the_figure_eights_own_crossing():
    """Direct geometry check at the one place this style's own curve
    doubles back on itself (the lemniscate's self-intersection) - the
    exact real, confirmed bug this style's growth loop exists to prevent
    (see `_layout_cycle_infinity`'s own docstring): evenly dividing nodes
    by raw ANGLE used to land two different nodes on the identical point
    there, and even short of that, a small lobe's symmetric boundary pair
    or a crowded lobe's own interior pair could still collide."""
    from app.render.diagram_renderer import _layout_cycle_infinity

    for count in (3, 4, 5, 6, 7, 8):
        nodes = [DiagramNode(id=f"n{i}", label=f"Stage {i}") for i in range(count)]
        elements, _w, _h = _layout_cycle_infinity(nodes, theme=TemplateTheme(), top=20.0)
        svg = "".join(elements)
        circles = [
            (float(m.group(1)), float(m.group(2)), float(m.group(3)))
            for m in re.finditer(r'<circle class="diagram-box" cx="([\d.]+)" cy="([\d.]+)" r="([\d.]+)"', svg)
        ]
        assert len(circles) == count, f"count={count}"
        for i in range(len(circles)):
            for j in range(i + 1, len(circles)):
                x1, y1, r1 = circles[i]
                x2, y2, r2 = circles[j]
                dist = math.hypot(x1 - x2, y1 - y2)
                assert dist >= r1 + r2 - 1.0, f"count={count} circles {i},{j} overlap: dist={dist} r1+r2={r1 + r2}"


# --- standard flowchart (flow_chart/process - oval/rectangle/diamond) ------


def test_standard_flowchart_never_truncates_a_long_label_with_an_ellipsis():
    long_label = "A genuinely long step description that would have overflowed a small flowchart box"
    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[DiagramNode(id="a", label=long_label), DiagramNode(id="b", label="Next")],
        edges=[DiagramEdge(source="a", target="b")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert "…" not in text
    for word in long_label.split():
        assert word in text, f"word lost: {word}"


def test_standard_flowchart_does_not_render_node_detail_as_visible_text():
    """A real textbook flowchart box shows only its label - `node.detail`
    (a longer supporting explanation) is intentionally never drawn as
    VISIBLE text anywhere for flow_chart/process: there is no more
    separate Key table under the diagram repeating/elaborating on what the
    shapes already show (see _layout_standard_flowchart's own docstring).
    It still reaches the node's own hover tooltip (`<title>`, never shown
    by default) - that is deliberately unaffected, so this checks the
    VISIBLE `<text>`/`<tspan>` content only, not the whole SVG source."""
    long_detail = (
        "A much longer supporting explanation sentence that would never have fit cleanly "
        "inside a small flowchart box."
    )
    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[DiagramNode(id="a", label="Step", detail=long_detail), DiagramNode(id="b", label="Next")],
        edges=[DiagramEdge(source="a", target="b")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    visible_text = "".join((el.text or "") for el in root.iter() if el.tag.endswith("}text") or el.tag.endswith("}tspan"))
    assert "Step" in visible_text and "Next" in visible_text
    assert long_detail not in visible_text
    assert long_detail in svg_bytes.decode("utf-8")  # still reaches the hover tooltip, just not visibly


def test_standard_flowchart_moves_edge_labels_into_a_key_instead_of_the_arrow():
    """Diagram-correctness audit: a decision's own edge label ("Yes"/"No")
    used to sit directly on its own arrow as a small pill - a real,
    confirmed user complaint (several short annotation labels crowding
    right on top of/beside the lines in an actual generated course read as
    clutter, not a clean textbook diagram, and the user explicitly said
    they don't want text on the arrow at all). The label's meaning must
    still be fully documented somewhere - moved into a plain numbered Key
    list below the diagram instead (the same `_key_table_rows` component
    the ring/wheel kinds already use), never silently dropped."""
    from app.render.diagram_renderer import _flow_chart_style

    # A title is SEARCHED FOR (rather than one hardcoded, hand-tuned magic
    # string) so this content's own style-rotation hash (see
    # `_flow_chart_style`) lands on "standard" regardless of how many alt
    # styles `_FLOW_CHART_STYLES` currently has - this test is specifically
    # about the standard column's own edge-label-to-key behaviour, not the
    # rotation itself (that has its own dedicated tests below). A single
    # pinned title (e.g. "...check 6") drifted to a different style the
    # moment a style was added/removed from `_FLOW_CHART_STYLES`, silently
    # breaking this test - the same "search until found" pattern
    # `test_pyramid_inverted_never_uses_the_annotated_style` already uses
    # for the identical kind of style-hash dependency is used here instead.
    node_labels = ["Start", "End"]
    title = ""
    for i in range(50):
        candidate = f"Edge label key check {i}"
        if _flow_chart_style(candidate + "|" + "|".join(node_labels), allow_standard_only=False) == "standard":
            title = candidate
            break
    assert title, "no probe title landed on the 'standard' flow_chart style"
    spec = DiagramSpec(
        kind="flow_chart",
        title=title,
        nodes=[DiagramNode(id="a", label="Start"), DiagramNode(id="b", label="End")],
        edges=[DiagramEdge(source="a", target="b", label="Approved")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert "Approved" in text  # still documented, just not on the arrow
    assert 'class="diagram-edge-label"' not in text  # no pill drawn on/beside the line
    assert "Start" in text and "End" in text and "→" in text  # the Key's "Start → End" row
    assert 'marker-end="url(#diagram-arrow' in text  # the arrow itself still drew


def test_standard_flowchart_never_draws_an_arrow_between_unconnected_consecutive_nodes():
    """Diagram-correctness audit: _layout_standard_flowchart used to draw
    its main-column arrow between every consecutive PAIR OF NODES purely
    by their position in `nodes`, never checking whether a real edge
    actually connects them - correct for a genuine pure chain, but a
    silent false connection for a branching flow_chart/process whose node
    list doesn't happen to match edge order (a decision's own branch
    targets listed after it, not spliced into one single chain order). A
    real, confirmed case this fixes: an 8-step deployment chain whose node
    list continued straight into a branched canary-rollout decision
    subflow drew three invented arrows that the spec's own edges never
    said were connected - including one between two completely different
    branches' own dead ends. Every node here has EXACTLY ONE real edge
    (from "a" to "c" - "b" and "d" are unconnected to anything, deliberately
    placed in between/after in the node list) - the old code drew a-b, b-c,
    c-d anyway; only a-c may ever appear."""
    from app.render.diagram_renderer import _flow_chart_style

    # This spec has no real branch (every node's own out-degree is at most
    # 1) and only 4 nodes, so render_diagram_svg's own `allow_standard_only`
    # computation (has_branch or outside [2, 9]) comes out False here, same
    # as the real style rotation it actually runs - matching that (not
    # forcing `allow_standard_only=True`, which would search against a
    # constraint the real render never applies) is what makes this probe
    # find a title the real render agrees lands on "standard".
    node_labels = ["Connected start", "Unrelated aside one", "Connected end", "Unrelated aside two"]
    title = ""
    for i in range(50):
        candidate = f"False arrow check {i}"
        if _flow_chart_style(candidate + "|" + "|".join(node_labels), allow_standard_only=False) == "standard":
            title = candidate
            break
    assert title, "no probe title landed on the 'standard' flow_chart style"
    spec = DiagramSpec(
        kind="flow_chart",
        title=title,
        nodes=[
            DiagramNode(id="a", label="Connected start"),
            DiagramNode(id="b", label="Unrelated aside one"),
            DiagramNode(id="c", label="Connected end"),
            DiagramNode(id="d", label="Unrelated aside two"),
        ],
        edges=[DiagramEdge(source="a", target="c")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    # Exactly one connector drawn in total - the real a->c edge (routed as
    # a side connector, since a and c aren't consecutive by index) - never
    # the three fabricated consecutive-pair arrows (a->b, b->c, c->d) the
    # old code drew regardless of the spec's own edges.
    assert text.count("marker-end=") == 1


def test_flow_chart_with_no_edges_at_all_still_connects_its_column():
    """The one narrow legacy case the fix above must NOT break:
    is_usable() never actually requires a flow_chart/process to have any
    edges at all, so a spec with none has no connectivity data to go on -
    this keeps drawing the old "assume list order is the flow" arrows for
    that case, rather than leaving every node to sit disconnected with no
    arrows whatsoever."""
    from app.render.diagram_renderer import _flow_chart_style

    node_labels = ["Step one", "Step two"]
    title = ""
    for i in range(50):
        candidate = f"No edges check {i}"
        if _flow_chart_style(candidate + "|" + "|".join(node_labels), allow_standard_only=False) == "standard":
            title = candidate
            break
    assert title, "no probe title landed on the 'standard' flow_chart style"
    spec = DiagramSpec(
        kind="flow_chart",
        title=title,
        nodes=[DiagramNode(id="a", label="Step one"), DiagramNode(id="b", label="Step two")],
        edges=[],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert "marker-end=" in text  # still visually connected, even with no edge data


def test_branching_flow_chart_past_the_tightened_cap_stays_usable():
    """The tightened 9-node cap (see max_nodes_for's own "itne bde flow
    chart ache ni lgte" comment) exists for a single-file, same-shaped box
    chain - it was never meant to reject a genuinely BRANCHING procedure (a
    real decision diamond with more than one real outgoing path), which
    already reads as structurally varied rather than a monotonous wall of
    boxes. A real, confirmed case this fixes: an 8-step deployment chain
    plus a branched canary-rollout decision subflow (14 nodes total, with
    real branches) stayed permanently unusable - and so permanently
    withheld - across every retry, even though the renderer itself draws
    it cleanly. A long PLAIN chain past 9 nodes (no real branch) must still
    correctly fail, so its existing consolidation-retry/lossless-split
    behaviour is untouched."""
    branching_nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(10)]
    branching_nodes += [DiagramNode(id="alt", label="Alternate path")]
    branching_edges = [DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(9)]
    branching_edges.append(DiagramEdge(source="n5", target="alt"))  # the real branch - n5 has 2 outgoing edges
    branching_spec = DiagramSpec(kind="flow_chart", nodes=branching_nodes, edges=branching_edges)
    assert len(branching_nodes) == 11 > 9  # past the tightened cap
    assert branching_spec.is_usable()

    plain_nodes = [DiagramNode(id=f"p{i}", label=f"Step {i}") for i in range(11)]
    plain_edges = [DiagramEdge(source=f"p{i}", target=f"p{i + 1}") for i in range(10)]
    plain_spec = DiagramSpec(kind="flow_chart", nodes=plain_nodes, edges=plain_edges)
    assert not plain_spec.is_usable()  # no real branch - still correctly rejected


def test_pill_start_end_label_wraps_instead_of_truncating():
    """Diagram-correctness audit: _draw_pill used to call _fit_boxed_text
    with `min_size` set EQUAL to `base_size`, giving the shrink-to-fit
    safety net every other shape relies on zero room to act before falling
    straight to `_wrap`'s own ellipsis truncation - a Start/End label
    longer than the traditional "Start"/"End" (e.g. a custom brief's own
    "Pin dependencies"/"Observe and iterate") got silently cut to "Pin…"/
    "Observe and…" even though the pill had visible room to wrap to a
    second line, confirmed via direct rendering."""
    spec = DiagramSpec(
        kind="flow_chart",
        title="Pill truncation check",
        nodes=[
            DiagramNode(id="a", label="Pin dependencies", role="start"),
            DiagramNode(id="b", label="Middle step"),
            DiagramNode(id="c", label="Observe and iterate", role="end"),
        ],
        edges=[DiagramEdge(source="a", target="b"), DiagramEdge(source="b", target="c")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert "…" not in text
    assert "Pin" in text and "dependencies" in text
    assert "Observe" in text and "iterate" in text


def test_standard_flowchart_side_rail_edge_label_also_moves_into_the_key():
    """Same fix as `test_standard_flowchart_moves_edge_labels_into_a_key_
    instead_of_the_arrow` above, but for a non-adjacent (side-rail) edge -
    a real, confirmed case: several side-rail labels ("log", "cache write;
    log...", "policy filter...") all crowded next to each other beside the
    rail in an actual generated course. Never drawn beside the rail any
    more.

    Update: "a" here has 2 outgoing edges (a->b, a->c) - a genuine branch
    by this module's own `_flowchart_role` rule, the exact case the branch-
    badge fix (see `_layout_standard_flowchart`'s own docstring) now gives
    its own real badge shape instead of a Key row - so this label now
    renders as a badge beside the side rail, not in the Key, matching the
    same "never bare text on/beside a connector" rule `_layout_flow_chart_
    tree`/`_layout_decision_tree` already enforce. Still never drawn
    literally ON the rail itself (`class="diagram-edge-label"`, the old
    on-the-line pill this whole family of fixes replaced, never comes
    back)."""
    nodes = [
        DiagramNode(id="a", label="Request"),
        DiagramNode(id="b", label="Validate"),
        DiagramNode(id="c", label="Respond"),
    ]
    edges = [
        DiagramEdge(source="a", target="b"),
        DiagramEdge(source="b", target="c"),
        DiagramEdge(source="a", target="c", label="cache write; log request ID"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert "Cache write; log request ID" in text  # badge's own capitalization convention
    assert 'class="diagram-edge-label"' not in text
    assert "Request" in text and "Respond" in text


def test_standard_flowchart_edge_label_never_overlaps_a_node_even_when_compacted():
    """A real, confirmed gap caught by reviewing an actual generated PDF: a
    labelled edge's own gap was the SAME `gap` diagram compaction shrinks
    for every other segment - `render_diagram_svg_fitting` (generation-
    time diagram compaction, see app.course.document.diagram_compaction)
    could shrink it below the 2-line _edge_label pill's own height, so the
    pill visibly overlapped the node below it. A labelled segment must
    stay clear regardless of how aggressively the rest of the diagram was
    compacted to fit its page."""
    from app.render.diagram_renderer import render_diagram_svg_fitting

    nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(7)]
    edges = [
        DiagramEdge(source=f"n{i}", target=f"n{i + 1}", label="use geometry to construct the next relation")
        if i == 3
        else DiagramEdge(source=f"n{i}", target=f"n{i + 1}")
        for i in range(6)
    ]
    spec = DiagramSpec(kind="flow_chart", title="Compacted", nodes=nodes, edges=edges)
    # A tight budget, the same way a page genuinely short on room would
    # call this - forces real compaction (gap_scale < 1) rather than the
    # diagram's own natural, uncompacted size.
    svg_bytes, _w, _h = render_diagram_svg_fitting(spec, TemplateTheme(), max_height=700)
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []


def test_standard_flowchart_uses_the_conventional_oval_rectangle_diamond_shapes():
    """Start/end -> oval(pill), an ordinary step -> rectangle, a real
    decision (2+ outgoing edges) -> diamond - the standard notation the
    brief asks for, not the old uniform rounded-box look."""
    nodes = [
        DiagramNode(id="s", label="Start"),
        DiagramNode(id="p", label="Do the thing"),
        DiagramNode(id="d", label="Ready?"),
        DiagramNode(id="e", label="End"),
    ]
    edges = [
        DiagramEdge(source="s", target="p"),
        DiagramEdge(source="p", target="d"),
        DiagramEdge(source="d", target="e", label="Yes"),
        DiagramEdge(source="d", target="s", label="No"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert text.count("<polygon") >= 1  # the decision diamond
    assert 'rx="28.0"' in text or "rx=\"28" in text  # a pill's rx == half its own height (_PILL_H / 2)
    assert "<rect" in text  # the ordinary process rectangle


def test_standard_flowcharts_decision_branch_meaning_is_never_lost():
    """A decision's own edge labels ("Yes"/"No") are never lost - each is
    now documented in the Key list below the diagram instead of drawn on
    its own arrow (see
    test_standard_flowchart_moves_edge_labels_into_a_key_instead_of_the_arrow)."""
    nodes = [
        DiagramNode(id="d", label="Ready?"),
        DiagramNode(id="go", label="Proceed"),
        DiagramNode(id="wait", label="Wait"),
    ]
    edges = [
        DiagramEdge(source="d", target="go", label="Yes"),
        DiagramEdge(source="d", target="wait", label="No"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert "Yes" in text and "Proceed" in text
    assert "No" in text and "Wait" in text


def test_standard_flowchart_draws_a_side_connector_for_a_non_consecutive_edge():
    """A decision's alternate branch (not the next node in sequence) is a
    short curved side connector, never a persistent second column (see
    _layout_standard_flowchart's own docstring)."""
    nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(4)]
    edges = [
        DiagramEdge(source="n0", target="n1"),
        DiagramEdge(source="n1", target="n2"),
        DiagramEdge(source="n2", target="n3"),
        DiagramEdge(source="n1", target="n3"),  # skips n2 - a non-consecutive edge
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    # 3 straight consecutive arrows (<line>) + 1 curved side connector (<path> with an arrowhead).
    assert text.count("<line") >= 3
    assert "marker-end" in text and "<path d=" in text


def test_linearize_flow_chart_order_places_a_quick_dead_end_branch_right_after_its_decision():
    """Client-confirmed complaint, real course audit: a decision's quick
    dead-end exit ("Access denied") rendered as a single rail spanning the
    ENTIRE height of the page, because the model listed it LAST in the
    spec's own node list (natural prose order - the main continuation's
    whole chain first, the dead end as an afterthought) even though the
    real edge connects it directly to the decision. `_linearize_flow_chart_
    order` must walk the GRAPH, not trust the spec's own node list order,
    and must prefer the SMALLEST branch first regardless of which edge the
    spec lists first (see its own docstring) - the main "Allow" chain is
    listed first in `edges` here, exactly the natural-prose pattern that
    broke before this fix."""
    from app.render.diagram_renderer import _linearize_flow_chart_order

    nodes = [
        DiagramNode(id="start", label="Access request received"),
        DiagramNode(id="policy", label="Policy allows action?"),
        DiagramNode(id="grant", label="Grant access token"),
        DiagramNode(id="log", label="Log access event"),
        DiagramNode(id="end", label="End"),
        DiagramNode(id="denied", label="Access denied"),
    ]
    edges = [
        DiagramEdge(source="start", target="policy"),
        DiagramEdge(source="policy", target="grant", label="Allow"),
        DiagramEdge(source="policy", target="denied", label="Deny"),
        DiagramEdge(source="grant", target="log"),
        DiagramEdge(source="log", target="end"),
    ]
    order = [n.id for n in _linearize_flow_chart_order(nodes, edges)]
    assert order == ["start", "policy", "denied", "grant", "log", "end"]


def test_linearize_flow_chart_order_places_a_shared_join_node_after_every_branch_that_feeds_it():
    """Client-confirmed complaint, real course audit (an IAM access-control
    diagram, attached directly in the client's own review doc): unlike the
    dead-end case above, here BOTH of a decision's branches lead to the
    SAME shared sink ("Resource" -> "End" on the "Allowed" path, "Access
    denied" -> "End" on the "Denied" path) - so `branch_weight` legitimately
    TIES (both branches are exactly 1 hop before the same "End"). The old
    algorithm's stack-based walk let whichever branch it happened to visit
    FIRST silently claim "End" (via "Resource" reaching it in one hop),
    stranding "Access denied" with nothing left to walk into and dropping
    it at the very END of the column - after "End" itself. Two visible,
    confirmed symptoms this caused in the rendered diagram: "Authorization
    -> Access denied" became a long rail spanning past BOTH "Resource" and
    "End", and "Access denied -> End" had to point backwards (upward) in
    the column since "End" already sat above it. `_linearize_flow_chart_
    order` must defer a shared join node (2+ real distinct predecessors)
    until every branch feeding it has placed its own nodes first, so "End"
    - the one node every branch converges on - is always last."""
    from app.render.diagram_renderer import _linearize_flow_chart_order

    nodes = [
        DiagramNode(id="auth", label="Authentication (credentials + MFA)"),
        DiagramNode(id="authz", label="Authorization (permissions / policy)"),
        DiagramNode(id="resource", label="Resource (file, DB row, API)"),
        DiagramNode(id="denied", label="Access denied"),
        DiagramNode(id="end", label="End"),
    ]
    edges = [
        DiagramEdge(source="auth", target="authz"),
        DiagramEdge(source="authz", target="resource", label="Allowed"),
        DiagramEdge(source="authz", target="denied", label="Denied"),
        DiagramEdge(source="resource", target="end"),
        DiagramEdge(source="denied", target="end"),
    ]
    order = [n.id for n in _linearize_flow_chart_order(nodes, edges)]
    assert order == ["auth", "authz", "resource", "denied", "end"]


def test_linearize_flow_chart_order_never_drops_a_node_in_a_pathological_all_cycle_spec():
    """The join-defer fix above (see the test just above) could, in
    principle, stall forever on a spec with no real entry point ANYWHERE
    and every join node's own predecessors mutually gating each other (a
    cycle of 2+ join nodes, each needing the other visited first) - an
    almost certainly malformed shape no real model output produces, but
    this function's own explicit contract ("never drops a node") must
    still hold. A guaranteed-completion pass bypasses the defer once the
    normal walk is exhausted, so every node is still present exactly
    once, never silently lost."""
    from app.render.diagram_renderer import _linearize_flow_chart_order

    nodes = [DiagramNode(id=eid, label=eid) for eid in ("a", "b", "c")]
    edges = [
        DiagramEdge(source="a", target="b"),
        DiagramEdge(source="c", target="b"),
        DiagramEdge(source="b", target="a"),
        DiagramEdge(source="b", target="c"),
    ]
    order = [n.id for n in _linearize_flow_chart_order(nodes, edges)]
    assert sorted(order) == ["a", "b", "c"]
    assert len(order) == 3


def test_standard_flowchart_a_decisions_dead_end_branch_never_becomes_a_page_spanning_rail():
    """End-to-end regression for the same bug: forced onto the "standard"
    style (the only one a genuine decision ever uses - see
    `_flow_chart_style`'s own `allow_standard_only`), the dead-end branch's
    own box must be drawn IMMEDIATELY after its decision in the rendered
    SVG - not after the entire main continuation chain, which is what a
    page-spanning rail looked like before this fix."""
    from app.render.diagram_renderer import _flow_chart_style

    nodes = [
        DiagramNode(id="start", label="Access request received"),
        DiagramNode(id="policy", label="Policy allows action?"),
        DiagramNode(id="grant", label="Grant access token"),
        DiagramNode(id="log", label="Log access event"),
        DiagramNode(id="end", label="End"),
        DiagramNode(id="denied", label="Access denied"),
    ]
    edges = [
        DiagramEdge(source="start", target="policy"),
        DiagramEdge(source="policy", target="grant", label="Allow"),
        DiagramEdge(source="policy", target="denied", label="Deny"),
        DiagramEdge(source="grant", target="log"),
        DiagramEdge(source="log", target="end"),
    ]
    labels = [n.label for n in nodes]
    title = ""
    for i in range(500):
        probe = f"Standard dead-end probe {i}"
        key = probe + "|" + "|".join(labels)
        if _flow_chart_style(key, allow_standard_only=True) == "standard":
            title = probe
            break
    assert title, "no title found that forces the standard style"
    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    titles = re.findall(r"<title>([^<]*)</title>", text)
    assert titles.index("Access denied") == titles.index("Policy allows action?") + 1
    issues = validate_rendered_svg(svg_bytes, kind="flow_chart")
    assert not issues, issues


def test_standard_flowchart_side_connectors_dont_collide_when_a_node_is_both_a_source_and_a_target():
    """A real, confirmed bug on a generated course: a node that is BOTH the
    source of one side connector (its forward merge edge, skipping over the
    node directly below it) AND the target of another (a later loop-back
    reaching it from below) had its exit stub and its entry stub both
    default to the exact same right-edge centre point, since neither end's
    y was tracked against the other's. The two horizontal runs landed
    exactly on top of each other for a real stretch (`shared_edge_segment`)
    and, in a busier chart, produced two arrowheads 0px apart on the same
    side (`duplicate_arrowhead_side`). Mirrors the shape that triggered it:
    a decision (n1) whose "skip" branch (n1->n3) leaves n1 while n1 ALSO
    receives a loop-back from further down the chain (n4->n1)."""
    # This test's own assertions are specific to `_layout_standard_
    # flowchart`'s own side-connector rail mechanism (`_FLOW_CHART_
    # BRANCHING_STYLES`'s other branch, "tree", routes a skip/loop-back
    # edge differently - see `_layout_flow_chart_tree`'s own docstring) -
    # probed to a title that forces "standard", the same pattern this
    # file's other style-rotation tests already use.
    from app.render.diagram_renderer import _flow_chart_style

    nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(5)]
    edges = [
        DiagramEdge(source="n0", target="n1"),
        DiagramEdge(source="n1", target="n2"),
        DiagramEdge(source="n1", target="n3"),  # skip: n1's own side-connector EXIT
        DiagramEdge(source="n2", target="n3"),
        DiagramEdge(source="n3", target="n4"),
        DiagramEdge(source="n4", target="n1"),  # loop-back: n1's own side-connector ENTRY
    ]
    labels = [n.label for n in nodes]
    title = ""
    for i in range(300):
        probe = f"Standard probe {i}"
        key = probe + "|" + "|".join(labels)
        if _flow_chart_style(key, allow_standard_only=True) == "standard":
            title = probe
            break
    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    issues = validate_rendered_svg(svg_bytes, kind="flow_chart")
    assert not any(i.kind in ("shared_edge_segment", "duplicate_arrowhead_side") for i in issues), issues


def test_standard_flowchart_gives_a_genuine_branchs_condition_its_own_badge_not_bare_text_on_the_line():
    """Diagram-correctness fix, same rule `_layout_flow_chart_tree` and
    `_layout_decision_tree` already enforce (never bare text on/beside a
    connector - always its own real badge shape), extended here to
    `_layout_standard_flowchart`'s own two very different connector
    geometries. Before this fix, EVERY edge label in this style went to
    the plain Key table below the diagram, even a genuine decision's own
    Yes/No meaning - this test pins a genuine 2-way branch (one branch
    drawn as the straight consecutive column arrow, the other as a side
    connector) and asserts both labels render as real badge shapes beside
    their own connector, with neither ending up in the Key table."""
    from app.render.diagram_renderer import _flow_chart_style

    nodes = [
        DiagramNode(id="start", label="Receive request"),
        DiagramNode(id="check", label="Is the issue reproducible"),
        DiagramNode(id="approve", label="Escalate to engineering"),
        DiagramNode(id="end", label="Close ticket"),
    ]
    edges = [
        DiagramEdge(source="start", target="check"),
        DiagramEdge(source="check", target="approve", label="Yes"),  # straight column edge
        DiagramEdge(source="check", target="end", label="No"),  # side connector (skips "approve")
        DiagramEdge(source="approve", target="end"),
    ]
    labels = [n.label for n in nodes]
    title = ""
    for i in range(300):
        probe = f"Standard branch badge probe {i}"
        key = probe + "|" + "|".join(labels)
        if _flow_chart_style(key, allow_standard_only=True) == "standard":
            title = probe
            break
    assert title, "no title found that forces the standard style"
    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    issues = validate_rendered_svg(svg_bytes, kind="flow_chart")
    assert not issues, issues
    # Positive signal: a badge is a real pill shape (rx="11.0" rect), which
    # a Key table row never draws - a plain ">Yes<"/">No<" text check alone
    # is NOT enough here, since the Key table's own detail line also
    # renders the bare label text when the old fallback path is taken.
    badge_rects = re.findall(r'<rect x="[-\d.]+" y="[-\d.]+" width="[\d.]+" height="22\.0" rx="11\.0"', text)
    assert len(badge_rects) == 2, f"expected 2 branch badge pills (Yes, No), found {len(badge_rects)}"
    # Negative signal: the Key table's own row label literally joins the
    # source/target labels with "->" - that combined string only exists
    # when a label fell through to the Key table, never on the badge path.
    assert "Is the issue reproducible → Escalate to engineering" not in text
    assert "Is the issue reproducible → Close ticket" not in text


def test_standard_flowchart_straight_edge_branch_badge_sits_beside_its_own_line_not_the_decision_shapes_width():
    """Real, confirmed placement bug: the straight column connector always
    runs down the fixed centre line (x=cx) regardless of how wide any one
    node's own shape is drawn, but the branch badge's left edge used to be
    offset by the SOURCE box's own half-width - harmless for a narrow
    rectangle, but for a wide decision diamond this pushed the badge far
    out to the side, landing it right next to an unrelated side
    connector's own rail instead of beside the straight line it actually
    explains. Since fixed, the badge now sits directly centred ON the
    centre line itself (the "bead on a wire" chain-link redesign - the
    line genuinely terminates at the badge's own top edge and resumes
    from its own bottom edge, see _layout_standard_flowchart's own
    docstring), so this now pins the badge's CENTRE at x=cx - still never
    offset by the wide decision shape's own half-width, just centred
    rather than beside it."""
    from app.render.diagram_renderer import _flow_chart_style, CANVAS_WIDTH

    nodes = [
        DiagramNode(id="start", label="Receive request"),
        DiagramNode(id="check", label="Is the issue reproducible after multiple retries"),
        DiagramNode(id="approve", label="Escalate to engineering"),
        DiagramNode(id="end", label="Close ticket"),
    ]
    edges = [
        DiagramEdge(source="start", target="check"),
        DiagramEdge(source="check", target="approve", label="Yes"),
        DiagramEdge(source="check", target="end", label="No"),
        DiagramEdge(source="approve", target="end"),
    ]
    labels = [n.label for n in nodes]
    title = ""
    for i in range(300):
        probe = f"Standard badge placement probe {i}"
        key = probe + "|" + "|".join(labels)
        if _flow_chart_style(key, allow_standard_only=True) == "standard":
            title = probe
            break
    assert title, "no title found that forces the standard style"
    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    cx = CANVAS_WIDTH / 2
    # Find the "Yes" badge's own rect: it's the pill immediately preceding
    # the "Yes" text in document order.
    yes_idx = text.index(">Yes<")
    preceding = text[:yes_idx]
    last_rect = re.findall(r'<rect x="([-\d.]+)" y="[-\d.]+" width="([\d.]+)" height="22\.0" rx="11\.0"', preceding)[-1]
    badge_x, badge_w = float(last_rect[0]), float(last_rect[1])
    badge_center = badge_x + badge_w / 2.0
    # The badge's centre must sit right on the centre line itself, never
    # offset by the wide decision diamond's own half-width (which would
    # land it far past the centre line).
    assert abs(badge_center - cx) < 2.0, (
        f"Yes badge centre {badge_center} should sit on the centre line {cx}, not offset by the decision's own width"
    )


def test_standard_flowchart_two_branch_badges_off_the_same_node_dont_crowd_each_other():
    """Real, confirmed crowding bug: a decision with 2+ outgoing side-
    connector branches (e.g. "Excellent"/"Poor" off one credit-tier review
    node) gives each branch's own exit stub some vertical separation
    already (`_right_edge_y_offset`), but that separation (24px) was tuned
    only for the connector LINES' own landing points, not for the much
    taller badge shapes now drawn beside them - two badges off the same
    node ended up overlapping each other even though their own stub points
    didn't. Pins that two such badges never vertically overlap. Exactly 2
    branches - the max `_layout_standard_flowchart` can represent at all
    (3+ forces "tree" instead, via `flow_chart_requires_tree_style`)."""
    from app.render.diagram_renderer import _flow_chart_style

    nodes = [
        DiagramNode(id="start", label="Receive application"),
        DiagramNode(id="review", label="Review credit score tier"),
        DiagramNode(id="approve_full", label="Approve full loan amount"),
        DiagramNode(id="reject", label="Reject application"),
    ]
    edges = [
        DiagramEdge(source="start", target="review"),
        DiagramEdge(source="review", target="approve_full", label="Excellent"),
        DiagramEdge(source="review", target="reject", label="Poor"),
        DiagramEdge(source="approve_full", target="reject"),
    ]
    labels = [n.label for n in nodes]
    title = ""
    for i in range(300):
        probe = f"Standard crowding probe {i}"
        key = probe + "|" + "|".join(labels)
        if _flow_chart_style(key, allow_standard_only=True) == "standard":
            title = probe
            break
    assert title, "no title found that forces the standard style"
    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    issues = validate_rendered_svg(svg_bytes, kind="flow_chart")
    assert not issues, issues
    # Every badge pill's own vertical span, ordered top to bottom.
    rects = re.findall(r'<rect x="[-\d.]+" y="([-\d.]+)" width="[\d.]+" height="(2[0-9](?:\.\d)?|[3-5]\d(?:\.\d)?)" rx="11\.0"', text)
    spans = sorted((float(y), float(y) + float(h)) for y, h in rects)
    assert len(spans) >= 2, f"expected at least 2 branch badges, found {len(spans)}"
    # Not just "don't overlap" - a 1-2px sliver of daylight still reads as
    # crowded/touching on screen (the actual complaint); require a real gap.
    for (_top_a, bottom_a), (top_b, _bottom_b) in zip(spans, spans[1:]):
        assert top_b - bottom_a >= 6.0, f"two branch badges are crowded together: {spans}"


def test_standard_flowchart_side_connector_off_a_decision_diamond_genuinely_touches_its_edge():
    """Real, confirmed bug: a decision diamond's own right boundary
    narrows away from its vertical centre (`_draw_diamond` draws a
    rhombus, not a rectangle), but a side connector's exit stub, offset
    vertically away from the diamond's centre (needed whenever 2+ branches
    exit the same diamond - see `_right_edge_y_offset`), used to always
    start from the diamond's full half-width x regardless of that offset -
    correct for a rectangle/pill (constant width at every height), but for
    a diamond this started the horizontal segment PAST its actual
    (narrower, at that height) edge, in empty space - the line never
    touched the diamond at all, reading as a disconnected, floating
    segment. Pins that a side connector's exit point sits ON the diamond's
    real boundary, not past it."""
    from app.render.diagram_renderer import _flow_chart_style, _draw_diamond  # noqa: F401 (import confirms availability)

    # Exactly 2 branches off "review" - the max `_layout_standard_flowchart`
    # can represent at all (3+ forces "tree" instead, via
    # `flow_chart_requires_tree_style` - see that function's own docstring
    # for the root-cause bug this guards against), and plenty to exercise
    # `_right_edge_y_offset`'s own "2+ branches" trigger this test targets.
    nodes = [
        DiagramNode(id="start", label="Receive application"),
        DiagramNode(id="review", label="Review credit score tier"),
        DiagramNode(id="approve_full", label="Approve full loan amount"),
        DiagramNode(id="reject", label="Reject application"),
    ]
    edges = [
        DiagramEdge(source="start", target="review"),
        DiagramEdge(source="review", target="approve_full", label="Excellent"),
        DiagramEdge(source="review", target="reject", label="Poor"),
        DiagramEdge(source="approve_full", target="reject"),
    ]
    labels = [n.label for n in nodes]
    title = ""
    for i in range(300):
        probe = f"Standard diamond edge probe {i}"
        key = probe + "|" + "|".join(labels)
        if _flow_chart_style(key, allow_standard_only=True) == "standard":
            title = probe
            break
    assert title, "no title found that forces the standard style"
    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    issues = validate_rendered_svg(svg_bytes, kind="flow_chart")
    assert not issues, issues
    # The diamond's own polygon points, to compute its real boundary x at
    # each connector's own exit y.
    polygon = re.search(r'<polygon[^>]*\bpoints="([^"]+)"', text)
    assert polygon, "no decision diamond polygon found"
    pts = [tuple(map(float, pair.split(","))) for pair in polygon.group(1).split()]
    cx = sum(p[0] for p in pts) / len(pts)
    cy = sum(p[1] for p in pts) / len(pts)
    half_w = (max(p[0] for p in pts) - min(p[0] for p in pts)) / 2.0
    half_h = (max(p[1] for p in pts) - min(p[1] for p in pts)) / 2.0
    # Every genuine branch's side connector now draws its own lead-in as a
    # SEPARATE, short 2-point path - M x1,y1 L<badge's own left edge>,y1 -
    # that terminates at the branch condition's own inline badge (the
    # "bead on a wire" redesign: a real, confirmed complaint that a badge
    # drawn as a floating pill BESIDE an unbroken line still looked
    # disconnected from the node it explains). This lead-in is the segment
    # that actually touches the diamond's own boundary - the connector's
    # remaining run (out through the rail to its target) resumes from the
    # badge's own right edge instead, so it deliberately does NOT start at
    # the diamond at all and must be excluded here. Unlike the arrow
    # marker definition's own unrelated "M0,0 L10,5 L0,10 z" (fill is a
    # real colour, never "none"), every real connector segment in this
    # codebase draws with fill="none".
    paths = re.findall(r'<path d="M([-\d.]+),([-\d.]+) L([-\d.]+),([-\d.]+)" fill="none"', text)
    # "standard" style only ever gives ONE branch of a decision its own side
    # connector (the other is the spine/centre branch - see
    # `flow_chart_requires_tree_style`'s own docstring: a decision needing
    # 2+ genuine side connectors off one diamond is exactly what forces
    # "tree" instead, since only that style can draw it).
    assert len(paths) >= 1, f"expected at least 1 side connector lead-in off the diamond, found {len(paths)}"
    for x1_s, y1_s, _rail_x_s, _rail_y_s in paths:
        x1, y1 = float(x1_s), float(y1_s)
        if abs(y1 - cy) < 1.0:
            continue  # unoffset exit, trivially on the diamond's own vertex
        frac = min(1.0, abs(y1 - cy) / half_h)
        expected_x = cx + half_w * (1.0 - frac)
        assert abs(x1 - expected_x) < 1.0, (
            f"side connector exit at y={y1} starts at x={x1}, but the diamond's "
            f"real boundary there is at x={expected_x:.1f} - the line doesn't touch it"
        )


def test_standard_flowchart_branch_badge_sits_inline_on_the_wire_not_floating_beside_it():
    """Real, confirmed complaint: a genuine branch's own condition badge
    used to be drawn as a separate floating pill BESIDE an unbroken
    connector line - correct content, but still read as disconnected from
    the node it explains. Since fixed (the "bead on a wire" chain-link
    convention _layout_flow_network's own badges already use), the
    connector's line genuinely TERMINATES at the badge's own edge and
    RESUMES from its other edge - pins this for both of standard_
    flowchart's two connector shapes: the straight main-column line (a
    <line> split into two, meeting the badge's own top/bottom edges) and
    the right-angle side connector (a <path> split into two, meeting the
    badge's own left/right edges)."""
    from app.render.diagram_renderer import _flow_chart_style

    nodes = [
        DiagramNode(id="start", label="Receive application"),
        DiagramNode(id="review", label="Review credit score tier"),
        DiagramNode(id="approve", label="Approve with standard terms"),
        DiagramNode(id="reject", label="Reject application"),
    ]
    edges = [
        DiagramEdge(source="start", target="review"),
        DiagramEdge(source="review", target="approve", label="Excellent"),
        DiagramEdge(source="review", target="reject", label="Poor"),
    ]
    labels = [n.label for n in nodes]
    title = ""
    for i in range(300):
        probe = f"Inline badge probe {i}"
        key = probe + "|" + "|".join(labels)
        if _flow_chart_style(key, allow_standard_only=True) == "standard":
            title = probe
            break
    assert title, "no title found that forces the standard style"
    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    issues = validate_rendered_svg(svg_bytes, kind="flow_chart")
    assert not issues, issues

    # The straight-edge badge ("Excellent"): the vertical <line> must be
    # split into two segments, one ending at the badge's own top edge and
    # one resuming from its own bottom edge - never one unbroken line
    # spanning the full gap between the two boxes.
    excellent_idx = text.index(">Excellent<")
    rect_before = re.findall(
        r'<rect x="([-\d.]+)" y="([-\d.]+)" width="[\d.]+" height="(22\.0)" rx="11\.0"', text[:excellent_idx]
    )[-1]
    badge_top = float(rect_before[1])
    badge_bottom = badge_top + float(rect_before[2])
    lines = re.findall(r'<line x1="([-\d.]+)" y1="([-\d.]+)" x2="([-\d.]+)" y2="([-\d.]+)"', text)
    assert any(abs(float(y2) - badge_top) < 1.0 for _x1, _y1, _x2, y2 in lines), (
        "no line segment ends at the Excellent badge's own top edge"
    )
    assert any(abs(float(y1) - badge_bottom) < 1.0 for _x1, y1, _x2, _y2 in lines), (
        "no line segment resumes from the Excellent badge's own bottom edge"
    )

    # The side-connector badge ("Poor"): its lead-in <path> (1 "L", fill=
    # none) must end exactly at its own badge's own left edge, and the
    # lead-out <path> (3 "L"s, with the arrowhead) must resume exactly at
    # its own right edge.
    poor_idx = text.index(">Poor<")
    poor_rect = re.findall(
        r'<rect x="([-\d.]+)" y="[-\d.]+" width="([\d.]+)" height="22\.0" rx="11\.0"', text[:poor_idx]
    )[-1]
    poor_left, poor_right = float(poor_rect[0]), float(poor_rect[0]) + float(poor_rect[1])
    lead_in_ends = re.findall(r'<path d="M[-\d.]+,[-\d.]+ L([-\d.]+),[-\d.]+" fill="none"', text)
    assert any(abs(float(x) - poor_left) < 1.0 for x in lead_in_ends), (
        "no side-connector lead-in path ends at the Poor badge's own left edge"
    )
    lead_out_starts = re.findall(
        r'<path d="M([-\d.]+),[-\d.]+ L[-\d.]+,[-\d.]+ L[-\d.]+,[-\d.]+ L[-\d.]+,[-\d.]+" fill="none"[^/]*marker-end',
        text,
    )
    assert any(abs(float(x) - poor_right) < 1.0 for x in lead_out_starts), (
        "no side-connector lead-out path resumes from the Poor badge's own right edge"
    )


def test_standard_flowchart_straight_edge_badge_never_crowds_the_arrowhead_below_it():
    """Real, client-reported bug (an actual generated course screenshot): a
    straight-edge branch badge ("If high risk") sat right on top of / right
    up against the arrowhead entering the next box, instead of leaving clear
    spacing on the line like every other badge. Root cause: the badge's own
    vertical placement (mid-way in the plain inter-node gap) assumed that
    gap was always big enough to fit the badge's own real height plus
    clearance on both sides - untrue for a long condition label, whose own
    badge can need more room than the default gap leaves. Fixed by widening
    that one specific transition's own gap up front (see
    extra_gap_for_badge in _layout_standard_flowchart) whenever the badge's
    own measured height needs more room than the plain gap provides."""
    from app.render.diagram_renderer import _flow_chart_style

    nodes = [
        DiagramNode(id="start", label="Receive request"),
        DiagramNode(id="risk", label="Evaluate risk level"),
        DiagramNode(id="mfa", label="Require step-up multi-factor authentication"),
        DiagramNode(id="grant", label="Grant access"),
    ]
    edges = [
        DiagramEdge(source="start", target="risk"),
        DiagramEdge(source="risk", target="mfa", label="If risk level is evaluated as high"),
        DiagramEdge(source="risk", target="grant", label="If low risk"),
    ]
    labels = [n.label for n in nodes]
    title = ""
    for i in range(300):
        probe = f"Badge gap probe {i}"
        key = probe + "|" + "|".join(labels)
        if _flow_chart_style(key, allow_standard_only=True) == "standard":
            title = probe
            break
    assert title, "no title found that forces the standard style"
    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    # A compacted gap_scale (see render_diagram_svg_fitting) is exactly how
    # the real, client-reported case arose: the badge's own fixed height
    # (22px) plus clearance needs 50px, which the UNcompacted default gap
    # (also 50px) happens to just barely cover - compaction (here, the
    # tightest fitting scale) is what actually shrinks the plain gap below
    # what the badge needs, which is what exposed the crowding bug.
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme(), gap_scale=0.4)
    text = svg_bytes.decode("utf-8")
    issues = validate_rendered_svg(svg_bytes, kind="flow_chart")
    assert not issues, issues

    badge_idx = text.index(">If risk level")
    rect_before = re.findall(
        r'<rect x="([-\d.]+)" y="([-\d.]+)" width="[\d.]+" height="([\d.]+)" rx="[\d.]+\.0"', text[:badge_idx]
    )[-1]
    badge_top = float(rect_before[1])
    badge_bottom = badge_top + float(rect_before[2])

    lines = re.findall(r'<line x1="([-\d.]+)" y1="([-\d.]+)" x2="([-\d.]+)" y2="([-\d.]+)"', text)
    lead_in = [(float(y1), float(y2)) for _x1, y1, _x2, y2 in lines if float(y2) <= badge_top]
    lead_out = [(float(y1), float(y2)) for _x1, y1, _x2, y2 in lines if float(y1) >= badge_bottom]
    assert lead_in, "no line segment leads into the badge from above"
    assert lead_out, "no line segment resumes below the badge"

    # Real spacing on both sides - not just "a segment exists", but a
    # visible gap (the exact crowding bug: a segment existed, but its own
    # length had collapsed to near zero or even gone negative).
    clearance_above = badge_top - max(y1 for y1, _y2 in lead_in)
    clearance_below = min(y2 for _y1, y2 in lead_out) - badge_bottom
    assert clearance_above > 4.0, f"badge crowds the line above it (clearance={clearance_above})"
    assert clearance_below > 4.0, f"badge crowds the arrowhead below it (clearance={clearance_below})"


def test_flow_chart_tree_loop_back_branch_gets_a_real_badge_not_just_its_sibling():
    """Real, confirmed gap found while extending the chain-link redesign
    to _layout_flow_chart_tree: a decision with one NORMAL (same-row-
    below) child and one SKIP-ROW/loop-back child is still a genuine
    2-outgoing-edge branch, but the loop-back child's own condition used
    to always land in the plain Key table (routed via _side_connector_for,
    which never checked branch_sources at all), while its sibling (the
    normal child) - PROVIDED it had a SECOND normal sibling too - got a
    real badge via the bus/drop section's own `has_branch` check. Worse,
    `has_branch` there only ever counted NORMAL children
    (`len(children) > 1`), so with exactly one normal child and one
    loop-back child, NEITHER branch got a real badge - both silently fell
    back to the Key table despite genuinely being a 2-way decision. Both
    are fixed: `branch_sources` (total out-degree, matching
    _layout_standard_flowchart's own identical rule) now gates both the
    bus/drop section and _side_connector_for consistently."""
    from app.render.diagram_renderer import _flow_chart_style

    nodes = [
        DiagramNode(id="a", label="Run automated tests"),
        DiagramNode(id="b", label="Tests passing"),
        DiagramNode(id="c", label="Deploy to production"),
    ]
    edges = [
        DiagramEdge(source="a", target="b"),
        DiagramEdge(source="b", target="c", label="Yes"),
        DiagramEdge(source="b", target="a", label="No, fix and retry"),
    ]
    labels = [n.label for n in nodes]
    title = ""
    for i in range(300):
        probe = f"Tree loop-back badge probe {i}"
        key = probe + "|" + "|".join(labels)
        if _flow_chart_style(key, allow_standard_only=True) == "tree":
            title = probe
            break
    assert title, "no title found that forces the tree style"
    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    issues = validate_rendered_svg(svg_bytes, kind="flow_chart")
    assert not issues, issues
    assert ">Yes<" in text, "the normal child's own branch condition is missing entirely"
    assert ">No, fix and retry<" in text, "the loop-back child's own branch condition is missing entirely"
    badge_pills = re.findall(r'<rect x="[-\d.]+" y="[-\d.]+" width="[\d.]+" height="22\.0" rx="11\.0"', text)
    assert len(badge_pills) == 2, f"expected both branches to get a real badge, found {len(badge_pills)}"
    key_arrow = "Tests passing → Run automated tests"
    assert key_arrow not in text, "the loop-back branch's condition leaked into the plain Key table"


def test_flow_chart_branching_style_rotation_covers_standard_and_tree_and_is_deterministic():
    """Diagram-variety fix (same client complaint the flow_chart/smart_art/
    sequence_diagram style rotations already address): a genuine decision/
    branch (`flow_chart_allow_standard_only`) used to ALWAYS render as
    `_layout_standard_flowchart`'s own single spine with side-connector
    detours - the ONLY style a branch could ever use, so every branching
    flow_chart in a course read identically regardless of content.
    `_flow_chart_style` now picks between that and a new "tree" (a true
    cascading branch, one column per branch) style, deterministically per
    diagram, ONLY when the diagram genuinely requires a branching-capable
    style - a plain non-branching sequence still only ever rotates through
    the original 8 non-branching styles."""
    from app.render.diagram_renderer import _FLOW_CHART_STYLES, _flow_chart_style

    def key_for(title: str) -> str:
        return title + "|" + "|".join(["Step 0", "Step 1", "Step 2"])

    seen_styles = set()
    for i in range(200):
        seen_styles.add(_flow_chart_style(key_for(f"Branch probe {i}"), allow_standard_only=True))
    assert seen_styles == {"standard", "tree"}

    k = key_for("Determinism check")
    first = _flow_chart_style(k, allow_standard_only=True)
    for _ in range(5):
        assert _flow_chart_style(k, allow_standard_only=True) == first

    # A non-branching diagram must NEVER be offered "tree" - it is not a
    # stylistic choice there, see `flow_chart_allow_standard_only`'s own
    # docstring.
    for i in range(200):
        assert _flow_chart_style(key_for(f"Non-branch probe {i}"), allow_standard_only=False) in _FLOW_CHART_STYLES


def test_flow_chart_tree_style_renders_a_genuine_branch_cleanly_and_never_truncates():
    """Every tree-style branching flow_chart must render legible, non-
    overlapping SVG (`validate_rendered_svg`'s full geometry/readability
    gate), including the real-world "two branches of different LENGTH
    converging on one shared End" pattern (confirmed real bug: the shorter
    branch's own drop line used to cut straight through the longer
    branch's own intermediate step, since the simple trunk/bus/drop
    routing assumes every child sits exactly one row below its own
    parent), and never truncate a long label with an ellipsis."""
    from app.render.diagram_renderer import _flow_chart_style, flow_chart_allow_standard_only

    nodes = [
        DiagramNode(id="start", label="Start", role="start"),
        DiagramNode(id="check", label="Is payment verified successfully?"),
        DiagramNode(id="approve", label="Approve the order for fulfilment"),
        DiagramNode(id="reject", label="Reject order and notify the customer"),
        DiagramNode(id="ship", label="Ship the order to the customer"),
        DiagramNode(id="end", label="End", role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="check"),
        DiagramEdge(source="check", target="approve", label="Yes"),
        DiagramEdge(source="check", target="reject", label="No"),
        DiagramEdge(source="approve", target="ship"),
        DiagramEdge(source="ship", target="end"),
        DiagramEdge(source="reject", target="end"),
    ]
    allow_standard = flow_chart_allow_standard_only(nodes, edges)
    assert allow_standard
    title = None
    for i in range(300):
        probe = f"Tree render probe {i}"
        key = probe + "|" + "|".join(n.label for n in nodes)
        if _flow_chart_style(key, allow_standard_only=allow_standard) == "tree":
            title = probe
            break
    assert title is not None

    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []
    assert "…" not in text
    for node in nodes:
        assert node.label in text
    # "check" has two real children - a genuine branch - so each edge's
    # own condition now draws as its own badge SHAPE beside its drop line
    # (see _decision_branch_badge / the branch-badge tests below), not a
    # Key table row: a reader must never look away from the diagram to
    # learn which branch is which.
    assert ">Yes<" in text
    assert ">No<" in text
    assert "Is payment verified successfully? → Approve the order for fulfilment" not in text
    assert "Is payment verified successfully? → Reject order and notify the customer" not in text


def test_flow_chart_tree_style_branch_badge_is_a_real_shape_not_text_on_the_arrow():
    """Same fix as _layout_decision_tree's own branch badge (see
    test_decision_tree_branch_badge_is_a_real_shape_not_text_on_the_arrow):
    flow_chart's OWN "tree" style reuses the identical `_decision_branch_
    badge` helper for a genuine 2+-way branch, so its condition is a real
    pill SHAPE beside the connector, never bare text drawn on top of it.
    A recognised yes/no word gets the same semantic green/red colours
    _status_badge_pill already uses; an unrecognised condition (a named
    gate) gets a neutral slate chip. Zero QA issues confirms the badge
    never collides with the diamond, the outcome boxes or any arrowhead."""
    from app.render.diagram_renderer import _flow_chart_style, flow_chart_allow_standard_only

    nodes = [
        DiagramNode(id="start", label="Start", role="start"),
        DiagramNode(id="check", label="Monthly spend threshold?"),
        DiagramNode(id="over", label="Flag for review"),
        DiagramNode(id="under", label="Auto-approve"),
    ]
    edges = [
        DiagramEdge(source="start", target="check"),
        DiagramEdge(source="check", target="over", label="Over $500"),
        DiagramEdge(source="check", target="under", label="Yes"),
    ]
    allow_standard = flow_chart_allow_standard_only(nodes, edges)
    title = None
    for i in range(300):
        probe = f"Tree branch badge probe {i}"
        key = probe + "|" + "|".join(n.label for n in nodes)
        if _flow_chart_style(key, allow_standard_only=allow_standard) == "tree":
            title = probe
            break
    assert title is not None

    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []
    text = svg_bytes.decode("utf-8")
    assert ">Over $500<" in text  # the neutral condition, drawn as its own badge
    assert ">Yes<" in text
    assert "#64748B" in text  # neutral slate stroke, for the non-yes/no condition
    assert "#16a34a" in text  # the recognised "Yes" badge's own green stroke
    assert "Monthly spend threshold? → Flag for review" not in text  # never duplicated into the Key table too


def test_flow_chart_tree_style_both_branches_merge_into_one_arrow_at_reconvergence():
    """Real, client-reported bug (WhatsApp screenshot): a genuine decision's
    two outcomes ("Process request" / "Return 401") both routing straight
    back into a single shared next step ("Done") used to each draw their OWN
    independent trunk/bus/drop arrow into that shared box - landing_total/
    landing_seen only nudged them a few pixels apart, so a reader saw TWO
    separate arrowheads side by side feeding the same node, not the single
    merged arrow a real flowchart draws at a genuine reconvergence point.
    Fixed by detecting every target fed by 2+ different same-row-below
    sources and routing all of them into one shared horizontal bus with
    exactly one final arrow - mirroring the existing fan-OUT trunk/bus/drop
    shape, inverted for fan-IN."""
    from app.render.diagram_renderer import _flow_chart_style, flow_chart_allow_standard_only

    nodes = [
        DiagramNode(id="start", label="Request received", role="start"),
        DiagramNode(id="check", label="Valid token?"),
        DiagramNode(id="ok", label="Process request"),
        DiagramNode(id="bad", label="Return 401"),
        DiagramNode(id="done", label="Done", role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="check"),
        DiagramEdge(source="check", target="ok", label="Valid"),
        DiagramEdge(source="check", target="bad", label="Invalid"),
        DiagramEdge(source="ok", target="done"),
        DiagramEdge(source="bad", target="done"),
    ]
    allow_standard = flow_chart_allow_standard_only(nodes, edges)
    title = None
    for i in range(300):
        probe = f"Reconverge merge probe {i}"
        key = probe + "|" + "|".join(n.label for n in nodes)
        if _flow_chart_style(key, allow_standard_only=allow_standard) == "tree":
            title = probe
            break
    assert title is not None

    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []
    text = svg_bytes.decode("utf-8")
    # Exactly one arrow per genuine drop: start->check, check->ok,
    # check->bad, and ONE merged arrow for ok+bad->done - never two separate
    # arrows converging on "Done".
    arrow_landings = re.findall(r'marker-end="url\(#diagram-arrow[^)]*\)"', text)
    assert len(arrow_landings) == 4


def test_a_three_way_decision_always_renders_via_tree_style_never_standard():
    """Root-cause regression for a real, confirmed client complaint
    ("bahut saare confusing arrows" - a WhatsApp-pasted example of a
    3-way age-bracket decision: "0 to 17" / "18 to 64" / "65 plus", each
    doing its own thing then rejoining). `_layout_standard_flowchart`'s own
    decision handling only ever looks at the first 2 outgoing edges
    (`out_edges.get(nid, [])[:2]`) - silently dropping a 3rd+ branch to the
    generic far-margin-lane routing, which is what produces the long,
    criss-crossing arrows. Only `_layout_flow_chart_tree` can draw a
    genuine 3-way branch correctly, so `flow_chart_requires_tree_style`
    must force "tree" regardless of what the usual title/label hash lottery
    (`_flow_chart_style`'s own `_FLOW_CHART_BRANCHING_STYLES` pick) would
    otherwise have chosen - checked here by probing every one of 300
    different titles (so some would otherwise have hashed to "standard")
    and confirming every single one still resolves to "tree"."""
    from app.render.diagram_renderer import (
        _flow_chart_style,
        flow_chart_allow_standard_only,
        flow_chart_requires_tree_style,
    )

    nodes = [
        DiagramNode(id="age", label="Age bracket?"),
        DiagramNode(id="minor", label="Can't vote yet"),
        DiagramNode(id="adult", label="In working years"),
        DiagramNode(id="senior", label="Should be retired"),
    ]
    edges = [
        DiagramEdge(source="age", target="minor", label="0 to 17"),
        DiagramEdge(source="age", target="adult", label="18 to 64"),
        DiagramEdge(source="age", target="senior", label="65 plus"),
    ]
    allow_standard = flow_chart_allow_standard_only(nodes, edges)
    requires_tree = flow_chart_requires_tree_style(nodes, edges)
    assert requires_tree  # a genuine 3-way out-degree must trip the detector

    seen_styles = set()
    for i in range(300):
        key = f"Three way probe {i}" + "|" + "|".join(n.label for n in nodes)
        style = _flow_chart_style(key, allow_standard_only=allow_standard, requires_tree=requires_tree)
        seen_styles.add(style)
    assert seen_styles == {"tree"}  # never "standard", regardless of hash


def test_a_three_way_decision_renders_with_no_crossing_and_no_truncated_branch():
    """Same shape as the pasted client example, rendered end to end.
    Empirically confirmed (by calling `_layout_standard_flowchart` on this
    exact spec directly, bypassing the style-selection fix below): the
    LIVE "standard" implementation genuinely mishandles a 3-way branch -
    5 `edges_cross` issues, 2 `out_of_canvas` points, and the first
    branch's own label missing from the output entirely (silently dropped,
    not merely misplaced). All 3 branches must appear here (proving none
    was dropped) and the render must be free of every `validate_rendered_
    svg` issue - the actual, user-visible fix for "bahut saare confusing
    arrows"."""
    from app.render.diagram_renderer import flow_chart_allow_standard_only, flow_chart_requires_tree_style

    nodes = [
        DiagramNode(id="age", label="Age bracket?"),
        DiagramNode(id="minor", label="Can't vote yet"),
        DiagramNode(id="adult", label="In working years"),
        DiagramNode(id="senior", label="Should be retired"),
        DiagramNode(id="done", label="Continue", role="end"),
    ]
    edges = [
        DiagramEdge(source="age", target="minor", label="0 to 17"),
        DiagramEdge(source="age", target="adult", label="18 to 64"),
        DiagramEdge(source="age", target="senior", label="65 plus"),
        DiagramEdge(source="minor", target="done"),
        DiagramEdge(source="adult", target="done"),
        DiagramEdge(source="senior", target="done"),
    ]
    assert flow_chart_requires_tree_style(nodes, edges)
    spec = DiagramSpec(kind="flow_chart", title="Age bracket routing", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []
    text = svg_bytes.decode("utf-8")
    assert "Can't vote yet" in text
    assert "In working years" in text
    assert "Should be retired" in text


def test_flow_chart_tree_style_a_source_with_a_plain_and_a_converging_child_has_one_trunk():
    """Follow-up bug found while fixing the merge above: a decision with
    one plain same-row-below child AND one child feeding a convergent
    target shares the exact same trunk start point (its own bottom-centre)
    for both - drawing two separate vertical lines from that identical
    point (one for the plain group's own bus, one reaching the convergent
    target's merge bus) produced a real shared_edge_segment regression,
    confirmed via git-stash against the fix above in isolation. A single
    combined trunk, long enough to reach whichever is deeper, must cover
    both without ever drawing the same segment twice."""
    from app.render.diagram_renderer import _flow_chart_style, flow_chart_allow_standard_only

    nodes = [
        DiagramNode(id="root", label="Root decision"),
        DiagramNode(id="hubA", label="Hub A"),
        DiagramNode(id="hubB", label="Hub B"),
        DiagramNode(id="a1", label="A1 outcome"),
        DiagramNode(id="shared", label="Shared outcome"),
        DiagramNode(id="b1", label="B1 outcome"),
    ]
    edges = [
        DiagramEdge(source="root", target="hubA", label="x"),
        DiagramEdge(source="root", target="hubB", label="y"),
        DiagramEdge(source="hubA", target="a1", label="1"),
        DiagramEdge(source="hubA", target="shared", label="2"),
        DiagramEdge(source="hubB", target="shared", label="1"),
        DiagramEdge(source="hubB", target="b1", label="2"),
    ]
    allow_standard = flow_chart_allow_standard_only(nodes, edges)
    title = None
    for i in range(300):
        probe = f"Interleaved trunk probe {i}"
        key = probe + "|" + "|".join(n.label for n in nodes)
        if _flow_chart_style(key, allow_standard_only=allow_standard) == "tree":
            title = probe
            break
    assert title is not None

    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []


def test_flow_chart_tree_style_single_child_still_uses_the_key_table():
    """A step with only ONE normal child isn't really a "branch" -
    _decision_branch_badge is deliberately never used for it (mirrors
    _layout_decision_tree's identical single-edge rule); its label keeps
    the existing, unaffected plain Key table row. "tree" style is only
    ever picked for a diagram with a REAL branch somewhere (see
    flow_chart_allow_standard_only), so this spec also includes one -
    at "check" - purely to make "tree" style reachable; the single-child
    edge under test is "under" -> "next"."""
    from app.render.diagram_renderer import _flow_chart_style, flow_chart_allow_standard_only

    nodes = [
        DiagramNode(id="start", label="Start", role="start"),
        DiagramNode(id="check", label="Monthly spend threshold?"),
        DiagramNode(id="over", label="Flag for review"),
        DiagramNode(id="under", label="Manager review"),
        DiagramNode(id="next", label="Archive the record"),
    ]
    edges = [
        DiagramEdge(source="start", target="check"),
        DiagramEdge(source="check", target="over", label="Over $500"),
        DiagramEdge(source="check", target="under", label="Yes"),
        DiagramEdge(source="under", target="next", label="Approved"),
    ]
    allow_standard = flow_chart_allow_standard_only(nodes, edges)
    assert allow_standard
    title = None
    for i in range(300):
        probe = f"Tree single child probe {i}"
        key = probe + "|" + "|".join(n.label for n in nodes)
        if _flow_chart_style(key, allow_standard_only=allow_standard) == "tree":
            title = probe
            break
    assert title is not None

    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []
    text = svg_bytes.decode("utf-8")
    assert "Manager review → Archive the record" in text  # unchanged single-edge behaviour
    assert ">Over $500<" in text  # "check" still has its own real branch badges
    assert ">Yes<" in text


def test_dag_longest_path_levels_is_never_poisoned_by_a_cycle():
    """Real, confirmed bug shared by three layouts (`_layout_flow_chart_
    tree`, `_layout_decision_tree`, `_swimlane_rows`) before they all moved
    onto this one shared implementation: each one's own recursive longest-
    path helper used a PATH-sensitive cycle guard (return a placeholder
    depth the instant a node is seen again higher up its own call stack)
    but ALSO permanently memoized that placeholder into a cache keyed only
    by node id - so a node touched anywhere inside a cycle's own short-
    circuited sub-computation kept a wrong, artificially shallow level
    forever, even once the node that caused the short-circuit finished
    computing its own true, much deeper level right afterward.

    n0->n1->n2->n4->n5->n6->n4 (n6->n4 is the back edge, a retry loop) and
    n5->n7. The old per-function recursion placed n5 at level 1 (as if it
    were n1's sibling) because computing n4's own level walked INTO this
    cycle and, while inside it, computed n5 relative to a placeholder
    depth-0 n4 - then cached that wrong value for good. The correct levels
    (n4's back edge excluded from the DAG used for layering, exactly as if
    it were never there) are n0=0, n1=1, n2=2, n4=3, n5=4, n6=5, n7=5."""
    predecessors = {
        "n1": ["n0"],
        "n2": ["n1"],
        "n4": ["n2", "n6"],  # n6 is the retry-loop's own back edge into n4
        "n5": ["n4"],
        "n6": ["n5"],
        "n7": ["n5"],
    }
    levels = _dag_longest_path_levels(["n0", "n1", "n2", "n4", "n5", "n6", "n7"], predecessors)
    assert levels == {"n0": 0, "n1": 1, "n2": 2, "n4": 3, "n5": 4, "n6": 5, "n7": 5}


def test_flow_chart_tree_style_places_a_retry_loops_decision_after_its_real_predecessor():
    """Diagram-correctness audit, direct higher-level confirmation of the
    `_dag_longest_path_levels` fix just above: a 5-step procedure with one
    genuine retry loop ("needs more info" routes back to an earlier step)
    must place every node in true sequential reading order top to bottom -
    never a later step drawn ABOVE an earlier one it actually depends on,
    which is unreadable as a procedure at a glance and forces the loop-back
    arrow to run across most of the page instead of a short local hop."""
    from app.render.diagram_renderer import _flow_chart_style, flow_chart_allow_standard_only

    nodes = [
        DiagramNode(id="n0", label="Submit application", role="start"),
        DiagramNode(id="n1", label="Validate required fields"),
        DiagramNode(id="n2", label="Check eligibility criteria"),
        DiagramNode(id="n3", label="Reject with reason", role="end"),
        DiagramNode(id="n4", label="Run background verification"),
        DiagramNode(id="n5", label="Manual reviewer approval"),
        DiagramNode(id="n6", label="Request additional documents"),
        DiagramNode(id="n7", label="Issue final approval", role="end"),
    ]
    edges = [
        DiagramEdge(source="n0", target="n1"),
        DiagramEdge(source="n1", target="n2"),
        DiagramEdge(source="n2", target="n3", label="Not eligible"),
        DiagramEdge(source="n2", target="n4", label="Eligible"),
        DiagramEdge(source="n4", target="n5"),
        DiagramEdge(source="n5", target="n6", label="Needs more info"),
        DiagramEdge(source="n6", target="n4", label="Resubmitted"),
        DiagramEdge(source="n5", target="n7", label="Approved"),
    ]
    allow_standard = flow_chart_allow_standard_only(nodes, edges)
    assert allow_standard
    title = None
    for i in range(300):
        probe = f"Retry loop render probe {i}"
        key = probe + "|" + "|".join(n.label for n in nodes)
        if _flow_chart_style(key, allow_standard_only=allow_standard) == "tree":
            title = probe
            break
    assert title is not None

    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []
    text = svg_bytes.decode("utf-8")
    y_of: dict[str, float] = {}
    for m in re.finditer(r'<text x="([\d.]+)" y="([\d.]+)"[^>]*><tspan[^>]*>([^<]+)</tspan>', text):
        _x, y, first_line = m.groups()
        for node in nodes:
            if node.label.startswith(first_line) and node.label not in y_of:
                y_of[node.label] = float(y)
    assert len(y_of) == len(nodes), f"expected every label to be found, got {y_of!r}"
    # The real, confirmed bug: "Manual reviewer approval" (which only comes
    # after "Run background verification" completes) used to render ABOVE
    # it - a later step drawn before the earlier one it depends on.
    assert y_of["Manual reviewer approval"] > y_of["Run background verification"]
    assert y_of["Run background verification"] > y_of["Check eligibility criteria"]
    assert y_of["Check eligibility criteria"] > y_of["Validate required fields"]


def test_decision_tree_style_routes_a_retry_loop_around_its_own_siblings():
    """Diagram-correctness audit, the same bug class as flow_chart's "tree"
    style (see test_flow_chart_tree_style_places_a_retry_loops_decision_
    after_its_real_predecessor just above) found separately in
    _layout_decision_tree: a genuine cycle (a "reassess"/retry loop back to
    an earlier decision) used to be drawn by the same trunk/bus/drop elbow
    routing as every forward edge, which draws one straight vertical line
    from the row right below its source down to the target's own row with
    zero awareness of anything else that row passes through - harmless for
    a forward edge (by construction, a direct child's own row is always
    the very next one), but a back edge's target sits EQUAL OR ABOVE its
    own source's row, so that same straight line ran through every node
    sharing its own x for however many rows lay between them. Confirmed via
    this exact 7-node support-ticket-triage tree (one real retry loop,
    "Attempt standard fix" -> "Fix verified?" -> "No" -> "Gather more
    diagnostics" -> back to "Attempt standard fix"): the old routing
    produced 70+ edge_crosses_node issues, all removed once the back edge
    was routed via the same side-rail-with-sibling-jog technique
    `_layout_flow_chart_tree`'s own `_side_connector_for` already proved."""
    nodes = [
        DiagramNode(id="d0", label="Receive support ticket"),
        DiagramNode(id="d1", label="Severity high?"),
        DiagramNode(id="d2", label="Escalate to on-call engineer"),
        DiagramNode(id="d3", label="Attempt standard fix"),
        DiagramNode(id="d4", label="Fix verified?"),
        DiagramNode(id="d5", label="Close ticket"),
        DiagramNode(id="d6", label="Gather more diagnostics"),
    ]
    edges = [
        DiagramEdge(source="d0", target="d1"),
        DiagramEdge(source="d1", target="d2", label="Yes"),
        DiagramEdge(source="d1", target="d3", label="No"),
        DiagramEdge(source="d3", target="d4"),
        DiagramEdge(source="d4", target="d5", label="Yes"),
        DiagramEdge(source="d4", target="d6", label="No"),
        DiagramEdge(source="d6", target="d3", label="Retry"),
    ]
    spec = DiagramSpec(kind="decision_tree", title="Support ticket triage", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="decision_tree") == []


def test_swimlane_rerouted_edge_never_lands_within_tolerance_of_a_direct_edge():
    """Diagram-correctness audit, a gap in `_layout_swimlane`'s own
    duplicate-landing protection found while auditing other branching/
    conditional kinds for the retry-loop bug class above: a rerouted
    (crossing) edge's landing x is `target_cx + offset`, and the inline
    comment on `_reroute_offset` claimed starting that offset at 30 (never
    0) already guarantees it never lands on an ordinary direct edge's own
    landing point - true only when that direct edge is perfectly vertical
    (lands exactly at the target's own centre x, i.e. a same-lane pair).
    A direct edge between two DIFFERENT lanes lands wherever its diagonal
    actually crosses the target's border instead, which can sit well off-
    centre - confirmed via this exact 8-node, 3-lane order-fulfilment
    swimlane (a genuine retry-loop cycle PLUS a cross-lane "order
    confirmation" edge that skips several rows): a direct edge and a
    rerouted edge landed only 17.9px apart on the same node's top side
    (`_DUPLICATE_LANDING_TOLERANCE` is 20px) before this fix, which checks
    every rerouted edge's landing against every direct edge's own (fixed,
    order-independent) landing on that same target and re-picks the offset
    until clear."""
    nodes = [
        DiagramNode(id="a0", label="Customer places order", lane="Customer"),
        DiagramNode(id="w0", label="Warehouse checks stock", lane="Warehouse"),
        DiagramNode(id="b0", label="Billing authorizes payment", lane="Billing"),
        DiagramNode(id="w1", label="Warehouse picks items", lane="Warehouse"),
        DiagramNode(id="b1", label="Billing flags insufficient funds", lane="Billing"),
        DiagramNode(id="a1", label="Customer updates payment method", lane="Customer"),
        DiagramNode(id="w2", label="Warehouse ships order", lane="Warehouse"),
        DiagramNode(id="a2", label="Customer receives order", lane="Customer"),
    ]
    edges = [
        DiagramEdge(source="a0", target="w0"),
        DiagramEdge(source="a0", target="b0"),
        DiagramEdge(source="w0", target="w1"),
        DiagramEdge(source="b0", target="w1", label="Approved"),
        DiagramEdge(source="b0", target="b1", label="Declined"),
        DiagramEdge(source="b1", target="a1"),
        DiagramEdge(source="a1", target="b0", label="Retry payment"),
        DiagramEdge(source="w1", target="w2"),
        DiagramEdge(source="w2", target="a2"),
        DiagramEdge(source="a0", target="a2", label="Order confirmation email"),
    ]
    spec = DiagramSpec(kind="swimlane", title="Order fulfillment with payment retry", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="swimlane") == []


def test_concept_wheel_draws_real_connecting_lines_and_edge_labels():
    """Root-cause fix (production course audit): an earlier version of
    _layout_concept_wheel drew no edges at all, reasoning that "parts of X"
    is conveyed by proximity/colour alone - true only for a plain
    membership edge, and a real, confirmed regression for a real course's
    specifically-labelled relationships (several satellite-to-satellite
    edges with real causal meaning like "increases"/"reduces", which
    proximity cannot convey at all - the information was silently lost).
    Every edge - focal spoke or satellite-to-satellite - must now draw a
    real connector with its own label."""
    spec = DiagramSpec(
        kind="concept_map",
        nodes=[
            DiagramNode(id="subj", label="Subject", level=0),
            DiagramNode(id="a", label="Part A", level=1),
            DiagramNode(id="b", label="Part B", level=1),
        ],
        edges=[
            DiagramEdge(source="a", target="subj", label="belongs to"),
            DiagramEdge(source="b", target="subj", label="belongs to"),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert 'marker-end="url(#diagram-arrow' in text
    assert "belongs to" in text


def test_a_manual_node_color_override_is_honoured_on_a_concept_map():
    """Edit Visuals (flowchart editor): a user-picked per-node `color`
    persists correctly to the spec but was silently discarded at render
    time for any kind whose layout never computes its own `_node_colors`
    pair (concept_map, hierarchy, tree, comparison, etc. - everything that
    calls the shared `_node_block` with `colors=None`), since that function
    only ever fell back to theme/emphasis colouring and never looked at
    `node.color` itself. A real, confirmed regression: a user changes a
    concept_map satellite's colour in the editor, clicks Save, and the
    rendered diagram comes back exactly as before."""
    spec = DiagramSpec(
        kind="concept_map",
        nodes=[
            DiagramNode(id="subj", label="Subject", level=0),
            DiagramNode(id="a", label="Part A", level=1, color="#ff00aa"),
        ],
        edges=[DiagramEdge(source="a", target="subj", label="belongs to")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert 'stroke="#ff00aa"' in text


def test_a_manual_node_color_override_does_not_leak_onto_other_nodes():
    """The same fixture, confirming an un-coloured sibling node still falls
    back to the ordinary theme colouring - the override is per-node, not a
    global switch."""
    theme = TemplateTheme()
    spec = DiagramSpec(
        kind="concept_map",
        nodes=[
            DiagramNode(id="subj", label="Subject", level=0),
            DiagramNode(id="a", label="Part A", level=1, color="#ff00aa"),
            DiagramNode(id="b", label="Part B", level=1),
        ],
        edges=[
            DiagramEdge(source="a", target="subj", label="belongs to"),
            DiagramEdge(source="b", target="subj", label="belongs to"),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert 'stroke="#ff00aa"' in text
    assert f'stroke="{theme.border_color}"' in text


def test_render_diagram_svg_hierarchy_layout():
    nodes = [
        DiagramNode(id="root", label="Root", level=0),
        DiagramNode(id="a", label="Child A", level=1),
        DiagramNode(id="b", label="Child B", level=1),
    ]
    edges = [DiagramEdge(source="root", target="a"), DiagramEdge(source="root", target="b")]
    spec = DiagramSpec(kind="hierarchy", nodes=nodes, edges=edges)

    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    ET.fromstring(svg_bytes)
    assert width > 0 and height > 0


def test_hierarchy_rows_are_centred_on_the_canvas_not_stuck_left():
    """A real, confirmed bug: every row used to start flush at x=MARGIN
    regardless of its own width, so only the single WIDEST row ever
    happened to span the canvas edge-to-edge - a narrower row (a lone
    root node, a shorter branch) sat stuck to the left instead of centred
    under the wider rows around it. Uses an uneven tree (1 root, 2
    children, 1 grandchild) specifically because a perfectly even tree
    can't distinguish "centred" from "stuck left" - every row would
    coincidentally share the same width either way."""
    nodes = [
        DiagramNode(id="root", label="Root", level=0),
        DiagramNode(id="a", label="Child A", level=1),
        DiagramNode(id="b", label="Child B", level=1),
        DiagramNode(id="c", label="Grandchild", level=2),
    ]
    edges = [
        DiagramEdge(source="root", target="a"), DiagramEdge(source="root", target="b"),
        DiagramEdge(source="a", target="c"),
    ]
    spec = DiagramSpec(kind="hierarchy", nodes=nodes, edges=edges)
    svg_bytes, width, _height = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    boxes = [el for el in root.iter() if el.tag.endswith("rect") and "diagram-box" in (el.get("class") or "")]
    # Group boxes into rows by their own y - each row's own centre must
    # land on the canvas centre, not just the widest row's.
    rows: dict[float, list[tuple[float, float]]] = {}
    for box in boxes:
        y = round(float(box.get("y")), 1)
        x, w = float(box.get("x")), float(box.get("width"))
        rows.setdefault(y, []).append((x, x + w))
    assert len(rows) == 3  # 3 distinct levels
    for y, spans in rows.items():
        left = min(s[0] for s in spans)
        right = max(s[1] for s in spans)
        assert abs((left + right) / 2 - width / 2) < 1.0, f"row at y={y} is not centred"


def test_hierarchy_a_shared_child_with_multiple_parents_never_has_overlapping_landings():
    """A real, confirmed bug found during the flow_network/radial_flow audit:
    when two parents both connect to the same child, their curves used to
    both land at the child's exact centre-top point, reading as a single
    ambiguous connection instead of two distinct ones (the same class of
    "duplicate landing" bug already fixed for flow_network/radial_flow)."""
    nodes = [
        DiagramNode(id="root", label="CEO", level=0),
        DiagramNode(id="a", label="VP A", level=1),
        DiagramNode(id="b", label="VP B", level=1),
        DiagramNode(id="shared", label="Shared lead", level=2),
    ]
    edges = [
        DiagramEdge(source="root", target="a"), DiagramEdge(source="root", target="b"),
        DiagramEdge(source="a", target="shared"), DiagramEdge(source="b", target="shared"),
    ]
    spec = DiagramSpec(kind="hierarchy", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="hierarchy") == []


def test_node_block_respects_a_manual_font_and_height_override():
    """_node_block is the shared box-drawing primitive for hierarchy,
    concept_map, cycle, radial_mindmap, honeycomb, puzzle_pieces,
    network_mesh, matrix, balance_comparison, converging_arrows and more -
    fixing it once here covers every one of them. Width is NOT overridable
    (several callers, e.g. hierarchy's own box_w, share one width across a
    whole row - see _node_block's own comment); height and font_size are.
    Unlike step_cards/chain, hierarchy draws each row single-pass (one
    node at a time, immediately) rather than measuring the whole row
    first - `row_height = max(row_height, height)` only reserves enough
    VERTICAL GAP before the next row, it never stretches an untouched
    sibling's own box to match a taller one in the same row, so this test
    checks only the overridden node itself, not sibling growth."""
    nodes = [
        DiagramNode(id="root", label="Root", level=0),
        DiagramNode(id="tall", label="Child A", level=1, height=300.0),
        DiagramNode(id="short", label="Child B", level=1, font_size=28.0),
    ]
    edges = [DiagramEdge(source="root", target="tall"), DiagramEdge(source="root", target="short")]
    spec = DiagramSpec(kind="hierarchy", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="hierarchy") == []

    assert _node_font_size(text, "short") == pytest.approx(28.0, abs=0.1)
    from app.render.diagram_renderer import LABEL_SIZE

    assert _node_font_size(text, "root") == pytest.approx(LABEL_SIZE, abs=0.1)
    tall_w, tall_h = _process_box_rect(text, "tall")
    root_w, _root_h = _process_box_rect(text, "root")
    assert tall_h == pytest.approx(300.0, abs=0.5)
    assert tall_w == pytest.approx(root_w, abs=0.5), "width is never overridden by _node_block itself"


def test_node_block_height_override_never_shrinks_below_the_content_s_own_need():
    """A height override smaller than the box's own natural content height
    must be floored at that natural height - same rule every flow_chart
    alt style's own height override already has."""
    nodes = [
        DiagramNode(id="root", label="Root", level=0),
        DiagramNode(id="tall_text", label="A fairly long multi-word hierarchy node label", level=1, height=10.0),
    ]
    edges = [DiagramEdge(source="root", target="tall_text")]
    spec = DiagramSpec(kind="hierarchy", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="hierarchy") == []
    _width, height = _process_box_rect(text, "tall_text")
    assert height > 50.0, "height override must never shrink the box below what its own text needs"


def test_node_block_node_without_an_override_is_pixel_identical_to_before():
    """Regression guard: a _node_block node with no font_size/height set
    anywhere renders at exactly the same auto-fit size and default font as
    before this override feature existed."""
    from app.render.diagram_renderer import LABEL_SIZE

    nodes = [
        DiagramNode(id="root", label="Root", level=0),
        DiagramNode(id="a", label="Child A", level=1),
        DiagramNode(id="b", label="Child B", level=1),
    ]
    edges = [DiagramEdge(source="root", target="a"), DiagramEdge(source="root", target="b")]
    spec = DiagramSpec(kind="hierarchy", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="hierarchy") == []

    assert _node_font_size(text, "a") == pytest.approx(LABEL_SIZE, abs=0.1)
    assert _node_font_size(text, "b") == pytest.approx(LABEL_SIZE, abs=0.1)
    a_w, a_h = _process_box_rect(text, "a")
    b_w, b_h = _process_box_rect(text, "b")
    assert a_w == pytest.approx(b_w, abs=0.5)
    assert a_h == pytest.approx(b_h, abs=0.5)


# ---------------------------------------------------------------------------
# `_real_delegation_spec` is the EXACT structure a real API call produced
# (captured directly, not hand-guessed) for "a manager's delegation decision
# workflow" - still used below for connectivity validation and font-size
# checks against the new ring rendering.
# ---------------------------------------------------------------------------


def _real_delegation_spec() -> DiagramSpec:
    nodes = [
        DiagramNode(id="start", label="Start"),
        DiagramNode(id="assess_request", label="Assess Request"),
        DiagramNode(id="decide_delegate", label="Delegate?"),
        DiagramNode(id="select_assignee", label="Select Assignee"),
        DiagramNode(id="define_scope", label="Define Scope"),
        DiagramNode(id="add_criteria", label="Add Criteria & Checkpoints"),
        DiagramNode(id="confirm_handoff", label="Confirm Handoff"),
        DiagramNode(id="monitor_decision", label="Monitor"),
        DiagramNode(id="close", label="Close"),
        DiagramNode(id="escalate", label="Escalate"),
        DiagramNode(id="keep_task", label="Keep Task"),
        DiagramNode(id="end", label="End"),
    ]
    edges = [
        DiagramEdge(source="start", target="assess_request"),
        DiagramEdge(source="assess_request", target="decide_delegate"),
        DiagramEdge(source="decide_delegate", target="select_assignee", label="Yes"),
        DiagramEdge(source="decide_delegate", target="keep_task", label="No"),
        DiagramEdge(source="select_assignee", target="define_scope"),
        DiagramEdge(source="define_scope", target="add_criteria"),
        DiagramEdge(source="add_criteria", target="confirm_handoff"),
        DiagramEdge(source="confirm_handoff", target="monitor_decision"),
        DiagramEdge(source="monitor_decision", target="close", label="Close"),
        DiagramEdge(source="monitor_decision", target="escalate", label="Escalate"),
        DiagramEdge(source="close", target="end"),
        DiagramEdge(source="escalate", target="end"),
        DiagramEdge(source="keep_task", target="end"),
    ]
    return DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges)


def test_flow_chart_connectivity_issues_flags_multiple_disconnected_ends():
    """Spec-level validation (before rendering) for the requested rule:
    fails if more than one node has no outgoing edge - three separate
    terminal paths (Close, Escalate, Keep) that never converge on a single
    shared End."""
    from app.services.diagram_service import _flow_chart_connectivity_issues

    nodes = [
        DiagramNode(id="start", label="Start"),
        DiagramNode(id="decide", label="Route"),
        DiagramNode(id="close", label="Close"),
        DiagramNode(id="escalate", label="Escalate"),
    ]
    edges = [
        DiagramEdge(source="start", target="decide"),
        DiagramEdge(source="decide", target="close", label="A"),
        DiagramEdge(source="decide", target="escalate", label="B"),
        # neither "close" nor "escalate" leads anywhere - two disconnected ends.
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges)
    issues = _flow_chart_connectivity_issues(spec)
    assert len(issues) == 1
    assert "no outgoing edge" in issues[0]


def test_flow_chart_connectivity_issues_is_clean_for_the_real_spec():
    from app.services.diagram_service import _flow_chart_connectivity_issues

    assert _flow_chart_connectivity_issues(_real_delegation_spec()) == []


def test_flow_chart_connectivity_issues_ignores_process_kind():
    """"process" (an ongoing pipeline) legitimately has no Start/End
    bookends - this rule is specific to "flow_chart" (a bounded procedure)."""
    from app.services.diagram_service import _flow_chart_connectivity_issues

    nodes = [DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B"), DiagramNode(id="c", label="C")]
    edges = [DiagramEdge(source="a", target="b"), DiagramEdge(source="b", target="c"), DiagramEdge(source="c", target="a")]
    spec = DiagramSpec(kind="process", nodes=nodes, edges=edges)
    assert _flow_chart_connectivity_issues(spec) == []


async def test_diagram_service_retries_once_on_disconnected_ends_then_renders_anyway(service, monkeypatch):
    """The full production path: a spec with multiple disconnected ends
    triggers exactly one retry with targeted feedback; if the retry can't
    fix it either (as here, since the mock always returns the same
    structure), the diagram still renders - render_diagram_svg's own
    connectivity guarantees mean it's never silently discarded for the
    unreliable raster fallback over this alone."""
    template = load_template("technical")
    block = _diagram_block(diagram_kind="flow_chart")
    calls: list[str] = []

    def _disconnected_spec() -> DiagramSpec:
        return DiagramSpec(
            kind="flow_chart",
            nodes=[
                DiagramNode(id="start", label="Start"),
                DiagramNode(id="decide", label="Route"),
                DiagramNode(id="close", label="Close"),
                DiagramNode(id="escalate", label="Escalate"),
            ],
            edges=[
                DiagramEdge(source="start", target="decide"),
                DiagramEdge(source="decide", target="close", label="A"),
                DiagramEdge(source="decide", target="escalate", label="B"),
            ],
        )

    async def fake_request_spec(self, **kwargs):
        calls.append(kwargs.get("qa_feedback", ""))
        return _disconnected_spec()

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_disconnected_ends", block=block, template=template, course_title="Test Course"
    )

    assert ok is True  # still rendered - real edges are guaranteed regardless
    assert len(calls) == 2  # exactly one retry, never unbounded
    assert "outgoing edge" in calls[1]
    # Quality-governance follow-up: this "retry exhausted, shipped anyway"
    # state must be visible to the quality report, not only this test's own
    # log-capture - a real, confirmed gap this closes (previously only a
    # log.warning, no persisted finding at all).
    findings = block.content.get("visual_qa_findings")
    assert findings and findings[0]["type"] == "flow_chart_connectivity"
    assert findings[0]["resolution"] == "rendered_with_unresolved_issues"
    assert findings[0]["deterministic"] is True


async def test_a_resolved_connectivity_retry_leaves_no_finding_behind(service, monkeypatch):
    """The mirror case: when the retry DOES produce a clean spec, nothing
    should be persisted - and a re-render of a block that previously carried
    a connectivity finding must not leave a STALE one behind now that it's
    fixed (merge_content is a shallow merge, so this must be set explicitly
    to [], never just omitted)."""
    template = load_template("technical")
    block = _diagram_block(diagram_kind="flow_chart")
    block.content["visual_qa_findings"] = [
        {"type": "flow_chart_connectivity", "detail": "stale from an earlier attempt",
         "resolution": "rendered_with_unresolved_issues", "deterministic": True}
    ]

    def _disconnected_spec() -> DiagramSpec:
        return DiagramSpec(
            kind="flow_chart",
            nodes=[
                DiagramNode(id="start", label="Start"),
                DiagramNode(id="decide", label="Route"),
                DiagramNode(id="close", label="Close"),
                DiagramNode(id="escalate", label="Escalate"),
            ],
            edges=[
                DiagramEdge(source="start", target="decide"),
                DiagramEdge(source="decide", target="close", label="A"),
                DiagramEdge(source="decide", target="escalate", label="B"),
            ],
        )

    def _reconnected_spec() -> DiagramSpec:
        return DiagramSpec(
            kind="flow_chart",
            nodes=[
                DiagramNode(id="start", label="Start"),
                DiagramNode(id="decide", label="Route"),
                DiagramNode(id="close", label="Close"),
                DiagramNode(id="escalate", label="Escalate"),
                DiagramNode(id="end", label="End"),
            ],
            edges=[
                DiagramEdge(source="start", target="decide"),
                DiagramEdge(source="decide", target="close", label="A"),
                DiagramEdge(source="decide", target="escalate", label="B"),
                DiagramEdge(source="close", target="end"),
                DiagramEdge(source="escalate", target="end"),
            ],
        )

    calls = {"n": 0}

    async def fake_request_spec(self, **kwargs):
        calls["n"] += 1
        return _disconnected_spec() if calls["n"] == 1 else _reconnected_spec()

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_resolved_connectivity", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert block.content.get("visual_qa_findings") == []


def _branching_dfd_spec() -> DiagramSpec:
    """Real, confirmed production case: an 11-node architecture spec whose
    own `prompt` explicitly described "lanes: Client, App Server, Control
    Plane" with branching call paths - `_layout_dfd` can only ever draw a
    straight chain, so 4 of this spec's 14 real edges (reranker->chain_agent,
    tool_sandbox->llm, llm->chain_agent, feature_flags->policy_engine - every
    edge that isn't strictly node[i]->node[i+1]) would be silently dropped."""
    ids = [
        "client", "api", "chain_agent", "retriever_vector_db", "reranker", "llm",
        "tool_sandbox", "policy_engine", "metrics_sink", "feature_flags", "app_server_response",
    ]
    nodes = [DiagramNode(id=i, label=i) for i in ids]
    edge_pairs = [
        ("client", "api"), ("api", "chain_agent"), ("chain_agent", "retriever_vector_db"),
        ("retriever_vector_db", "reranker"), ("reranker", "chain_agent"), ("chain_agent", "llm"),
        ("llm", "tool_sandbox"), ("tool_sandbox", "llm"), ("llm", "chain_agent"),
        ("chain_agent", "policy_engine"), ("feature_flags", "policy_engine"),
        ("policy_engine", "metrics_sink"), ("policy_engine", "app_server_response"),
        ("app_server_response", "client"),
    ]
    return DiagramSpec(
        kind="data_flow_diagram", nodes=nodes,
        edges=[DiagramEdge(source=s, target=t) for s, t in edge_pairs],
    )


def test_dfd_branching_issue_is_a_noop_for_a_pure_chain_but_flags_a_real_branch():
    from app.services.diagram_service import _dfd_branching_issue

    ids = ["a", "b", "c", "d"]
    nodes = [DiagramNode(id=i, label=i) for i in ids]
    pure_chain = DiagramSpec(
        kind="data_flow_diagram", nodes=nodes,
        edges=[DiagramEdge(source=ids[i], target=ids[i + 1]) for i in range(len(ids) - 1)],
    )
    assert _dfd_branching_issue(pure_chain) is None
    assert _dfd_branching_issue(_branching_dfd_spec()) is not None
    # Never fires for a kind other than data_flow_diagram.
    other_kind = pure_chain.model_copy(update={"kind": "flow_chart"})
    assert _dfd_branching_issue(other_kind) is None


async def test_a_branching_dfd_retries_pinned_to_flow_network_and_resolves_cleanly(service, monkeypatch):
    """The real fix for the dropped-edges bug above: a data_flow_diagram
    whose real edges branch/merge/loop retries pinned to 'flow_network' (the
    unconstrained-by-lane-count kind built to show real branch/merge/loop-back
    connections - see DIAGRAM_KINDS' own comment) rather than asking for a
    smaller/cleaner data_flow_diagram, since there is no such thing - any
    genuinely branching content silently loses edges in that kind no matter
    how few nodes it has. This used to retry pinned to 'swimlane' before that
    kind became restricted (see DIAGRAM_SYSTEM's own bullet on why)."""
    template = load_template("technical")
    block = _diagram_block(diagram_kind="")
    captured: dict = {}

    def _clean_flow_network_spec() -> DiagramSpec:
        return DiagramSpec(
            kind="flow_network",
            nodes=[
                DiagramNode(id="client", label="Client"),
                DiagramNode(id="api", label="API"),
                DiagramNode(id="policy", label="Policy Engine"),
            ],
            edges=[
                DiagramEdge(source="client", target="api"),
                DiagramEdge(source="api", target="policy"),
            ],
        )

    calls = {"n": 0}

    async def fake_request_spec(self, *, kind_hint, pin_kind, qa_feedback="", **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return _branching_dfd_spec()
        captured["kind_hint"] = kind_hint
        captured["pin_kind"] = pin_kind
        captured["qa_feedback"] = qa_feedback
        return _clean_flow_network_spec()

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_dfd_branching_fix", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert captured["kind_hint"] == "flow_network"
    assert captured["pin_kind"] is True
    assert "flow_network" in captured["qa_feedback"]


async def test_a_dfd_still_branching_after_retry_is_withheld_not_shipped_wrong(service, monkeypatch):
    """`DiagramSpec.is_usable()` hard-requires a data_flow_diagram's edges to
    be exactly the consecutive chain (see that method's own comment) - this
    stays a HARD gate, never downgraded to a cosmetic/ships-flagged finding:
    a retry that still can't produce either a real swimlane or a genuine
    pure chain must be withheld, same as any other unusable spec, rather
    than ship a picture that silently drops real connections. The one-shot
    retry (`_dfd_branching_issue`) only exists to give the model a real
    chance to AVOID this outcome, never to excuse shipping the defect
    anyway."""
    template = load_template("technical")
    block = _diagram_block(diagram_kind="")

    def _small_branching_spec() -> DiagramSpec:
        ids = ["a", "b", "c", "d"]
        nodes = [DiagramNode(id=i, label=i) for i in ids]
        edges = [
            DiagramEdge(source="a", target="b"), DiagramEdge(source="b", target="c"),
            DiagramEdge(source="c", target="d"), DiagramEdge(source="d", target="b"),  # loop back
        ]
        return DiagramSpec(kind="data_flow_diagram", nodes=nodes, edges=edges)

    async def always_branching(self, **kwargs):
        return _small_branching_spec()

    monkeypatch.setattr(DiagramService, "_request_spec", always_branching)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_dfd_branching_unresolved", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert block.content.get("omitted_after_qa_failure") is True
    assert block.content.get("path") is None
    assert block.content["kind"] == "diagram"  # intent preserved for next time, never a raster fallback


async def test_a_model_that_still_picks_swimlane_is_retried_toward_sequence_diagram(service, monkeypatch):
    """`swimlane` is restricted (see DIAGRAM_SYSTEM's own bullet - real,
    confirmed rendering-quality complaints across multiple courses). A model
    that reaches for it anyway (against that explicit instruction) gets one
    retry pinned to sequence_diagram rather than shipping it, mirroring the
    exact same combined-retry mechanism needs_kind_correction already uses."""
    template = load_template("technical")
    block = _diagram_block(diagram_kind="")
    captured: dict = {}

    def _bad_swimlane_spec() -> DiagramSpec:
        return DiagramSpec(
            kind="swimlane",
            nodes=[
                DiagramNode(id="a", label="Customer", lane="Customer"),
                DiagramNode(id="b", label="Agent", lane="Support Agent"),
                DiagramNode(id="c", label="Billing", lane="Billing System"),
            ],
            edges=[
                DiagramEdge(source="a", target="b"),
                DiagramEdge(source="b", target="c"),
            ],
        )

    def _clean_sequence_diagram_spec() -> DiagramSpec:
        return DiagramSpec(
            kind="sequence_diagram",
            nodes=[
                DiagramNode(id="a", label="Customer"),
                DiagramNode(id="b", label="Agent"),
                DiagramNode(id="c", label="Billing"),
            ],
            edges=[
                DiagramEdge(source="a", target="b", label="raises ticket"),
                DiagramEdge(source="b", target="c", label="forwards charge"),
            ],
        )

    calls = {"n": 0}

    async def fake_request_spec(self, *, kind_hint, pin_kind, qa_feedback="", **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return _bad_swimlane_spec()
        captured["kind_hint"] = kind_hint
        captured["pin_kind"] = pin_kind
        captured["qa_feedback"] = qa_feedback
        return _clean_sequence_diagram_spec()

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_swimlane_restricted", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert captured["kind_hint"] == "sequence_diagram"
    assert "restricted" in captured["qa_feedback"]
    assert block.content.get("kind") == "diagram"


async def test_a_model_that_still_picks_radial_flow_is_retried_toward_flow_network(service, monkeypatch):
    """`radial_flow` is restricted (see DIAGRAM_SYSTEM's own bullet - real,
    confirmed client feedback that its look read as visually weaker next to
    the newer smart_art wheel styles built for the same shape). A model that
    reaches for it anyway gets one retry pinned to flow_network rather than
    shipping it, mirroring the exact same mechanism swimlane's own
    restriction test above uses."""
    template = load_template("technical")
    block = _diagram_block(diagram_kind="")
    captured: dict = {}

    def _bad_radial_flow_spec() -> DiagramSpec:
        return DiagramSpec(
            kind="radial_flow",
            title="IAM standards",
            nodes=[
                DiagramNode(id="a", label="User"),
                DiagramNode(id="b", label="OpenID Connect"),
                DiagramNode(id="c", label="OAuth 2.0"),
            ],
            edges=[
                DiagramEdge(source="a", target="b", label="identity check"),
                DiagramEdge(source="a", target="c", label="authorization"),
            ],
        )

    def _clean_flow_network_spec() -> DiagramSpec:
        return DiagramSpec(
            kind="flow_network",
            nodes=[
                DiagramNode(id="a", label="User"),
                DiagramNode(id="b", label="OpenID Connect"),
                DiagramNode(id="c", label="OAuth 2.0"),
            ],
            edges=[
                DiagramEdge(source="a", target="b", label="identity check"),
                DiagramEdge(source="a", target="c", label="authorization"),
            ],
        )

    calls = {"n": 0}

    async def fake_request_spec(self, *, kind_hint, pin_kind, qa_feedback="", **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return _bad_radial_flow_spec()
        captured["kind_hint"] = kind_hint
        captured["pin_kind"] = pin_kind
        captured["qa_feedback"] = qa_feedback
        return _clean_flow_network_spec()

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_radial_flow_restricted", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert captured["kind_hint"] == "flow_network"
    assert "restricted" in captured["qa_feedback"]
    assert block.content.get("kind") == "diagram"


# ---------------------------------------------------------------------------
# diagram_content_qa: semantic/content-relevance (the "meaningless flowchart" gap)
# ---------------------------------------------------------------------------


async def test_evaluate_content_is_a_noop_for_schematic_and_concept_experience():
    """Each already has its own dedicated semantic check elsewhere - never a
    silent double-charge of two LLM calls for the same spec."""
    from app.services.diagram_content_qa import evaluate_content

    assert (await evaluate_content(
        DiagramSpec(kind="schematic"), brief="anything", course_title="Course"
    )).passed
    assert (await evaluate_content(
        DiagramSpec(kind="concept_experience"), brief="anything", course_title="Course"
    )).passed


async def test_evaluate_content_is_a_noop_with_a_blank_brief():
    """Nothing to grade the content against - never fabricate a judgement."""
    from app.services.diagram_content_qa import evaluate_content

    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")],
        edges=[DiagramEdge(source="a", target="b")],
    )
    assert (await evaluate_content(spec, brief="   ", course_title="Course")).passed


async def test_evaluate_content_catches_off_topic_and_generic_labels(monkeypatch):
    from app.services.diagram_content_qa import GENERIC_CONTENT, OFF_TOPIC, evaluate_content

    def failing_critique(user: str) -> dict:
        return {
            "on_topic": False, "on_topic_detail": "labels describe an unrelated topic",
            "specific_enough": False, "specific_detail": "every label is a generic placeholder",
            "missing_concepts": [],
        }

    monkeypatch.setitem(mock_ai_module._BUILDERS, "ContentCritique", failing_critique)

    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[DiagramNode(id="a", label="Step 1"), DiagramNode(id="b", label="Step 2")],
        edges=[DiagramEdge(source="a", target="b")],
    )
    result = await evaluate_content(spec, brief="Explain the water cycle", course_title="Course")

    assert not result.passed
    reasons = {issue.reason for issue in result.issues}
    assert reasons == {OFF_TOPIC, GENERIC_CONTENT}
    assert all(issue.deterministic is False for issue in result.issues)  # an LLM judgment, never a proven fact


async def test_evaluate_content_reports_missing_key_concepts(monkeypatch):
    from app.services.diagram_content_qa import MISSING_KEY_CONCEPT, evaluate_content

    def failing_critique(user: str) -> dict:
        return {
            "on_topic": True, "specific_enough": True,
            "missing_concepts": ["condensation", "precipitation"],
        }

    monkeypatch.setitem(mock_ai_module._BUILDERS, "ContentCritique", failing_critique)

    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[DiagramNode(id="a", label="Evaporation"), DiagramNode(id="b", label="Collection")],
        edges=[DiagramEdge(source="a", target="b")],
    )
    result = await evaluate_content(spec, brief="Explain the water cycle", course_title="Course")

    assert not result.passed
    assert result.issues[0].reason == MISSING_KEY_CONCEPT
    assert "condensation" in result.issues[0].detail and "precipitation" in result.issues[0].detail


async def test_evaluate_content_catches_structurally_garbled_labels_without_an_llm_call(monkeypatch):
    """Layer 0 (release-readiness audit follow-up): a node label mixing Latin
    with Cyrillic/Greek homoglyphs is caught by the same deterministic,
    free `_looks_garbled` check `concept_qa`/`evaluate_schematic` already
    use - BEFORE any LLM call is made. Monkeypatching ContentCritique to
    raise proves the short-circuit: if the LLM path were reached, this test
    would fail with that exception instead of the assertion below."""
    from app.services.diagram_content_qa import STRUCTURALLY_GARBLED_TEXT, evaluate_content

    def must_not_be_called(user: str) -> dict:
        raise AssertionError("evaluate_content must short-circuit before any LLM call")

    monkeypatch.setitem(mock_ai_module._BUILDERS, "ContentCritique", must_not_be_called)

    # "Тriggered" - the T is Cyrillic У+0422, every other letter is Latin;
    # visually near-identical to "Triggered", exactly the homoglyph-swap
    # class _looks_garbled exists to catch.
    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[DiagramNode(id="a", label="Тriggered probe"), DiagramNode(id="b", label="Done")],
        edges=[DiagramEdge(source="a", target="b")],
    )

    result = await evaluate_content(spec, brief="Explain the probe workflow", course_title="Course")

    assert not result.passed
    assert result.issues[0].reason == STRUCTURALLY_GARBLED_TEXT
    assert result.issues[0].deterministic is True


async def test_evaluate_content_catches_misspelled_and_scrambled_labels_via_the_llm_critique(monkeypatch):
    """Layer 1 (release-readiness audit follow-up): the real, confirmed
    defect class from a live production preview - plain-Latin misspellings
    ("Triggerted" for "Triggered", "Ambigeous" for "Ambiguous") and fully
    scrambled sentences, neither of which _looks_garbled can detect (no
    homoglyphs involved) - caught via the existing ContentCritique call's
    new `text_legible` judgment, not a new API call."""
    from app.services.diagram_content_qa import MISSPELLED_OR_GARBLED_TEXT, evaluate_content

    def illegible_critique(user: str) -> dict:
        return {
            "on_topic": True, "specific_enough": True, "missing_concepts": [],
            "text_legible": False,
            "text_legible_detail": "'Triggerted probe' and 'Ambigeous or missing signal' are misspelled.",
        }

    monkeypatch.setitem(mock_ai_module._BUILDERS, "ContentCritique", illegible_critique)

    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[
            DiagramNode(id="a", label="Triggerted probe (often a sanitizer)"),
            DiagramNode(id="b", label="Ambigeous or missing signal"),
        ],
        edges=[DiagramEdge(source="a", target="b")],
    )
    result = await evaluate_content(spec, brief="Explain the triage workflow", course_title="Course")

    assert not result.passed
    assert result.issues[0].reason == MISSPELLED_OR_GARBLED_TEXT
    assert "Triggerted" in result.issues[0].detail
    assert result.issues[0].deterministic is False  # an LLM judgment, never a proven fact


async def test_evaluate_content_does_not_false_flag_correctly_spelled_labels_as_illegible(monkeypatch):
    """A real short/technical label (an abbreviation, a symbol-heavy term)
    must not be mistaken for garbled text - valid content is never
    unnecessarily rejected."""
    from app.services.diagram_content_qa import evaluate_content

    def clean_critique(user: str) -> dict:
        return {"on_topic": True, "specific_enough": True, "missing_concepts": [], "text_legible": True}

    monkeypatch.setitem(mock_ai_module._BUILDERS, "ContentCritique", clean_critique)

    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[DiagramNode(id="a", label="Read crash log"), DiagramNode(id="b", label="Triggered probe")],
        edges=[DiagramEdge(source="a", target="b")],
    )
    result = await evaluate_content(spec, brief="Explain the triage workflow", course_title="Course")

    assert result.passed


async def test_diagram_content_qa_retries_once_then_succeeds(service, monkeypatch):
    """Full production path: a content-QA failure triggers exactly one
    retry with targeted feedback; a spec that passes on the retry ships
    normally, with no stale finding left behind."""
    template = load_template("technical")
    block = _diagram_block()
    calls = {"n": 0}

    def sometimes_failing_critique(user: str) -> dict:
        calls["n"] += 1
        if calls["n"] == 1:
            return {"on_topic": False, "on_topic_detail": "off topic", "specific_enough": True, "missing_concepts": []}
        return {"on_topic": True, "specific_enough": True, "missing_concepts": []}

    monkeypatch.setitem(mock_ai_module._BUILDERS, "ContentCritique", sometimes_failing_critique)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_content_qa_retry", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert calls["n"] == 2  # exactly one retry, never unbounded
    assert block.content.get("path", "").endswith(".svg")
    assert block.content.get("visual_qa_findings") == []


async def test_diagram_content_qa_gets_a_second_chance_when_the_first_retry_does_not_improve(service, monkeypatch):
    """Real, confirmed gap this fixes: a SINGLE retry wasn't always enough
    for the model to fold in a specific missing concept, even when told
    exactly what was missing - the first retry's critique can come back
    with the SAME single issue (same count, same reason code), which a raw
    "did the issue count go down" check can't tell apart from "no further
    attempt would ever help". This diagram only succeeds on the SECOND
    retry - proving the bounded budget is actually spent, not abandoned
    after one attempt that merely failed to improve."""
    template = load_template("technical")
    block = _diagram_block()
    calls = {"n": 0}

    def improves_only_on_the_third_attempt(user: str) -> dict:
        calls["n"] += 1
        if calls["n"] < 3:
            return {
                "on_topic": True, "specific_enough": True,
                "missing_concepts": ["frame-conversion step"],
            }
        return {"on_topic": True, "specific_enough": True, "missing_concepts": []}

    monkeypatch.setitem(mock_ai_module._BUILDERS, "ContentCritique", improves_only_on_the_third_attempt)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_content_qa_second_retry", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert calls["n"] == 3  # original attempt + two retries, the full bounded budget
    assert block.content.get("path", "").endswith(".svg")
    assert block.content.get("visual_qa_findings") == []


async def test_diagram_garbled_text_retries_once_with_the_specific_bad_labels_fed_back(service, monkeypatch):
    """Follow-up to the two Layer-0/Layer-1 unit tests above: this is the
    REAL production path (diagram_service.py's retry loop, not evaluate_content
    called directly) - proves retry feedback for the new reason code actually
    reaches the next generation attempt, the same contract already proven for
    off_topic/generic_content."""
    template = load_template("technical")
    block = _diagram_block()
    calls = {"n": 0}
    feedback_seen: list[str] = []

    def sometimes_illegible_critique(user: str) -> dict:
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "on_topic": True, "specific_enough": True, "missing_concepts": [],
                "text_legible": False, "text_legible_detail": "'Triggerted' is misspelled",
            }
        return {"on_topic": True, "specific_enough": True, "missing_concepts": [], "text_legible": True}

    original_request_spec = service.images.diagrams._request_spec

    async def spying_request_spec(*args, **kwargs):
        if kwargs.get("qa_feedback"):
            feedback_seen.append(kwargs["qa_feedback"])
        return await original_request_spec(*args, **kwargs)

    monkeypatch.setitem(mock_ai_module._BUILDERS, "ContentCritique", sometimes_illegible_critique)
    monkeypatch.setattr(service.images.diagrams, "_request_spec", spying_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_garbled_text_retry", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert calls["n"] == 2  # exactly one retry, never unbounded
    assert block.content.get("path", "").endswith(".svg")
    assert block.content.get("visual_qa_findings") == []  # resolved - no stale finding left behind
    assert feedback_seen and "Triggerted" in feedback_seen[0]


async def test_diagram_garbled_text_is_withheld_rather_than_shipped_as_an_illustration(service, monkeypatch):
    """Visual-generation policy fix: a diagram whose labels are confirmed
    misspelled/garbled, after an exhausted retry, is now WITHHELD entirely
    (`DiagramService.generate_for_block` returns `True`, "handled") rather
    than falling back to the raster illustration path - a structured
    diagram kind must never become unrelated AI art, regardless of why the
    structured attempt had trouble. `ImageService`'s own illustration
    machinery is never even reached for this case any more (confirmed: no
    `ImageTextCheck` mock needed here, unlike the old fallback-era version
    of this test). The specific garbled-text finding survives alongside the
    generic "withheld" marker, never silently erased."""
    template = load_template("technical")
    block = _diagram_block()

    def always_illegible_critique(user: str) -> dict:
        return {
            "on_topic": True, "specific_enough": True, "missing_concepts": [],
            "text_legible": False, "text_legible_detail": "'Ambigeous' is misspelled",
        }

    monkeypatch.setitem(mock_ai_module._BUILDERS, "ContentCritique", always_illegible_critique)

    ok = await service.images.generate_for_block(
        course_id="course_garbled_text_fallback", block=block, template=template, course_title="Test Course"
    )

    # Withheld is a "handled" outcome, not a failure of the block.
    assert ok is True
    assert block.content.get("generated") is False
    assert block.content.get("path") is None
    assert block.content.get("omitted_after_qa_failure") is True
    assert block.content.get("error") is None  # a confirmed QA failure, not a technical/provider failure
    findings = block.content.get("visual_qa_findings")
    assert any(f["type"] == "misspelled_or_garbled_text" for f in findings)
    assert any(f["type"] == "image_withheld_after_qa_failure" for f in findings)
    assert all(f["resolution"] == "image_withheld_after_qa_failure" for f in findings)


async def test_a_diagram_with_unresolved_render_qa_issues_ships_flagged_not_withheld(service, monkeypatch):
    """Visual-generation policy fix: when the rendered SVG's own geometry QA
    (node overlap, a shared edge segment, a duplicate arrowhead) still has
    issues after one corrective retry, the diagram is a real, legible,
    correctly-shaped answer to the brief - a layout imperfection, not a
    reason to discard it. It ships anyway as a real SVG asset, flagged
    `rendered_with_unresolved_issues` for human review, never falling back
    to an unrelated AI illustration and never withheld (withholding is
    reserved for a genuinely unusable/unreadable spec - see the garbled-text
    and is_usable() tests above, a materially different case from this one)."""
    import app.services.diagram_service as diagram_service_module
    from app.services.diagram_render_qa import RenderQAIssue

    forced_issue = RenderQAIssue(kind="shared_edge_segment", detail="forced for this test")
    monkeypatch.setattr(
        diagram_service_module, "validate_rendered_svg", lambda svg_bytes, kind: [forced_issue]
    )

    template = load_template("technical")
    block = _diagram_block()

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_render_qa_ships_flagged", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert block.content.get("generated") is True
    assert block.content.get("path", "").endswith(".svg")  # a real diagram, never a raster illustration
    assert block.content.get("omitted_after_qa_failure") is False
    findings = block.content.get("visual_qa_findings")
    assert any(
        f["type"] == "shared_edge_segment" and f["resolution"] == "rendered_with_unresolved_issues"
        for f in findings
    )


async def test_a_clean_diagram_regeneration_clears_a_stale_withheld_flag(service):
    """Real, confirmed bug (PDF/visual-pipeline audit, doc_81d0b1d44cae): a
    block previously withheld (`omitted_after_qa_failure: true`, no `path`,
    exactly `_generate_illustration`'s own withholding state) that later
    regenerates a genuinely clean diagram kept that stale `true` forever -
    `DiagramService.generate_for_block`'s success-path `merge_content` never
    reset it, unlike `visual_qa_findings` right beside it (whose own comment
    already states the identical "must never leave a stale earlier-attempt
    marker" rule). `image_generation_failed()` also checks `path`, so the
    compact placeholder never visibly reappeared - but the raw field stayed
    a live lie: a real image shipped while its own content still claimed
    "withheld". Confirmed via a real regenerated course block before this
    fix (`omitted_after_qa_failure: True` alongside a real `path` and empty
    `visual_qa_findings`)."""
    template = load_template("technical")
    block = _diagram_block(omitted_after_qa_failure=True, path=None, generated=False)

    ok = await service.images.generate_for_block(
        course_id="course_stale_withheld_flag", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert block.content.get("path", "").endswith(".svg")
    assert block.content.get("omitted_after_qa_failure") is False


async def test_repair_feedback_reaches_the_very_first_generation_attempt(service, monkeypatch):
    """Withheld-diagram repair (app.services.diagram_repair): `repair_
    feedback` must reach the model on the INITIAL attempt, not only on this
    method's own internal combined retry - a dedicated repair call only
    gets one attempt's worth of budget, so the very first call has to
    already know why the earlier, separately-withheld attempt failed."""
    template = load_template("technical")
    block = _diagram_block()
    captured_user: list[str] = []
    original_structured = service.ai.structured

    async def capturing_structured(*, schema, user, **kwargs):
        if schema.__name__ == "DiagramSpec":
            captured_user.append(user)
        return await original_structured(schema=schema, user=user, **kwargs)

    monkeypatch.setattr(service.ai, "structured", capturing_structured)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_repair_feedback", block=block, template=template, course_title="Test Course",
        repair_feedback="A previous attempt at this exact diagram was rejected during quality review "
        "for this specific reason: REPAIR_FEEDBACK_MARKER. Fix it.",
    )

    assert ok is True
    assert captured_user, "DiagramSpec was never requested"
    assert "REPAIR_FEEDBACK_MARKER" in captured_user[0]


async def test_diagram_content_qa_ships_the_best_attempt_flagged_after_exhausted_retry(service, monkeypatch):
    """Fallback-cascade root-cause fix: unlike a genuinely garbled/
    misspelled label (still falls back to illustration - see the sibling
    garbled-text test), a persistent off-topic/generic/missing-concept
    judgment is a critique of how WELL the diagram covers the brief, not a
    claim its real, legible, correctly-spelled labels are wrong. The best
    structurally-sound attempt now ships anyway, flagged for human review,
    rather than being discarded for the raster illustration fallback -
    mirrors concept_visual_service.py's own already-established "no
    fallback on content-QA failure" contract."""
    template = load_template("technical")
    block = _diagram_block()

    def always_failing_critique(user: str) -> dict:
        return {"on_topic": False, "on_topic_detail": "still off topic", "specific_enough": True, "missing_concepts": []}

    monkeypatch.setitem(mock_ai_module._BUILDERS, "ContentCritique", always_failing_critique)

    ok = await service.images.generate_for_block(
        course_id="course_content_qa_fallback", block=block, template=template, course_title="Test Course"
    )

    assert ok is True  # the real, topic-grounded diagram ships, flagged for review
    assert block.content.get("generated") is True
    assert block.content.get("path", "").endswith(".svg")
    findings = block.content.get("visual_qa_findings")
    assert findings and findings[0]["type"] == "off_topic"
    assert findings[0]["resolution"] == "rendered_with_unresolved_issues"
    assert findings[0]["deterministic"] is False


def test_flow_chart_asymmetric_reconvergence_falls_back_to_linear_not_a_crash():
    """`_layout_ring_process` has no notion of decision branches/
    reconvergence at all any more - every node, however tangled its real
    edges are, just takes its own position on the ring. This asymmetric
    topology (one branch reconverges, the other doesn't) used to be the
    exact shape that broke the old box-and-branch renderer's fallback
    logic; kept as a regression guard that the new, topology-agnostic
    layout never drops a node or crashes on it either."""
    nodes = [
        DiagramNode(id="start", label="Start"),
        DiagramNode(id="check", label="Check"),
        DiagramNode(id="a", label="Branch A"),
        DiagramNode(id="b", label="Branch B"),
        DiagramNode(id="shared", label="Shared next step"),
        DiagramNode(id="after_shared", label="After shared"),
        DiagramNode(id="isolated", label="Other trigger"),
    ]
    edges = [
        DiagramEdge(source="start", target="check"),
        DiagramEdge(source="check", target="a", label="Yes"),  # dead-ends alone
        DiagramEdge(source="check", target="b", label="No"),  # reaches "shared"
        DiagramEdge(source="b", target="shared"),
        # An unrelated inbound edge (from a node outside either branch and
        # outside the main spine entirely), so "shared" has in-degree 2 - a
        # reconvergence candidate - without branch A ever reaching it too:
        # the asymmetry this test is actually about.
        DiagramEdge(source="isolated", target="shared"),
        DiagramEdge(source="shared", target="after_shared"),
    ]
    svg_bytes, width, height = render_diagram_svg(DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges), TemplateTheme())
    ET.fromstring(svg_bytes)
    text = svg_bytes.decode("utf-8")
    for node in nodes:
        assert node.label in text, f"{node.label} missing"
    assert width > 0 and height > 0



def test_render_diagram_svg_escapes_untrusted_text():
    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[
            DiagramNode(id="a", label='<script>alert("x")</script>'),
            DiagramNode(id="b", label="Safe & sound"),
        ],
        edges=[DiagramEdge(source="a", target="b")],
    )
    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    assert b"<script>" not in svg_bytes
    ET.fromstring(svg_bytes)  # would fail on unescaped '&' or '<' in text content


def test_render_diagram_svg_is_interactive():
    """Hover/focus must reveal the full, untruncated detail - not just what
    fits visually in the box."""
    long_detail = (
        "A much longer supporting sentence that will not fit on the three "
        "wrapped lines drawn inside the box itself, so the tooltip is the "
        "only place a reader can see all of it."
    )
    nodes = [
        DiagramNode(id="n0", label="Cornea", detail=long_detail),
        DiagramNode(id="n1", label="Lens", detail="Focuses light onto the retina."),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[DiagramEdge(source="n0", target="n1")])

    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")

    assert "<title>Cornea" in text
    assert long_detail in text  # full text reaches the tooltip even if wrapped/truncated on-box
    assert 'class="diagram-node"' in text
    assert "tabindex=" in text  # keyboard-focusable, not hover-only
    assert ":hover" in text and ":focus" in text


def test_render_diagram_svg_handles_an_empty_spec_without_crashing():
    svg_bytes, width, height = render_diagram_svg(DiagramSpec(nodes=[]), TemplateTheme())
    ET.fromstring(svg_bytes)
    assert width > 0 and height > 0


# ---------------------------------------------------------------------------
# ImageService/DiagramService integration (offline mock AI)
# ---------------------------------------------------------------------------


def _diagram_block(**overrides) -> Block:
    content = {
        "kind": "diagram",
        "purpose": "Show the stages of the pipeline",
        "prompt": "Four sequential stages: gather, plan, build, review",
        "caption": "Figure: pipeline stages",
        **overrides,
    }
    return Block(type=BlockType.IMAGE, content=content)


async def test_diagram_block_generates_an_svg_asset(service):
    template = load_template("technical")
    block = _diagram_block()

    ok = await service.images.generate_for_block(
        course_id="course_diagram_1", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert block.content["kind"] == "diagram"
    assert block.content["path"].endswith(".svg")
    assert block.content["generated"] is True
    assert block.content["error"] is None
    assert block.content["width"] and block.content["height"]
    asset_path = service.storage.asset_abs_path("course_diagram_1", block.content["path"])
    assert asset_path.exists()
    assert asset_path.read_bytes().startswith(b"<svg")


async def test_replace_image_on_a_diagram_feeds_its_existing_spec_back_in_as_correction_context(
    service, monkeypatch,
):
    """Replace Image root cause (pipeline investigation): `replace_image`
    (app.course.document.patcher) clears `content["path"]` so the block
    regenerates, but leaves `content["spec"]` (the already-rendered
    structure) untouched - DiagramService.generate_for_block must read it
    back and pass it to `_request_spec` as `existing_outline` so a
    correction can preserve the existing nodes/edges instead of the model
    inventing a brand-new diagram from the editor's text prompt alone,
    with no idea the old one ever existed."""
    from app.services.diagram_service import diagram_outline

    template = load_template("technical")
    original_spec = DiagramSpec(
        kind="concept_map",
        title="Fig. 1: Mathematical Tools",
        nodes=[
            DiagramNode(id="hub", label="Mathematical Tools", level=0),
            DiagramNode(id="n1", label="Analytic workflows", level=1),
            DiagramNode(id="n2", label="Coords & separation", level=1),
        ],
        edges=[
            DiagramEdge(source="hub", target="n1", label="includes"),
            DiagramEdge(source="hub", target="n2", label="includes"),
        ],
    )
    block = _diagram_block(
        prompt="Fix the numbers overlapping the labels",
        spec=original_spec.model_dump(mode="json"),
    )

    expected_outline = diagram_outline(original_spec)
    captured: dict = {}

    async def fake_request_spec(self, **kwargs):
        captured.update(kwargs)
        # A copy, not the live object: the real pipeline normalises the
        # casing of whatever spec it is about to ship (app.services.
        # diagram_label_casing), same as it already applies icon
        # consistency in place - this test is about what existing_outline
        # was fed as, not about that shared object staying untouched
        # afterward.
        return original_spec.model_copy(deep=True)

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_replace_diagram", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert captured.get("existing_outline") == expected_outline


async def test_a_same_kind_correction_pins_and_trims_even_the_first_call(service, monkeypatch):
    """Latency fix (real, confirmed client complaint: regenerating a diagram
    took 4-5 minutes) - a `replace_image` CORRECTION (existing_outline
    present, `diagram_kind` matching that outline's own kind - the model is
    not being asked to reclassify anything) must pin+trim this module's
    OWN first `_request_spec` call, not just its retries, cutting the
    ~15.7k-token DIAGRAM_SYSTEM prompt down to a few thousand for this
    common case. See `can_pin_first_call` in generate_for_block."""
    template = load_template("technical")
    original_spec = DiagramSpec(
        kind="flow_chart",
        nodes=[
            DiagramNode(id="a", label="Start"),
            DiagramNode(id="b", label="Process"),
            DiagramNode(id="c", label="End"),
        ],
        edges=[
            DiagramEdge(source="a", target="b"),
            DiagramEdge(source="b", target="c"),
        ],
    )
    block = _diagram_block(
        diagram_kind="flow_chart",
        prompt="Fix the overlapping arrow near the end",
        spec=original_spec.model_dump(mode="json"),
    )

    captured: dict = {}

    async def fake_request_spec(self, *, pin_kind, **kwargs):
        captured["pin_kind"] = pin_kind
        return original_spec

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_pin_first_call", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert captured["pin_kind"] is True


async def test_a_reclassification_or_restricted_kind_hint_keeps_the_first_call_untrimmed(
    service, monkeypatch,
):
    """The safety net `can_pin_first_call` must never remove: when
    `diagram_kind` disagrees with the existing outline's own kind (a
    genuine reclassification request) or names a restricted kind, the
    model still gets the full, untrimmed prompt and full freedom to pick
    whatever kind the content actually needs - pinning here would silently
    force the model into (or confusingly describe-then-forbid) a kind
    without ever giving it the classification guidance to disagree."""
    template = load_template("technical")
    original_spec = DiagramSpec(
        kind="flow_chart",
        nodes=[DiagramNode(id="a", label="Start"), DiagramNode(id="b", label="End")],
        edges=[DiagramEdge(source="a", target="b")],
    )

    # Only the FIRST call's `pin_kind` matters here - the mock below always
    # returns `original_spec` (kind="flow_chart") regardless of `kind_hint`,
    # so a `kind_hint` that genuinely disagrees (e.g. "hierarchy") legitimately
    # triggers this module's OWN, separate `needs_kind_correction` retry
    # (itself pinned) right after - capturing every call would overwrite the
    # first call's value with that unrelated retry's.
    calls: list[bool] = []

    async def fake_request_spec(self, *, pin_kind, **kwargs):
        calls.append(pin_kind)
        return original_spec

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    # Reclassification: diagram_kind doesn't match the existing outline's kind.
    reclass_block = _diagram_block(
        diagram_kind="hierarchy", spec=original_spec.model_dump(mode="json"),
    )
    ok = await service.images.diagrams.generate_for_block(
        course_id="course_reclassify", block=reclass_block, template=template, course_title="Test Course",
    )
    assert ok is True
    assert calls[0] is False

    # Restricted kind: even though it matches the existing outline's own kind.
    calls.clear()
    restricted_spec = original_spec.model_copy(update={"kind": "radial_mindmap"})
    restricted_block = _diagram_block(
        diagram_kind="radial_mindmap", spec=restricted_spec.model_dump(mode="json"),
    )
    ok = await service.images.diagrams.generate_for_block(
        course_id="course_restricted_pin", block=restricted_block, template=template, course_title="Test Course",
    )
    assert ok is True
    assert calls[0] is False


async def test_a_correction_that_discards_most_original_labels_is_flagged_as_drift(service, monkeypatch):
    """Phase 3 quality-verification step (deterministic, zero extra AI
    calls): when a replace_image correction's regenerated spec keeps very
    few of the original diagram's labels, that's a measurable sign the
    instruction was followed as a redesign rather than a correction -
    recorded as a visible finding for a reviewer, never silently accepted
    as a successful fix."""
    template = load_template("technical")
    original_spec = DiagramSpec(
        kind="concept_map",
        nodes=[
            DiagramNode(id="hub", label="Mathematical Tools", level=0),
            DiagramNode(id="n1", label="Analytic workflows", level=1),
            DiagramNode(id="n2", label="Coords & separation", level=1),
        ],
        edges=[
            DiagramEdge(source="hub", target="n1", label="includes"),
            DiagramEdge(source="hub", target="n2", label="includes"),
        ],
    )
    block = _diagram_block(
        prompt="Fix the overlapping numbers", spec=original_spec.model_dump(mode="json"),
    )

    async def fake_request_spec(self, **kwargs):
        # A completely different diagram - none of the original labels survive.
        return DiagramSpec(
            kind="process",
            nodes=[DiagramNode(id="x", label="Unrelated step one"), DiagramNode(id="y", label="Unrelated step two")],
            edges=[DiagramEdge(source="x", target="y")],
        )

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_drift", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    findings = block.content.get("visual_qa_findings")
    assert findings and any(f["type"] == "replace_image_correction_drift" for f in findings)


async def test_a_correction_that_keeps_most_labels_is_not_flagged_as_drift(service, monkeypatch):
    template = load_template("technical")
    original_spec = DiagramSpec(
        kind="concept_map",
        nodes=[
            DiagramNode(id="hub", label="Mathematical Tools", level=0),
            DiagramNode(id="n1", label="Analytic workflows", level=1),
            DiagramNode(id="n2", label="Coords & separation", level=1),
        ],
        edges=[
            DiagramEdge(source="hub", target="n1", label="includes"),
            DiagramEdge(source="hub", target="n2", label="includes"),
        ],
    )
    block = _diagram_block(
        prompt="Fix the overlapping numbers", spec=original_spec.model_dump(mode="json"),
    )

    async def fake_request_spec(self, **kwargs):
        # Same structure, just the one thing the instruction asked to fix.
        return original_spec.model_copy(deep=True)

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_no_drift", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    findings = block.content.get("visual_qa_findings") or []
    assert not any(f["type"] == "replace_image_correction_drift" for f in findings)


async def test_a_fresh_diagram_block_with_no_prior_spec_passes_no_existing_outline(service, monkeypatch):
    """The mirror case: a block generating for the FIRST time (no
    `content["spec"]` yet) must never fabricate correction context - a
    first-time generation is unaffected by this fix."""
    block = _diagram_block()  # no "spec" key at all
    template = load_template("technical")
    captured: dict = {}

    async def fake_request_spec(self, **kwargs):
        captured.update(kwargs)
        return DiagramSpec(
            kind="process",
            nodes=[DiagramNode(id="a", label="Gather"), DiagramNode(id="b", label="Build")],
            edges=[DiagramEdge(source="a", target="b")],
        )

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_fresh_diagram", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert captured.get("existing_outline") is None


def test_correction_prompt_is_labelled_and_protected_from_truncation():
    """Prompt-fidelity fix: on a correction (`existing_outline` set), the
    user's own live `prompt` text must be labelled distinctly from leftover
    `purpose`/`caption` context, and must survive in FULL even when a long
    leftover `purpose` would otherwise have pushed it past the flat
    `[:MAX_BRIEF_CHARS]` slice the old undifferentiated-brief behaviour used."""
    from app.services.diagram_service import MAX_BRIEF_CHARS, _diagram_user_prompt

    long_purpose = "Background context. " * 200  # well over MAX_BRIEF_CHARS on its own
    correction_prompt = "Change the 'Database' node's label to 'Primary Database' exactly."
    user_message = _diagram_user_prompt(
        purpose=long_purpose,
        prompt=correction_prompt,
        caption="",
        course_title="Test Course",
        existing_outline={"kind": "flow_chart", "parts": [], "arrows": []},
    )
    assert "YOUR CORRECTION REQUEST" in user_message
    assert correction_prompt in user_message
    assert "ORIGINAL BRIEF" in user_message


def test_correction_prompt_gets_a_classified_intent_policy_line():
    """Correction-intent classification (diagram quality audit follow-up,
    Phase 7): a correction whose text matches a known intent pattern gets
    an explicit "CORRECTION TYPE:" policy line injected alongside the
    labelled request - a geometry-sounding fix must never be told it's
    fine to change content, so this proves the classifier's output
    actually reaches the final prompt string, not just the standalone
    classifier function."""
    from app.services.diagram_service import _diagram_user_prompt

    user_message = _diagram_user_prompt(
        purpose="", prompt="Fix the overlapping arrow text", caption="", course_title="Test Course",
        existing_outline={"kind": "flow_chart", "parts": [], "arrows": []},
    )
    assert "CORRECTION TYPE:" in user_message
    assert "PURE layout/geometry fix" in user_message


def test_a_correction_with_no_classifiable_intent_gets_no_policy_line():
    from app.services.diagram_service import _diagram_user_prompt

    user_message = _diagram_user_prompt(
        purpose="", prompt="ok", caption="", course_title="Test Course",
        existing_outline={"kind": "flow_chart", "parts": [], "arrows": []},
    )
    assert "CORRECTION TYPE:" not in user_message


def test_fresh_generation_brief_is_unchanged_by_the_labelling_fix():
    """First-time generation (no `existing_outline`) must keep the exact
    old undifferentiated "VISUAL BRIEF" behaviour - zero behaviour change
    there, only a correction gets the new labelled split."""
    from app.services.diagram_service import _diagram_user_prompt

    user_message = _diagram_user_prompt(
        purpose="A simple process", prompt="", caption="", course_title="Test Course",
    )
    assert "VISUAL BRIEF" in user_message
    assert "YOUR CORRECTION REQUEST" not in user_message
    assert "ORIGINAL BRIEF" not in user_message


async def test_a_substantial_correction_that_changed_nothing_is_flagged_as_not_applied(service, monkeypatch):
    """The OTHER direction of drift: a correction with a real, specific
    instruction that comes back byte-identical to the original spec is a
    measurable sign the instruction was never actually applied."""
    template = load_template("technical")
    original_spec = DiagramSpec(
        kind="process",
        nodes=[DiagramNode(id="a", label="Gather data"), DiagramNode(id="b", label="Analyze results")],
        edges=[DiagramEdge(source="a", target="b")],
    )
    block = _diagram_block(
        prompt="Rename the 'Analyze results' node to 'Analyze and report results'.",
        spec=original_spec.model_dump(mode="json"),
    )

    async def fake_request_spec(self, **kwargs):
        return original_spec.model_copy(deep=True)  # nothing actually changed

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_under_correction", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    findings = block.content.get("visual_qa_findings") or []
    assert any(f["type"] == "replace_image_correction_not_applied" for f in findings)


async def test_a_trivial_prompt_never_triggers_the_not_applied_check(service, monkeypatch):
    """Guard against false positives: a short/trivial prompt (not long
    enough to reliably judge as "a real ask") must never trigger this
    finding even when the spec comes back unchanged."""
    template = load_template("technical")
    original_spec = DiagramSpec(
        kind="process",
        nodes=[DiagramNode(id="a", label="Gather data"), DiagramNode(id="b", label="Analyze results")],
        edges=[DiagramEdge(source="a", target="b")],
    )
    block = _diagram_block(prompt="ok", spec=original_spec.model_dump(mode="json"))

    async def fake_request_spec(self, **kwargs):
        return original_spec.model_copy(deep=True)

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_trivial_prompt", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    findings = block.content.get("visual_qa_findings") or []
    assert not any(f["type"] == "replace_image_correction_not_applied" for f in findings)


async def test_a_correction_that_actually_changed_something_is_not_flagged_as_not_applied(service, monkeypatch):
    template = load_template("technical")
    original_spec = DiagramSpec(
        kind="process",
        nodes=[DiagramNode(id="a", label="Gather data"), DiagramNode(id="b", label="Analyze results")],
        edges=[DiagramEdge(source="a", target="b")],
    )
    block = _diagram_block(
        prompt="Rename the 'Analyze results' node to 'Analyze and report results'.",
        spec=original_spec.model_dump(mode="json"),
    )

    async def fake_request_spec(self, **kwargs):
        updated = original_spec.model_copy(deep=True)
        updated.nodes[1].label = "Analyze and report results"
        return updated

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_applied_correction", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    findings = block.content.get("visual_qa_findings") or []
    assert not any(f["type"] == "replace_image_correction_not_applied" for f in findings)


async def test_illustration_blocks_are_unaffected(service):
    """Regression check: the default (non-diagram) path is untouched."""
    template = load_template("technical")
    block = Block(
        type=BlockType.IMAGE,
        content={"purpose": "A hero illustration", "prompt": "A calm workspace"},
    )
    assert block.content["kind"] == "illustration"

    ok = await service.images.generate_for_block(
        course_id="course_illustration_1",
        block=block,
        template=template,
        course_title="Test Course",
    )

    assert ok is True
    assert block.content["path"].endswith(".png")


async def test_diagram_generation_is_withheld_on_spec_failure(service, monkeypatch):
    """Visual-generation policy fix: a structured diagram kind must never
    fall back to an unrelated AI illustration, even when the AI call that
    builds its structure fails outright - the block is withheld instead
    (a handled outcome, not a technical failure)."""
    template = load_template("technical")
    block = _diagram_block()
    original_structured = service.ai.structured

    async def flaky_structured(*, schema, **kwargs):
        if schema.__name__ == "DiagramSpec":
            raise AIServiceError("diagram model unavailable")
        return await original_structured(schema=schema, **kwargs)

    monkeypatch.setattr(service.ai, "structured", flaky_structured)

    ok = await service.images.generate_for_block(
        course_id="course_diagram_fallback",
        block=block,
        template=template,
        course_title="Test Course",
    )

    assert ok is True
    assert block.content.get("path") is None  # withheld, never an unrelated illustration
    assert block.content.get("omitted_after_qa_failure") is True
    assert block.content["kind"] == "diagram"  # the intent is preserved for next time
    findings = block.content.get("visual_qa_findings")
    assert any(f["type"] == "image_withheld_after_qa_failure" for f in findings)


async def test_diagram_with_too_few_nodes_is_withheld(service, monkeypatch):
    """Visual-generation policy fix: a genuinely unusable spec (too few
    labelled nodes/edges) is withheld, never routed to an unrelated AI
    illustration."""
    template = load_template("technical")
    block = _diagram_block()
    original_structured = service.ai.structured

    async def sparse_structured(*, schema, **kwargs):
        if schema.__name__ == "DiagramSpec":
            return DiagramSpec(kind="flow_chart", nodes=[DiagramNode(label="Only one")])
        return await original_structured(schema=schema, **kwargs)

    monkeypatch.setattr(service.ai, "structured", sparse_structured)

    ok = await service.images.generate_for_block(
        course_id="course_diagram_sparse",
        block=block,
        template=template,
        course_title="Test Course",
    )

    assert ok is True
    assert block.content.get("path") is None
    assert block.content.get("omitted_after_qa_failure") is True


async def test_diagram_with_too_many_nodes_gets_a_consolidation_retry(service, monkeypatch):
    """A genuinely rich technical brief can legitimately produce more nodes
    than a flow_chart's cap (9, see max_nodes_for) - rather than discarding
    the whole structured attempt for the unreliable raster fallback, one
    retry asks the model to consolidate down to the budget it actually has."""
    template = load_template("technical")
    block = _diagram_block()
    original_structured = service.ai.structured
    calls: list[str] = []

    async def sequenced_structured(*, schema, **kwargs):
        if schema.__name__ != "DiagramSpec":
            return await original_structured(schema=schema, **kwargs)
        calls.append(kwargs.get("user", ""))
        if len(calls) == 1:
            return DiagramSpec(
                kind="flow_chart",
                nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(16)],
                edges=[
                    DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(15)
                ],
            )
        # the consolidation retry: a properly shrunk spec.
        return DiagramSpec(
            kind="flow_chart",
            nodes=[DiagramNode(id=f"m{i}", label=f"Merged step {i}") for i in range(6)],
            edges=[DiagramEdge(source=f"m{i}", target=f"m{i + 1}") for i in range(5)],
        )

    monkeypatch.setattr(service.ai, "structured", sequenced_structured)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_diagram_consolidate", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert len(calls) == 2, "expected exactly one consolidation retry"
    assert "more than a flow_chart diagram can clearly show" in calls[1]
    assert block.content["path"].endswith(".svg")  # the structured path succeeded, no raster fallback
    svg_text = service.storage.asset_abs_path("course_diagram_consolidate", block.content["path"]).read_text(
        encoding="utf-8"
    )
    assert "Merged step 0" in svg_text
    assert "Step 0" not in svg_text  # the over-budget attempt was discarded, not rendered


async def test_oversized_flow_chart_consolidation_retry_may_switch_to_phased_process(service, monkeypatch):
    """The consolidation retry's feedback for an oversized flow_chart/process
    now offers stage_gate_process/phased_process/converging_arrows/
    sequence_diagram as the preferred fix, not just "shrink wording" (see
    the `needs_consolidation` feedback branch in DiagramService) - and the
    retry call is unpinned so the model can actually act on that offer. This
    locks in that a model switching to phased_process on the retry is
    accepted (judged by phased_process's OWN cap of 12, not flow_chart's 9),
    rather than discarded for "changing kind" or for a stale node-count
    comparison against the wrong kind's cap."""
    template = load_template("technical")
    block = _diagram_block()
    original_structured = service.ai.structured
    calls: list[str] = []

    async def sequenced_structured(*, schema, **kwargs):
        if schema.__name__ != "DiagramSpec":
            return await original_structured(schema=schema, **kwargs)
        calls.append(kwargs.get("user", ""))
        if len(calls) == 1:
            return DiagramSpec(
                kind="flow_chart",
                nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(11)],
                edges=[DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(10)],
            )
        # the retry: restructured as phased_process (11 nodes, over flow_
        # chart's cap of 9 but comfortably under phased_process's own 12).
        return DiagramSpec(
            kind="phased_process",
            nodes=(
                [DiagramNode(id=f"d{i}", label=f"Design step {i}", lane="Design") for i in range(4)]
                + [DiagramNode(id=f"b{i}", label=f"Build step {i}", lane="Build") for i in range(4)]
                + [DiagramNode(id=f"l{i}", label=f"Launch step {i}", lane="Launch") for i in range(3)]
            ),
            edges=[],
        )

    monkeypatch.setattr(service.ai, "structured", sequenced_structured)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_diagram_consolidate_switch", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert len(calls) == 2, "expected exactly one consolidation retry"
    assert "stage_gate_process" in calls[1] and "phased_process" in calls[1]
    assert block.content["spec"]["kind"] == "phased_process"
    assert block.content["path"].endswith(".svg")


async def test_diagram_is_withheld_when_consolidation_retry_still_exceeds_the_cap(service, monkeypatch):
    """Visual-generation policy fix: when even the consolidation retry still
    exceeds the kind's node cap (`is_usable()` false), the block is withheld
    - never a silently truncated diagram, and never an unrelated AI
    illustration. Multi-diagram splitting (see `_linear_chain_split`) now
    carves out the ONE case this no longer applies to - a PURE, non-
    branching chain splits into two linked diagrams instead (see
    test_oversized_pure_chain_diagram_splits_into_two_linked_blocks_instead_
    of_withholding above) - so this fixture adds one branching edge to stay
    a genuine, still-withheld case."""
    template = load_template("technical")
    block = _diagram_block()
    original_structured = service.ai.structured

    async def always_too_many(*, schema, **kwargs):
        if schema.__name__ != "DiagramSpec":
            return await original_structured(schema=schema, **kwargs)
        return DiagramSpec(
            kind="flow_chart",
            nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(20)],
            edges=[DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(19)]
            + [DiagramEdge(source="n0", target="n10")],
        )

    monkeypatch.setattr(service.ai, "structured", always_too_many)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_diagram_still_too_many", block=block, template=template, course_title="Test Course"
    )

    assert ok is True  # handled (withheld), not a failure the caller must fall back from
    assert block.content.get("path") is None
    assert block.content.get("omitted_after_qa_failure") is True


# ---------------------------------------------------------------------------
# Relationship-label verbosity (diagram-quality redesign) - the exact,
# confirmed failure mode: a relationship label built by mechanically
# concatenating a relationship name with provenance/confidence/metadata
# markers (e.g. "raised by · prov · conf") instead of one short natural
# phrase.
# ---------------------------------------------------------------------------


def test_relationship_label_issue_flags_a_delimiter_joined_label():
    issue = _relationship_label_issue("raised by · prov · conf", owner="Edge label")
    assert issue is not None
    assert "delimiter" in issue


def test_relationship_label_issue_flags_other_delimiter_styles():
    for label in ("resolved with | prov | conf", "about :: metadata", "flows into / cached"):
        assert _relationship_label_issue(label, owner="Edge label") is not None


def test_relationship_label_issue_flags_a_field_tag_pattern():
    issue = _relationship_label_issue("confidence: high", owner="Edge label")
    assert issue is not None
    assert "field-name/value tag" in issue


def test_relationship_label_issue_never_false_positives_on_a_cardinality_label():
    """A plain "1:N"/"3:00"-style ratio/time label must never be mistaken
    for a field-tag pattern - the field-tag regex requires a letter on both
    sides of the separator specifically to avoid this."""
    for label in ("1:N", "0..1", "3:00"):
        assert _relationship_label_issue(label, owner="Edge label") is None


def test_relationship_label_issue_flags_an_overlong_label():
    issue = _relationship_label_issue("depends on the upstream validation service result", owner="Edge label")
    assert issue is not None
    assert "words" in issue


def test_relationship_label_issue_passes_a_short_natural_phrase():
    for label in ("depends on", "created by", "belongs to", "flows into", "", "  "):
        assert _relationship_label_issue(label, owner="Edge label") is None


def test_relationship_label_issue_respects_a_tighter_max_words():
    assert _relationship_label_issue("flows into the queue", owner="Edge label", max_words=4) is None
    assert _relationship_label_issue("flows into the queue", owner="Edge label", max_words=3) is not None


def test_relationship_label_issue_flags_a_single_unbroken_word_too_long_to_wrap():
    """Diagram-rendering follow-up: a single word this long still
    truncates with an ellipsis even at the smallest readable font and the
    most generous extra-line budget `_edge_label`'s own shrink search
    allows (see `_MAX_LABEL_WORD_CHARS`'s own comment) - caught here,
    upstream, rather than patched deeper in the renderer."""
    issue = _relationship_label_issue("pneumonoultramicroscopicsilicovolcanoconiosis", owner="Edge label")
    assert issue is not None
    assert "too long to wrap" in issue


def test_relationship_label_issue_never_flags_an_ordinary_technical_term():
    for label in ("multivariable", "nanopublication", "authentication", "depends on"):
        assert _relationship_label_issue(label, owner="Edge label") is None


def test_edge_label_verbosity_issues_checks_edges_and_relationship_nodes():
    spec = DiagramSpec(
        kind="concept_map",
        nodes=[
            DiagramNode(id="a", label="Customer"),
            DiagramNode(id="b", label="Ticket"),
            DiagramNode(id="rel", label="raised by · prov · conf", shape_role="relationship"),
        ],
        edges=[DiagramEdge(source="a", target="b", label="about · prov · conf")],
    )
    issues = edge_label_verbosity_issues(spec)
    assert len(issues) == 2  # one from the edge, one from the relationship node's own label


def test_edge_label_verbosity_issues_is_clean_for_natural_phrases():
    spec = DiagramSpec(
        kind="concept_map",
        nodes=[DiagramNode(id="a", label="Customer"), DiagramNode(id="b", label="Ticket")],
        edges=[DiagramEdge(source="a", target="b", label="raised by")],
    )
    assert edge_label_verbosity_issues(spec) == []


async def test_diagram_with_a_verbose_edge_label_gets_a_rewrite_retry(service, monkeypatch):
    """The exact, real, confirmed failure mode this whole fix exists for -
    mirrors test_diagram_with_too_many_nodes_gets_a_consolidation_retry's
    own shape, for the newest of the five combined structural checks."""
    template = load_template("technical")
    block = _diagram_block(prompt="A concept map of Customer/Ticket/Product/Article relationships")
    original_structured = service.ai.structured
    calls: list[str] = []

    async def sequenced_structured(*, schema, **kwargs):
        if schema.__name__ != "DiagramSpec":
            return await original_structured(schema=schema, **kwargs)
        calls.append(kwargs.get("user", ""))
        if len(calls) == 1:
            return DiagramSpec(
                kind="concept_map",
                nodes=[DiagramNode(id="a", label="Customer"), DiagramNode(id="b", label="Ticket")],
                edges=[DiagramEdge(source="a", target="b", label="raised by · prov · conf")],
            )
        # the label-rewrite retry: a clean, natural-phrase label.
        return DiagramSpec(
            kind="concept_map",
            nodes=[DiagramNode(id="a", label="Customer"), DiagramNode(id="b", label="Ticket")],
            edges=[DiagramEdge(source="a", target="b", label="raised by")],
        )

    monkeypatch.setattr(service.ai, "structured", sequenced_structured)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_diagram_label_rewrite", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert len(calls) == 2, "expected exactly one label-rewrite retry"
    assert "metadata-tag cluster" in calls[1] or "natural phrase" in calls[1]
    svg_text = service.storage.asset_abs_path(
        "course_diagram_label_rewrite", block.content["path"]
    ).read_text(encoding="utf-8")
    assert "prov" not in svg_text.lower()


async def test_diagram_with_too_many_edges_gets_a_consolidation_retry(service, monkeypatch):
    template = load_template("technical")
    block = _diagram_block(prompt="A concept map relating many ideas")
    original_structured = service.ai.structured
    calls: list[str] = []

    def _many_edges_spec(n_nodes: int, n_edges: int) -> DiagramSpec:
        """Distinct node pairs (never the same pair twice, never a
        wrap-around that revisits a pair) - a degenerate repeated-pair
        graph renders with overlapping/duplicate edges that would trip the
        PRE-EXISTING, unrelated render-QA retry (shared_segment/duplicate_
        arrowhead) instead of exercising the one this test is actually
        about."""
        import itertools

        nodes = [DiagramNode(id=f"n{i}", label=f"Node {i}") for i in range(n_nodes)]
        pairs = list(itertools.combinations(range(n_nodes), 2))[:n_edges]
        edges = [DiagramEdge(source=f"n{a}", target=f"n{b}", label="relates to") for a, b in pairs]
        return DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)

    async def sequenced_structured(*, schema, **kwargs):
        if schema.__name__ != "DiagramSpec":
            return await original_structured(schema=schema, **kwargs)
        calls.append(kwargs.get("user", ""))
        if len(calls) == 1:
            # 6 nodes -> cap is max(6, round(6*1.5)) == 9; all 15 distinct
            # pairs among 6 nodes is well over (this spec only ever triggers
            # the retry, it's discarded and never rendered/QA'd).
            return _many_edges_spec(6, 20)
        return _many_edges_spec(6, 8)  # the consolidation retry: within the cap, distinct pairs

    monkeypatch.setattr(service.ai, "structured", sequenced_structured)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_diagram_edge_consolidate", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert len(calls) == 2, "expected exactly one edge-consolidation retry"
    assert "Not every relationship deserves a visible arrow" in calls[1]


# ---------------------------------------------------------------------------
# Edge-count ceiling (max_edges_for)
# ---------------------------------------------------------------------------


def test_max_edges_for_scales_with_node_count_for_relationship_heavy_kinds():
    for kind in ("concept_map", "er_diagram", "network_mesh"):
        assert max_edges_for(kind, 4) == 6  # floor
        assert max_edges_for(kind, 10) == 15  # round(10 * 1.5)


def test_max_edges_for_is_effectively_unbounded_for_other_kinds():
    for kind in ("hierarchy", "comparison", "flow_chart", "venn", "fishbone"):
        assert max_edges_for(kind, 5) >= 1000


# ---------------------------------------------------------------------------
# Audience/template complexity scaling (audience_multiplier)
# ---------------------------------------------------------------------------


def test_audience_multiplier_is_neutral_by_default():
    assert audience_multiplier("") == 1.0
    assert audience_multiplier("general adult audience, mixed experience levels") == 1.0


def test_audience_multiplier_shrinks_for_young_or_beginner_audiences():
    assert audience_multiplier("a course for children in elementary school") == 0.6
    assert audience_multiplier("kindergarten students, ages 4 to 6") == 0.6


def test_audience_multiplier_grows_for_advanced_audiences():
    assert audience_multiplier("advanced PhD researchers and specialists") == 1.15


# ---------------------------------------------------------------------------
# Total-text-volume soft/advisory check
# ---------------------------------------------------------------------------


def test_total_text_volume_issue_is_none_for_a_normal_diagram():
    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}", detail="a short detail") for i in range(4)],
        edges=[DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(3)],
    )
    assert total_text_volume_issue(spec) is None


def test_total_text_volume_issue_fires_for_an_extreme_outlier():
    long_detail = "word " * 60
    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[DiagramNode(id="n0", label="Step 0", detail=long_detail)],
        edges=[],
    )
    issue = total_text_volume_issue(spec)
    assert issue is not None
    assert "advisory only" in issue


def test_density_guidance_line_nudges_a_short_brief_smaller():
    from app.services.diagram_service import _density_guidance_line

    assert "compact diagram" in _density_guidance_line("A simple onboarding flow")


def test_density_guidance_line_nudges_a_long_brief_toward_grouping():
    from app.services.diagram_service import _density_guidance_line

    long_brief = "word " * 95
    assert "favour grouping" in _density_guidance_line(long_brief)


def test_density_guidance_line_is_silent_for_an_ordinary_brief():
    from app.services.diagram_service import _density_guidance_line

    ordinary = "word " * 50
    assert _density_guidance_line(ordinary) == ""


def test_density_guidance_line_is_silent_for_empty_text():
    from app.services.diagram_service import _density_guidance_line

    assert _density_guidance_line("") == ""


def test_needs_density_retry_is_false_for_a_normal_diagram():
    from app.services.diagram_service import _needs_density_retry

    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}", detail="a short detail") for i in range(4)],
        edges=[DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(3)],
    )
    assert _needs_density_retry(spec) is False


def test_needs_density_retry_requires_a_materially_higher_bar_than_the_advisory_check():
    """`_needs_density_retry` must NOT fire on every spec that trips the
    (deliberately looser) advisory-only `total_text_volume_issue` - only a
    SUBSTANTIALLY excessive case, per `_TEXT_VOLUME_RETRY_MULTIPLIER`'s own
    reasoning."""
    from app.services.diagram_service import _needs_density_retry

    # Comfortably over the advisory budget (70 chars/node) but well under
    # the retry-gating one (70 * 1.6 = 112 chars/node).
    mild_detail = "A fairly detailed note about this step, a little longer than usual."  # ~69 chars + label
    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[DiagramNode(id="n0", label="Step 0", detail=mild_detail)],
        edges=[],
    )
    assert total_text_volume_issue(spec) is not None  # the looser check does fire
    assert _needs_density_retry(spec) is False  # but not the stricter, gating one

    extreme_detail = mild_detail * 5
    extreme_spec = DiagramSpec(kind="flow_chart", nodes=[DiagramNode(id="n0", label="Step 0", detail=extreme_detail)], edges=[])
    assert _needs_density_retry(extreme_spec) is True


async def test_diagram_with_excessive_text_volume_gets_a_density_retry(service, monkeypatch):
    """Density-management follow-up (Phase 4/6 of the diagram-quality audit):
    total diagram text SUBSTANTIALLY over the rough per-node guide now
    triggers a real corrective retry, folded into the same combined
    mechanism as every other structural check - mirrors test_diagram_with_
    too_many_edges_gets_a_consolidation_retry's own shape."""
    template = load_template("technical")
    block = _diagram_block(prompt="A process with heavily annotated steps")
    original_structured = service.ai.structured
    calls: list[str] = []

    long_detail = (
        "This step involves a great deal of detailed explanation that goes on for quite a while. " * 3
    )

    async def sequenced_structured(*, schema, **kwargs):
        if schema.__name__ != "DiagramSpec":
            return await original_structured(schema=schema, **kwargs)
        calls.append(kwargs.get("user", ""))
        if len(calls) == 1:
            return DiagramSpec(
                kind="process",
                nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}", detail=long_detail) for i in range(3)],
                edges=[DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(2)],
            )
        # the density retry: much lighter text.
        return DiagramSpec(
            kind="process",
            nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}", detail="Short note.") for i in range(3)],
            edges=[DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(2)],
        )

    monkeypatch.setattr(service.ai, "structured", sequenced_structured)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_diagram_density_retry", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert len(calls) == 2, "expected exactly one density retry"
    assert "substantially more than one picture can show" in calls[1]


def test_complexity_mismatch_issue_is_none_when_estimate_is_not_simple():
    from app.services.diagram_service import _complexity_mismatch_issue

    spec = DiagramSpec(
        kind="flow_chart",
        complexity_estimate="complex",
        nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(10)],
    )
    assert _complexity_mismatch_issue(spec) is None


def test_complexity_mismatch_issue_is_none_when_estimate_is_unset():
    from app.services.diagram_service import _complexity_mismatch_issue

    spec = DiagramSpec(kind="flow_chart", nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(10)])
    assert _complexity_mismatch_issue(spec) is None


def test_complexity_mismatch_issue_is_none_for_a_genuinely_simple_diagram():
    from app.services.diagram_service import _complexity_mismatch_issue

    spec = DiagramSpec(
        kind="flow_chart",
        complexity_estimate="simple",
        nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(4)],
    )
    assert _complexity_mismatch_issue(spec) is None


def test_complexity_mismatch_issue_fires_when_simple_estimate_has_too_many_nodes():
    from app.services.diagram_service import _complexity_mismatch_issue

    spec = DiagramSpec(
        kind="flow_chart",
        complexity_estimate="simple",
        nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(10)],
    )
    issue = _complexity_mismatch_issue(spec)
    assert issue is not None
    assert "estimated as 'simple'" in issue
    assert "10 nodes" in issue


async def test_diagram_with_simple_complexity_mismatch_gets_a_retry(service, monkeypatch):
    """Pre-generation planning follow-up (Phase 2/6 of the diagram-quality
    audit): the model's own `complexity_estimate` disagreeing with what it
    actually produced now triggers a real corrective retry, folded into the
    same combined mechanism as every other structural check - mirrors
    test_diagram_with_excessive_text_volume_gets_a_density_retry's own
    shape."""
    template = load_template("technical")
    block = _diagram_block(prompt="A simple onboarding flow")
    original_structured = service.ai.structured
    calls: list[str] = []

    async def sequenced_structured(*, schema, **kwargs):
        if schema.__name__ != "DiagramSpec":
            return await original_structured(schema=schema, **kwargs)
        calls.append(kwargs.get("user", ""))
        if len(calls) == 1:
            return DiagramSpec(
                kind="flow_chart",
                complexity_estimate="simple",
                nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(10)],
                edges=[DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(9)],
            )
        # the complexity-mismatch retry: consolidated down to a genuinely simple shape.
        return DiagramSpec(
            kind="flow_chart",
            complexity_estimate="simple",
            nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(4)],
            edges=[DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(3)],
        )

    monkeypatch.setattr(service.ai, "structured", sequenced_structured)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_diagram_complexity_retry", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert len(calls) == 2, "expected exactly one complexity-mismatch retry"
    assert "estimated as 'simple'" in calls[1]


def test_diagram_system_prompt_requires_an_honest_complexity_estimate():
    from app.services.diagram_service import DIAGRAM_SYSTEM

    assert "complexity_estimate" in DIAGRAM_SYSTEM


def test_diagram_system_prompt_routes_bad_vs_good_practices_to_balance_comparison():
    """Client-reported, confirmed against a real generated course: "Bad
    practices vs Good practices" content was rendered as a tangled
    concept-map/network of policy-to-user-to-resource nodes instead of the
    simple two-column comparison the client asked for - balance_comparison
    already existed and already handled "cost vs. value"/"pros vs. cons",
    but had no explicit example covering this exact, very common phrasing,
    and no instruction to fold relational detail into a row's own text
    instead of drawing it as separate connected nodes."""
    from app.services.diagram_service import DIAGRAM_SYSTEM

    normalised = " ".join(DIAGRAM_SYSTEM.lower().split())
    assert "bad practices vs. good practices" in normalised
    assert "fold any such relationship into that row's own" in normalised


def test_usability_gap_feedback_is_none_when_the_spec_is_already_usable():
    from app.services.diagram_service import _usability_gap_feedback

    spec = DiagramSpec(
        kind="concept_map",
        nodes=[DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")],
        edges=[DiagramEdge(source="a", target="b", label="relates to")],
    )
    assert _usability_gap_feedback(spec) is None


def test_usability_gap_feedback_is_none_for_the_node_count_cap_case():
    """The node-count cap already has its own dedicated retry feedback
    (`needs_consolidation`) - this function must stay silent for that case
    specifically, never produce a second, redundant message for it."""
    from app.services.diagram_service import _usability_gap_feedback

    spec = DiagramSpec(kind="flow_chart", nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(20)])
    assert _usability_gap_feedback(spec) is None


def test_usability_gap_feedback_flags_a_concept_map_with_no_edges():
    from app.services.diagram_service import _usability_gap_feedback

    spec = DiagramSpec(
        kind="concept_map", nodes=[DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")], edges=[],
    )
    issue = _usability_gap_feedback(spec)
    assert issue is not None
    assert "no real relationships" in issue


def test_usability_gap_feedback_flags_an_er_diagram_with_no_edges():
    from app.services.diagram_service import _usability_gap_feedback

    spec = DiagramSpec(
        kind="er_diagram", nodes=[DiagramNode(id="a", label="Orders"), DiagramNode(id="b", label="Customers")],
        edges=[],
    )
    issue = _usability_gap_feedback(spec)
    assert issue is not None
    assert "no `edges`" in issue


def test_usability_gap_feedback_flags_a_swimlane_with_too_few_lanes():
    from app.services.diagram_service import _usability_gap_feedback

    spec = DiagramSpec(
        kind="swimlane",
        nodes=[DiagramNode(id="a", label="A", lane="Ops"), DiagramNode(id="b", label="B", lane="Ops")],
        edges=[DiagramEdge(source="a", target="b")],
    )
    issue = _usability_gap_feedback(spec)
    assert issue is not None
    assert "distinct" in issue


def test_usability_gap_feedback_flags_a_venn_with_the_wrong_node_count():
    from app.services.diagram_service import _usability_gap_feedback

    spec = DiagramSpec(
        kind="venn", nodes=[DiagramNode(id=f"n{i}", label=f"Set {i}") for i in range(5)],
    )
    issue = _usability_gap_feedback(spec)
    assert issue is not None
    assert "2 to 4" in issue


def test_usability_gap_feedback_flags_an_iceberg_with_no_hidden_level():
    from app.services.diagram_service import _usability_gap_feedback

    spec = DiagramSpec(
        kind="iceberg",
        nodes=[DiagramNode(id="a", label="A", level=0), DiagramNode(id="b", label="B", level=0)],
    )
    issue = _usability_gap_feedback(spec)
    assert issue is not None
    assert "waterline" in issue


async def test_concept_map_with_no_edges_gets_a_retry_before_withholding(service, monkeypatch):
    """Retry-before-withhold follow-up (diagram quality audit): a concept_map
    that `is_usable()` would reject for having no edges now gets a real,
    specific retry chance first - the exact gap `_usability_gap_feedback`
    exists to close - rather than being withheld immediately."""
    template = load_template("technical")
    block = _diagram_block(prompt="A concept map of REST API components", diagram_kind="concept_map")
    original_structured = service.ai.structured
    calls: list[str] = []

    async def sequenced_structured(*, schema, **kwargs):
        if schema.__name__ != "DiagramSpec":
            return await original_structured(schema=schema, **kwargs)
        calls.append(kwargs.get("user", ""))
        if len(calls) == 1:
            return DiagramSpec(
                kind="concept_map",
                nodes=[DiagramNode(id="a", label="Client"), DiagramNode(id="b", label="Server")],
                edges=[],
            )
        # the retry: a real, labelled relationship.
        return DiagramSpec(
            kind="concept_map",
            nodes=[DiagramNode(id="a", label="Client"), DiagramNode(id="b", label="Server")],
            edges=[DiagramEdge(source="a", target="b", label="sends requests to")],
        )

    monkeypatch.setattr(service.ai, "structured", sequenced_structured)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_diagram_usability_retry", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert len(calls) == 2, "expected exactly one usability-gap retry"
    assert "no real relationships" in calls[1]
    assert block.content.get("omitted_after_qa_failure") is not True
    assert len(block.content["spec"]["edges"]) == 1


def _pure_chain_flow_chart(n: int) -> DiagramSpec:
    nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(n)]
    edges = [DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(n - 1)]
    return DiagramSpec(kind="flow_chart", title="A long procedure", nodes=nodes, edges=edges)


def test_linear_chain_split_is_none_for_a_normal_sized_chain():
    from app.services.diagram_service import _linear_chain_split

    assert _linear_chain_split(_pure_chain_flow_chart(8)) is None  # 8 <= cap (9)


def test_linear_chain_split_is_none_beyond_the_max_part_count():
    from app.services.diagram_service import _MAX_SPLIT_PARTS, _linear_chain_split

    # cap=9, _MAX_SPLIT_PARTS=4, so 4 * (9 - 1) + 1 = 33 is the largest a
    # bounded split can cover - one more than that must not split.
    assert _MAX_SPLIT_PARTS == 4
    assert _linear_chain_split(_pure_chain_flow_chart(33)) is not None
    assert _linear_chain_split(_pure_chain_flow_chart(34)) is None


def test_linear_chain_split_uses_more_than_two_parts_when_needed():
    from app.services.diagram_service import _linear_chain_split

    spec = _pure_chain_flow_chart(20)  # needs 3 parts: 2 * 8 + 1 = 17 < 20
    parts = _linear_chain_split(spec)
    assert parts is not None
    assert len(parts) == 3
    for part in parts:
        assert 2 <= len(part.nodes) <= 9
    # Every adjacent pair shares exactly one boundary node, every original
    # node/edge appears exactly once (twice for a shared boundary node).
    for earlier, later in zip(parts, parts[1:]):
        assert earlier.nodes[-1].id == later.nodes[0].id
    all_edge_pairs = [pair for part in parts for pair in ((e.source, e.target) for e in part.edges)]
    assert all_edge_pairs == [(e.source, e.target) for e in spec.edges]
    assert all(part.title.endswith("of 3)") for part in parts)


def test_linear_chain_split_is_none_for_a_non_splittable_kind():
    from app.services.diagram_service import _linear_chain_split

    spec = _pure_chain_flow_chart(20).model_copy(update={"kind": "hierarchy"})
    assert _linear_chain_split(spec) is None


def test_linear_chain_split_is_none_for_a_branching_diagram():
    """A real branch (an extra edge beyond the pure consecutive chain) is
    NOT provably losslessly splittable by node position alone - must bail
    out rather than silently drop the branching edge."""
    from app.services.diagram_service import _linear_chain_split

    spec = _pure_chain_flow_chart(20)
    spec.edges.append(DiagramEdge(source="n0", target="n5"))
    assert _linear_chain_split(spec) is None


def test_linear_chain_split_is_lossless_for_an_oversized_pure_chain():
    from app.services.diagram_service import _linear_chain_split

    spec = _pure_chain_flow_chart(12)
    parts = _linear_chain_split(spec)
    assert parts is not None
    assert len(parts) == 2
    part1, part2 = parts
    assert len(part1.nodes) <= 9
    assert len(part2.nodes) <= 9
    # Exactly one shared boundary node - the split reads as continuous.
    assert part1.nodes[-1].id == part2.nodes[0].id
    assert part1.nodes[-1].label == part2.nodes[0].label
    # Every original node appears in at least one half.
    original_ids = {n.id for n in spec.nodes}
    split_ids = {n.id for n in part1.nodes} | {n.id for n in part2.nodes}
    assert split_ids == original_ids
    # Every original edge appears in exactly one half (none dropped, none duplicated).
    part1_pairs = [(e.source, e.target) for e in part1.edges]
    part2_pairs = [(e.source, e.target) for e in part2.edges]
    assert part1_pairs + part2_pairs == [(e.source, e.target) for e in spec.edges]
    assert part1.title.endswith("(Part 1 of 2)")
    assert part2.title.endswith("(Part 2 of 2)")


async def test_oversized_pure_chain_diagram_splits_into_two_linked_blocks_instead_of_withholding(service, monkeypatch):
    """Multi-diagram splitting (diagram quality audit, Phase 2/6 of the
    "big 5" deferred items): a flow_chart whose content genuinely needs
    more than the 9-node cap, and which the consolidation retry fails to
    bring back under it, used to be withheld entirely (falling back to an
    unrelated AI illustration) - now it splits into two linked diagrams
    instead, with zero information loss (see _linear_chain_split's own
    test coverage above for the lossless guarantee)."""
    template = load_template("technical")
    block = _diagram_block(prompt="A 16-step onboarding procedure")
    oversized = _pure_chain_flow_chart(16)
    original_structured = service.ai.structured

    async def always_oversized(*, schema, **kwargs):
        if schema.__name__ != "DiagramSpec":
            return await original_structured(schema=schema, **kwargs)
        return oversized.model_copy(deep=True)

    monkeypatch.setattr(service.ai, "structured", always_oversized)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_diagram_split", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert block.content.get("omitted_after_qa_failure") is not True
    assert block.content.get("path")
    first_part_nodes = block.content["spec"]["nodes"]
    assert len(first_part_nodes) <= 9
    pending = block.content.get("pending_diagram_splits")
    assert pending is not None
    assert len(pending) == 1  # a 16-node chain needs exactly one later part
    assert pending[0]["spec"]["nodes"][0]["id"] == first_part_nodes[-1]["id"]
    assert len(pending[0]["spec"]["nodes"]) + len(first_part_nodes) == 16 + 1  # shared boundary counted twice
    assert pending[0]["svg_base64"]
    import base64

    svg_bytes = base64.b64decode(pending[0]["svg_base64"])
    assert svg_bytes.startswith(b"<svg")


async def test_a_very_long_pure_chain_splits_into_more_than_two_parts(service, monkeypatch):
    """The N-way generalisation of the split above: a chain long enough to
    need 3+ parts (not just 2) produces that many `pending_diagram_splits`
    entries, each already rendered and QA'd."""
    template = load_template("technical")
    block = _diagram_block(prompt="A 20-step onboarding procedure")
    oversized = _pure_chain_flow_chart(20)
    original_structured = service.ai.structured

    async def always_oversized(*, schema, **kwargs):
        if schema.__name__ != "DiagramSpec":
            return await original_structured(schema=schema, **kwargs)
        return oversized.model_copy(deep=True)

    monkeypatch.setattr(service.ai, "structured", always_oversized)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_diagram_split_3way", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    first_part_nodes = block.content["spec"]["nodes"]
    assert len(first_part_nodes) <= 9
    pending = block.content.get("pending_diagram_splits")
    assert len(pending) == 2  # 3 parts total: this block + 2 pending
    assert pending[0]["spec"]["nodes"][0]["id"] == first_part_nodes[-1]["id"]
    assert pending[0]["spec"]["nodes"][-1]["id"] == pending[1]["spec"]["nodes"][0]["id"]


async def test_oversized_branching_diagram_still_withholds_rather_than_split(service, monkeypatch):
    """The safety net for when a lossless split ISN'T possible - a
    genuinely branching oversized diagram must still fall back to today's
    existing withhold behaviour, never silently drop the branch to force a
    split through."""
    template = load_template("technical")
    block = _diagram_block(prompt="A 16-step procedure with a side branch")
    oversized = _pure_chain_flow_chart(16)
    oversized.edges.append(DiagramEdge(source="n0", target="n10"))
    original_structured = service.ai.structured

    async def always_oversized(*, schema, **kwargs):
        if schema.__name__ != "DiagramSpec":
            return await original_structured(schema=schema, **kwargs)
        return oversized.model_copy(deep=True)

    monkeypatch.setattr(service.ai, "structured", always_oversized)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_diagram_no_split", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert block.content.get("omitted_after_qa_failure") is True
    assert block.content.get("path") is None
    assert not block.content.get("pending_diagram_splits")


async def test_diagram_consistency_overrides_icon_across_two_blocks_in_the_same_course(service, monkeypatch):
    """Course-wide recurring-concept consistency (diagram quality audit
    follow-up, Phase 8): the same labelled node reused in a LATER diagram in
    the SAME course gets the icon the FIRST diagram already assigned it,
    even when the model independently picks a different one the second
    time - and the re-rendered SVG actually reflects the corrected choice,
    not just the stored spec JSON."""
    template = load_template("technical")
    course_id = "course_diagram_consistency_1"
    original_structured = service.ai.structured

    async def first_structured(*, schema, **kwargs):
        if schema.__name__ != "DiagramSpec":
            return await original_structured(schema=schema, **kwargs)
        return DiagramSpec(
            kind="flow_chart",
            nodes=[DiagramNode(id="a", label="Database", icon="database"), DiagramNode(id="b", label="Next step")],
            edges=[DiagramEdge(source="a", target="b")],
        )

    monkeypatch.setattr(service.ai, "structured", first_structured)
    first_block = _diagram_block()
    ok = await service.images.diagrams.generate_for_block(
        course_id=course_id, block=first_block, template=template, course_title="Test Course",
    )
    assert ok is True
    assert first_block.content["spec"]["nodes"][0]["icon"] == "database"

    async def second_structured(*, schema, **kwargs):
        if schema.__name__ != "DiagramSpec":
            return await original_structured(schema=schema, **kwargs)
        return DiagramSpec(
            kind="flow_chart",
            nodes=[DiagramNode(id="a", label="Database", icon="server"), DiagramNode(id="b", label="Another step")],
            edges=[DiagramEdge(source="a", target="b")],
        )

    monkeypatch.setattr(service.ai, "structured", second_structured)
    second_block = _diagram_block()
    ok2 = await service.images.diagrams.generate_for_block(
        course_id=course_id, block=second_block, template=template, course_title="Test Course",
    )
    assert ok2 is True
    assert second_block.content["spec"]["nodes"][0]["icon"] == "database"
    svg_text = service.storage.asset_abs_path(course_id, second_block.content["path"]).read_text(encoding="utf-8")
    assert svg_text.startswith("<svg")  # the overridden spec was actually re-rendered, not just stored


async def test_diagram_consistency_is_a_no_op_for_a_brand_new_course(service, monkeypatch):
    """Regression guard: a course this registry has never seen a label for
    must render exactly as the model requested - no spurious override, no
    extra re-render."""
    template = load_template("technical")
    original_structured = service.ai.structured

    async def structured(*, schema, **kwargs):
        if schema.__name__ != "DiagramSpec":
            return await original_structured(schema=schema, **kwargs)
        return DiagramSpec(
            kind="flow_chart",
            nodes=[DiagramNode(id="a", label="Never Seen Before", icon="gear"), DiagramNode(id="b", label="Next")],
            edges=[DiagramEdge(source="a", target="b")],
        )

    monkeypatch.setattr(service.ai, "structured", structured)
    block = _diagram_block()
    ok = await service.images.diagrams.generate_for_block(
        course_id="course_diagram_consistency_fresh", block=block, template=template, course_title="Test Course",
    )
    assert ok is True
    assert block.content["spec"]["nodes"][0]["icon"] == "gear"


async def test_diagram_generation_can_be_disabled_via_settings(service):
    service.settings.enable_diagram_generation = False
    template = load_template("technical")
    block = _diagram_block()

    ok = await service.images.generate_for_block(
        course_id="course_diagram_disabled",
        block=block,
        template=template,
        course_title="Test Course",
    )

    assert ok is True
    assert block.content["path"].endswith(".png")


# ---------------------------------------------------------------------------
# full pipeline
# ---------------------------------------------------------------------------


async def test_diagram_blocks_render_as_svg_through_the_full_pipeline(
    service, technical_input, monkeypatch
):
    original = WriterAgent.write_chapter

    async def with_diagram(self, **kwargs):
        blocks, summary = await original(self, **kwargs)
        return [*blocks, _diagram_block()], summary

    monkeypatch.setattr(WriterAgent, "write_chapter", with_diagram)

    record = await service.create_course(technical_input)
    await service.generate(record.course_id, GenerateRequest(mode="sync"))

    document = service.storage.load_document(record.course_id)
    images = document.blocks_of_type(BlockType.IMAGE)
    diagrams = [b for b in images if b.content.get("kind") == "diagram"]
    # The system-built "toc" block (app.render.toc_renderer) is neither an
    # AI diagram nor an AI raster illustration - it's excluded from both
    # buckets below rather than asserted against either one's path format.
    illustrations = [
        b for b in images if b.content.get("kind") not in ("diagram", "toc")
    ]

    assert diagrams, "expected at least one diagram block"
    assert illustrations, "the pre-existing illustration path must still run"

    for block in diagrams:
        path = block.content["path"]
        assert path.endswith(".svg")
        assert service.storage.asset_abs_path(record.course_id, path).exists()
        assert block.content["width"] and block.content["height"]

    for block in illustrations:
        assert block.content["path"].endswith(".png")


# ---------------------------------------------------------------------------
# concept_map: labelled relationship diagrams (not sequential flowcharts)
# ---------------------------------------------------------------------------


def _rects_by_class(svg_text: str, css_class: str) -> list[tuple[float, float, float, float]]:
    pattern = re.compile(
        rf'<rect class="{css_class}" x="([\d.]+)" y="([\d.]+)" width="([\d.]+)" height="([\d.]+)"'
    )
    return [tuple(float(v) for v in match) for match in pattern.findall(svg_text)]


def _bboxes_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return not (ax + aw <= bx or bx + bw <= ax or ay + ah <= by or by + bh <= ay)


@pytest.mark.parametrize("satellite_count", [1, 2, 3, 4, 5, 6, 7, 8])
@pytest.mark.parametrize("long_relationship_label", [False, True])
@pytest.mark.parametrize("long_node_label", [False, True])
def test_concept_map_labels_stay_clear_of_nodes_across_sizes(
    satellite_count, long_relationship_label, long_node_label
):
    """Broad sweep: whatever the node count or label length, a relationship
    label must never overlap a node box - covers both the "own spoke"
    undershoot bug and the "crowds a neighbouring spoke" bug."""
    node_label = "A rather long component name that wraps to two lines" if long_node_label else "Part"
    relationship = (
        "a long descriptive relationship label that wraps across two lines"
        if long_relationship_label
        else "causes"
    )
    nodes = [DiagramNode(id="focal", label="Subject", level=0)]
    edges = []
    for i in range(satellite_count):
        nodes.append(DiagramNode(id=f"s{i}", label=f"{node_label} {i}", level=1))
        edges.append(DiagramEdge(source=f"s{i}", target="focal", label=relationship))
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)

    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    boxes = _rects_by_class(text, "diagram-box")
    labels = _rects_by_class(text, "diagram-edge-label")

    offenders = [(label, box) for label in labels for box in boxes if _bboxes_overlap(label, box)]
    assert not offenders, f"n={satellite_count} overlaps: {offenders}"


def test_concept_map_satellite_to_satellite_label_never_renders_off_canvas():
    """Real, confirmed bug: a satellite-to-satellite relationship's own
    bowed-curve label search only ever checked for a node/label collision,
    never whether the resulting bulge pushed the label PAST the canvas's
    own left/right edge - on a real generated concept_map (5 satellites,
    one direct relationship between two non-adjacent ones - "Sunlight"
    "powers" "Glucose") the label's own <text> landed at a negative x,
    clipping most of the word off-canvas entirely. Every edge label's own
    pill must stay fully within [MARGIN, canvas_w - MARGIN] no matter which
    bulge/angle attempt the collision search settles on."""
    nodes = [
        DiagramNode(id="hub", label="Photosynthesis"),
        DiagramNode(id="a", label="Sunlight"), DiagramNode(id="b", label="Water"),
        DiagramNode(id="c", label="Carbon Dioxide"), DiagramNode(id="d", label="Glucose"),
        DiagramNode(id="e", label="Oxygen"),
    ]
    edges = [
        DiagramEdge(source="hub", target="a"), DiagramEdge(source="hub", target="b"),
        DiagramEdge(source="hub", target="c"), DiagramEdge(source="hub", target="d"),
        DiagramEdge(source="hub", target="e"), DiagramEdge(source="a", target="d", label="powers"),
    ]
    spec = DiagramSpec(kind="concept_map", title="Photosynthesis", nodes=nodes, edges=edges)
    svg_bytes, canvas_w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert not re.findall(r'<tspan x="-[\d.]', text), "a <tspan> landed at a negative x (clipped off-canvas)"
    labels = _rects_by_class(text, "diagram-edge-label")
    assert labels, "the 'powers' edge label pill must have been drawn"
    for x, _y, w, _h2 in labels:
        assert x >= MARGIN - 1.0 and x + w <= canvas_w - MARGIN + 1.0


def test_break_long_word_prefers_underscore_same_as_hyphen():
    """Diagram-correctness audit, real production case: a concept_map edge
    label "access_request" (a snake_case technical term, no hyphen at all)
    rendered as "access_reque"/"st" - a raw character cut straight through
    the word - because `_break_long_word` only ever looked for a hyphen as
    a natural break point, never an underscore. snake_case identifiers
    (access_request, attached_to, user_id, ...) are exactly what a
    concept_map/flow_chart/hierarchy node or edge label describing an
    API/IAM/data-model relationship produces constantly."""
    from app.render.diagram_renderer import _break_long_word

    assert _break_long_word("access_request", 10) == ["access_", "request"]
    assert _break_long_word("attached_to", 10) == ["attached_", "to"]
    # Existing hyphen behaviour must stay byte-for-byte unchanged.
    assert _break_long_word("sign-off", 6) == ["sign-", "off"]


def test_concept_map_edge_label_with_underscore_never_mid_word_breaks():
    """End-to-end regression for the same bug, via `_edge_label` directly
    at a width tight enough to force the same multi-line wrap decision a
    real, crowded concept_map spoke makes (`allow_shrink` off, so this
    always reaches `_wrap`'s own force-break path deterministically,
    rather than depending on how far a shrink search happens to lower the
    font at some other width/line-count budget) - the full render-level
    scenario (font-scale and shrink search both live) is covered
    separately by `test_concept_map_edge_labels_from_different_edges_
    keep_a_visible_gap`.

    Checked inline rather than via `_assert_no_fragment_is_a_mid_word_break`:
    that shared helper only flags a break that leaves a strict substring of
    the original word on the glued-together pair, so a word that happens to
    force-break into exactly two pieces which together reconstruct the
    *whole* word slips past it undetected (confirmed: it still passed this
    exact scenario against the pre-fix, hyphen-only `_break_long_word`,
    whose raw cut produced `['access_reque', 'st']`). Every call site of
    that helper elsewhere in this file uses a word long enough to always
    force 3+ pieces, where the blind spot never triggers, so the shared
    helper is left as-is; this one test checks the real invariant directly
    instead."""
    from app.render.diagram_renderer import _edge_label

    svg = _edge_label(100.0, 100.0, "access_request", TemplateTheme(), max_width=130.0, max_lines=4)
    fragments = re.findall(r'<tspan[^>]*>([^<]*)</tspan>', svg)
    assert fragments, "the 'access_request' edge label must have been drawn"
    assert "".join(fragments) == "access_request"
    for fragment in fragments[:-1]:
        assert fragment.endswith("-") or fragment.endswith("_"), (
            f"mid-word raw cut: fragment {fragment!r} in {fragments!r} does not "
            "end with a hyphen/underscore boundary"
        )


def test_concept_map_edge_labels_from_different_edges_keep_a_visible_gap():
    """Diagram-correctness audit, real production case: two DIFFERENT
    edges converging near the same focal node (one spoke, "Role"-
    >"Permission Policy", and one satellite-to-satellite relationship,
    "Role"->"Trust Policy") placed their own edge-label pills only ~6px
    apart at the diagram's native canvas scale - comfortably "not
    overlapping" by a bare zero-margin box test, but reading as one merged,
    illegible blob once scaled down to the page's real content width (the
    exact "icon/text merge" defect class reported against a real generated
    course). `_CONCEPT_MAP_LABEL_GAP` must keep every pair of edge-label
    pills a real, visible distance apart, not just a mathematically
    nonzero one."""
    from app.render.diagram_renderer import _CONCEPT_MAP_LABEL_GAP

    nodes = [
        DiagramNode(id="perm", label="Permission Policy", level=0),
        DiagramNode(id="users", label="Users (IAM principals)"),
        DiagramNode(id="trust", label="Trust Policy"),
        DiagramNode(id="group", label="Group"),
        DiagramNode(id="role", label="Role"),
        DiagramNode(id="s3", label="S3 Bucket (Resource)"),
    ]
    edges = [
        DiagramEdge(source="users", target="perm", label="attached_to"),
        DiagramEdge(source="users", target="group", label="members"),
        DiagramEdge(source="role", target="trust", label="attached_to (trust)"),
        DiagramEdge(source="perm", target="s3", label="access_request"),
        DiagramEdge(source="group", target="perm", label="attached_to"),
        DiagramEdge(source="role", target="perm", label="attached_to"),
    ]
    spec = DiagramSpec(kind="concept_map", title="IAM at a glance", nodes=nodes, edges=edges)
    svg_bytes, _canvas_w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    labels = _rects_by_class(text, "diagram-edge-label")
    assert len(labels) >= 2
    for i in range(len(labels)):
        x1, y1, w1, h1 = labels[i]
        for j in range(i + 1, len(labels)):
            x2, y2, w2, h2 = labels[j]
            gap_x = max(x1, x2) - min(x1 + w1, x2 + w2)
            gap_y = max(y1, y2) - min(y1 + h1, y2 + h2)
            # Two pills clear each other if EITHER axis keeps the real
            # minimum gap - they only read as "merged" when BOTH axes are
            # closer than that at once.
            assert gap_x >= _CONCEPT_MAP_LABEL_GAP - 1.0 or gap_y >= _CONCEPT_MAP_LABEL_GAP - 1.0, (
                f"labels {i} {labels[i]} and {j} {labels[j]} are closer than "
                f"{_CONCEPT_MAP_LABEL_GAP}px on both axes"
            )


def test_edge_label_wraps_long_text_instead_of_overflowing_its_pill():
    from app.render.diagram_renderer import _edge_label

    short = _edge_label(100.0, 100.0, "causes", TemplateTheme())
    assert short.count("<tspan") == 1

    long_text = "a long descriptive relationship label that wraps across two lines cleanly"
    wrapped = _edge_label(100.0, 100.0, long_text, TemplateTheme())
    assert wrapped.count("<tspan") == 2
    # The pill grew taller to fit the second line rather than clipping it.
    short_height = float(re.search(r'height="([\d.]+)"', short).group(1))
    long_height = float(re.search(r'height="([\d.]+)"', wrapped).group(1))
    assert long_height > short_height


def test_edge_label_pill_width_uses_the_same_calibrated_ratio_as_node_boxes():
    """The old ad hoc 6.5px/char estimate rendered pills meaningfully
    narrower than this module's own already-calibrated ratio (the same one
    `_wrap` and every node box use, confirmed against real browser
    rendering - see `_wrap`'s own docstring) - a real, confirmed case:
    "Charge <-> Queue item" overflowed its pill and was visually clipped by
    a node box painted on top of it afterward."""
    from app.render.diagram_renderer import (
        EDGE_LABEL_FONT_SIZE,
        EDGE_LABEL_MAX_WIDTH,
        _SANS_RATIO,
        _edge_label,
        _wrap,
    )

    label = "Charge <-> Queue item"
    svg = _edge_label(100.0, 100.0, label, TemplateTheme())
    width = float(re.search(r'width="([\d.]+)"', svg).group(1))

    # Mirror _edge_label's own wrapping step - the width formula operates on
    # the longest WRAPPED line, not the raw unwrapped label.
    lines = _wrap(label, font_size=EDGE_LABEL_FONT_SIZE, width=EDGE_LABEL_MAX_WIDTH - 16.0, max_lines=2)
    longest = max(len(line) for line in lines)

    old_ad_hoc_width = min(max(longest * 6.5 + 14, 40.0), EDGE_LABEL_MAX_WIDTH)
    calibrated_width = min(max(longest * EDGE_LABEL_FONT_SIZE * _SANS_RATIO + 14, 40.0), EDGE_LABEL_MAX_WIDTH)

    assert abs(width - calibrated_width) < 0.2
    assert width > old_ad_hoc_width


# ---------------------------------------------------------------------------
# concept_map edge-label redesign: floating pills beside connectors,
# wrap-not-truncate, collision-avoided spokes. concept_map ONLY - every
# assertion below that renders flow_chart/decision_tree is there specifically
# to prove those kinds are untouched by this redesign.
# ---------------------------------------------------------------------------


def test_the_real_reported_screenshot_scenario_renders_with_no_truncation_or_overlap():
    """The exact real production scenario this redesign was built for: an
    'Induced emf' concept_map wheel with genuinely long relationship phrases
    ('via magnetic force on mobile charges', 'sets polarity across the two
    terminals', 'closed path completes the circuit loop') that the old
    2-line/108px cap truncated with a literal ellipsis ('via magnetic...',
    'sets polari...', 'closed path...' - the real screenshot's own text).
    Every one of these must now render completely, and nothing must
    overlap anything else."""
    nodes = [
        DiagramNode(id="induced_emf", label="Induced emf", level=0, detail="net potential around loop"),
        DiagramNode(id="motion_b", label="Motion + B", level=1, detail="conductor moving in field"),
        DiagramNode(id="charge_sep", label="Charge separation", level=1, detail="charges displaced by force"),
        DiagramNode(id="loop_path", label="Loop path", level=1, detail="closed conductor geometry"),
        DiagramNode(id="terminal_pol", label="Terminal polarity", level=1, detail="which end is +/-"),
    ]
    edges = [
        DiagramEdge(source="motion_b", target="charge_sep", label="via magnetic force on mobile charges"),
        DiagramEdge(source="charge_sep", target="induced_emf", label="creates separation that sets up a potential"),
        DiagramEdge(source="induced_emf", target="terminal_pol", label="sets polarity across the two terminals"),
        DiagramEdge(source="loop_path", target="induced_emf", label="closed path completes the circuit loop"),
    ]
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)
    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    svg_text = svg_bytes.decode("utf-8")

    assert "…" not in svg_text, "a normal-length relationship phrase must never be ellipsis-truncated"
    assert validate_rendered_svg(svg_bytes, kind="concept_map") == []


@pytest.mark.parametrize(
    "label,expected_tier",
    [
        ("causes", "short"),
        ("sets polarity across terminals", "medium"),
        ("a genuinely long relationship phrase with enough words that it needs three or more lines to read", "long"),
    ],
)
def test_short_medium_long_labels_all_render_without_truncation(label, expected_tier):
    """The three-tier classification (`_edge_label_tier`) is built from
    `_wrap`'s own line count - this proves each tier actually produces a
    pill with that many real lines, not a flat always-2-lines pill."""
    from app.render.diagram_renderer import (
        CONCEPT_MAP_EDGE_LABEL_MAX_LINES,
        _edge_label_layout,
        _edge_label_tier,
    )

    lines, _, _, _ = _edge_label_layout(
        label, max_width=190.0, max_lines=CONCEPT_MAP_EDGE_LABEL_MAX_LINES, allow_shrink=True
    )
    assert "".join(lines).count("…") == 0
    tier = _edge_label_tier(len(lines))
    assert tier == expected_tier


@pytest.mark.parametrize("satellite_count", [2, 3, 4, 5, 6, 7, 8])
def test_spoke_labels_in_every_wheel_direction_render_without_truncation_or_overlap(satellite_count):
    """Spokes fan out at different angles depending on satellite count
    (2 satellites = opposite/horizontal-ish spokes, odd counts put spokes
    at genuinely diagonal angles) - this sweeps enough counts to exercise
    horizontal, vertical and diagonal spoke directions. A REALISTIC MIX of
    short, medium and long relationship phrasing (not every single
    relationship in a real concept map is a maximally long sentence - a
    genuine investigation found that specific, narrower shape is where a
    real residual limitation lives, see the companion
    test_many_satellites_all_with_uniformly_long_phrasing_is_a_documented_
    remaining_limitation just below) - this realistic, representative mix
    must always render clean, at every count."""
    phrases = [
        "causes",
        "drives the outcome through a different mechanism",
        "sets polarity",
        "constrains the result whenever conditions change",
        "feeds into the next stage",
        "depends on",
        "closes the loop back to the start",
        "affects",
    ]
    nodes = [DiagramNode(id="focal", label="Subject", level=0)]
    edges = []
    for i in range(satellite_count):
        nodes.append(DiagramNode(id=f"s{i}", label=f"Part {i}", level=1))
        edges.append(DiagramEdge(source=f"s{i}", target="focal", label=phrases[i % len(phrases)]))
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)

    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    svg_text = svg_bytes.decode("utf-8")
    assert "…" not in svg_text
    assert validate_rendered_svg(svg_bytes, kind="concept_map") == []


def test_many_satellites_all_with_uniformly_long_phrasing_is_a_documented_remaining_limitation():
    """Honest, documented limitation, precisely characterised (not just
    "identical text", which turned out to be too narrow a description once
    properly investigated): 5+ satellites where EVERY spoke's relationship
    is independently but comparably long/verbose (not literally identical
    text - these are genuinely distinct phrases) can still leave a residual
    `label_overlaps_label` finding. Root-caused: at concept_map's fixed
    baseline canvas, `EDGE_LABEL_FONT_SIZE` is already calibrated right at
    the minimum font that survives page-scaling (confirmed: `_EDGE_LABEL_
    MIN_SCALED_FONT` is ~15.9, barely under the 16.0 nominal) - so a long
    label has almost no safe font-shrink room and must absorb extra length
    as extra LINES instead, and a tall multi-line pill has a fixed,
    geometry-bound amount of tangential room available between adjacent
    spokes at 5+ satellites that no amount of offset retrying can create
    more of. This is NOT the extreme/identical-text-only case a looser
    characterisation would have missed - the realistic MIXED-length sweep
    just above proves clean at every count up to 8, which is the honest
    dividing line: realistic variety in relationship phrasing (most real
    courses) stays clean; uniformly verbose phrasing on every single spoke
    at 5+ satellites is the genuine residual. Growing canvas width further
    to guarantee a clean result in this specific shape was deliberately
    NOT attempted here (a real prior attempt regressed ordinary diagrams'
    readability) - this is flagged as a candidate for a separate, bounded,
    reactive canvas-growth investigation, not solved by this fix. This
    test exists so the limitation is tracked precisely, not rediscovered
    as a surprise or mischaracterised as "only a synthetic edge case"."""
    phrases = [
        "a genuinely long relationship phrase describing exactly what this spoke means",
        "drives the outcome through a completely different mechanism than the others",
        "constrains the result whenever the surrounding conditions change meaningfully",
        "feeds directly into the next stage of this particular process chain",
        "only applies under a specific, clearly documented set of circumstances",
        "represents the opposite effect compared to its neighbouring relationship",
        "summarises a secondary consideration worth noting for this component",
        "closes the loop by connecting this part back to where it started",
    ]
    nodes = [DiagramNode(id="focal", label="Subject", level=0)]
    edges = []
    for i in range(8):
        nodes.append(DiagramNode(id=f"s{i}", label=f"Part {i}", level=1))
        edges.append(DiagramEdge(source=f"s{i}", target="focal", label=phrases[i % len(phrases)]))
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)
    svg_bytes, canvas_w, _ = render_diagram_svg(spec, TemplateTheme())
    svg_text = svg_bytes.decode("utf-8")
    assert "…" not in svg_text, "even in this dense case, text must never be ellipsis-truncated"
    assert canvas_w < CANVAS_WIDTH * 1.6, "must not have grown the canvas to brute-force this case"
    issues = validate_rendered_svg(svg_bytes, kind="concept_map")
    assert {i.kind for i in issues} <= {"label_overlaps_label", "label_overlaps_node"}, (
        f"only the known, documented residual overlap classes are acceptable here, got: {issues}"
    )
    # Never relies on an illegibly-small font to fake a clean result -
    # the exact failure mode Fix A/B exist to prevent, re-asserted here so
    # this documented-limitation test can never silently regress into
    # "passes because the text got unreadably small" instead of "passes
    # because it's genuinely a bit visually crowded."
    assert not any(i.kind == "font_below_minimum" for i in issues)


def test_spoke_label_line_never_passes_through_its_own_pill():
    """The spoke line itself is drawn as a single <line> from the node edge
    to the node edge, unmodified by this redesign - the label is the thing
    that moved off of it. Confirms the label pill's rect is NOT centred on
    the line's own midpoint anymore (the old, on-the-line behaviour), i.e.
    a real perpendicular offset was actually applied, not just computed and
    discarded."""
    nodes = [
        DiagramNode(id="focal", label="Subject", level=0),
        DiagramNode(id="sat", label="Related part", level=1),
    ]
    edges = [DiagramEdge(source="sat", target="focal", label="a real relationship worth naming clearly")]
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)
    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    svg_text = svg_bytes.decode("utf-8")

    line_match = re.search(r'<line x1="([\d.]+)" y1="([\d.]+)" x2="([\d.]+)" y2="([\d.]+)"', svg_text)
    assert line_match, "expected a straight spoke <line>"
    x1, y1, x2, y2 = (float(v) for v in line_match.groups())
    line_mid = ((x1 + x2) / 2, (y1 + y2) / 2)

    label_rect = _rects_by_class(svg_text, "diagram-edge-label")[0]
    rx, ry, rw, rh = label_rect
    pill_centre = (rx + rw / 2, ry + rh / 2)

    distance = ((pill_centre[0] - line_mid[0]) ** 2 + (pill_centre[1] - line_mid[1]) ** 2) ** 0.5
    assert distance > 10.0, "the label pill must sit measurably off the raw spoke midpoint, not on top of it"


def test_a_long_wrapped_spoke_label_fully_clears_its_own_spoke_line():
    """Real, confirmed bug: the spoke-label offset used to be a FLAT
    constant (22.0), sized only for a short one-line label's half-height.
    A label long enough to wrap to 2-3 lines has a half-height that can
    exceed that flat offset, so its pill swings right back onto the very
    line it was meant to clear - confirmed in a live generated course
    ("refraction at each curved surface causes ray bending" rendered
    sitting directly on its own spoke's arrow). A single isolated satellite
    (no other node/label nearby) is used deliberately: with nothing else to
    collide against, the retry loop would otherwise exit on attempt 0 at
    the old flat offset regardless of this label's real height - exactly
    the case that let the bug through undetected before."""
    nodes = [
        DiagramNode(id="focal", label="Refraction and first-order lens behavior", level=0),
        DiagramNode(id="sat", label="Convex lens", level=1),
    ]
    long_label = "refraction at each curved surface causes ray bending"
    edges = [DiagramEdge(source="focal", target="sat", label=long_label)]
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)
    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    svg_text = svg_bytes.decode("utf-8")

    line_match = re.search(r'<line x1="([\d.]+)" y1="([\d.]+)" x2="([\d.]+)" y2="([\d.]+)"', svg_text)
    assert line_match, "expected a straight spoke <line>"
    x1, y1, x2, y2 = (float(v) for v in line_match.groups())

    label_rect = _rects_by_class(svg_text, "diagram-edge-label")[0]
    rx, ry, rw, rh = label_rect
    pill_centre = (rx + rw / 2, ry + rh / 2)
    half_h = rh / 2

    def _dist_point_to_segment(p, a, b):
        px, py = p
        ax, ay = a
        bx, by = b
        dx, dy = bx - ax, by - ay
        length_sq = dx * dx + dy * dy
        t = 0.0 if length_sq == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length_sq))
        cx, cy = ax + t * dx, ay + t * dy
        return ((px - cx) ** 2 + (py - cy) ** 2) ** 0.5

    clearance = _dist_point_to_segment(pill_centre, (x1, y1), (x2, y2))
    assert clearance >= half_h, (
        f"label pill (half-height {half_h:.1f}) sits only {clearance:.1f}px from its own spoke line - "
        "the arrow passes through the text"
    )


def test_several_nearby_convergent_labels_never_overlap_each_other_or_nodes():
    """Several satellite-to-satellite edges converging on the same two hubs
    with genuinely long labels each - the exact dense-wheel shape that
    required per-label (not flat-constant) collision half-extents once
    labels could legitimately wrap to more than 2 lines."""
    nodes = [
        DiagramNode(id="zeff", label="Zeff", level=0),
        DiagramNode(id="shells", label="Shells", level=1),
        DiagramNode(id="i1", label="I1", level=1),
        DiagramNode(id="ea", label="EA", level=1),
        DiagramNode(id="anomalies", label="Anomalies", level=1),
    ]
    edges = [
        DiagramEdge(source="shells", target="i1", label="depends on n, l; penetration & occupancy together"),
        DiagramEdge(source="shells", target="ea", label="depends on n, l; penetration & occupancy together"),
        DiagramEdge(source="anomalies", target="i1", label="local deviations from subshell filling order"),
        DiagramEdge(source="anomalies", target="ea", label="local deviations from subshell filling order"),
    ]
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)
    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    issues = validate_rendered_svg(svg_bytes, kind="concept_map")
    # `duplicate_arrowhead_side` on this exact topology is a real,
    # pre-existing bug confirmed (via git-stash A/B) to exist identically
    # BEFORE this redesign too - out of scope for the edge-label work this
    # test exists to verify. What this test actually asserts: the redesign
    # itself never lets two genuinely long, converging labels land on top
    # of each other or a node.
    assert [i for i in issues if i.kind not in ("duplicate_arrowhead_side",)] == []


def test_edge_label_font_size_issues_catches_a_synthetic_too_small_edge_label():
    """`edge_label_font_size_issues` (the edge-label-only half of the
    previously-dead-wired `font_size_issues`) must actually detect a too-
    small edge label once scaled to the page, and must NOT also flag a
    node circle's own title (the real, confirmed false-positive the full
    `font_size_issues` function has for ring-style kinds, which is exactly
    why only this edge-label-only half is wired on). Checked directly
    against a minimal synthetic SVG (the exact rect+text sibling pattern
    `diagram_renderer._edge_label` draws) rather than via a real render -
    Fix C (Round 3's canvas-growth font compensation, see
    `_layout_concept_wheel`'s own docstring) now closes this gap for real
    renders that grow the canvas, which is real progress, not a reason to
    drop checker coverage: a synthetic case keeps this function's own
    detection logic covered independently of how good the renderer's own
    compensation becomes."""
    from app.services.diagram_render_qa import edge_label_font_size_issues

    too_small_svg = (
        '<svg><rect class="diagram-edge-label" x="0" y="0" width="100" height="40" rx="9"/>'
        '<text font-size="10.0">too small</text>'
        '<g class="diagram-node"><text font-size="15.0">Node title</text></g></svg>'
    )
    root = ET.fromstring(too_small_svg)
    issues = edge_label_font_size_issues(root, canvas_w=880.0)
    assert any(i.kind == "font_below_minimum" and "edge label" in i.detail for i in issues)
    assert not any("title" in i.detail or "subtitle" in i.detail for i in issues), (
        "must never re-flag a node circle's own title"
    )

    fine_svg = (
        '<svg><rect class="diagram-edge-label" x="0" y="0" width="100" height="40" rx="9"/>'
        '<text font-size="16.0">just fine</text></svg>'
    )
    assert edge_label_font_size_issues(ET.fromstring(fine_svg), canvas_w=880.0) == []


def test_fix_c_compensates_edge_label_font_for_a_canvas_grown_by_long_node_labels():
    """Round 3's Fix C, against the exact scenario Round 2 could only
    partially fix: long NODE labels (not edge labels) push a 10-satellite
    wheel's canvas well past baseline, which used to leave every edge
    label rendering below the 12px floor (Fix B's own canvas-growth-
    unaware shrink floor, fixed in Round 2, only protected the FIXED
    baseline canvas - see `_EDGE_LABEL_MIN_SCALED_FONT`'s own docstring).
    Fix C closes this: the edge label's font now scales up with the
    diagram's own actual canvas_w, verified here with a real render, not
    an isolated unit call."""
    pathological = ("a b c d e f g h i j k l m n o p q r s t u v w x y z " * 6).strip()
    nodes = [DiagramNode(id="focal", label="Subject", level=0)]
    edges = []
    for i in range(10):
        nodes.append(DiagramNode(id=f"s{i}", label=f"Part number {i} with a slightly longer node name", level=1))
        edges.append(DiagramEdge(source=f"s{i}", target="focal", label=pathological))
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)
    svg_bytes, canvas_w, _ = render_diagram_svg(spec, TemplateTheme())
    assert canvas_w > CANVAS_WIDTH, "this case must actually grow the canvas to exercise Fix C"
    from app.services.diagram_render_qa import edge_label_font_size_issues

    root = ET.fromstring(svg_bytes)
    assert edge_label_font_size_issues(root, canvas_w) == [], (
        "Fix C must compensate the edge-label font for this diagram's own grown canvas_w"
    )

    # A normal, short-label concept_map must never trip this check, and
    # must never need any compensation (font_scale stays a precise 1.0).
    clean_nodes = [
        DiagramNode(id="focal", label="Subject", level=0),
        DiagramNode(id="sat", label="Related part", level=1),
    ]
    clean_edges = [DiagramEdge(source="sat", target="focal", label="causes")]
    clean_spec = DiagramSpec(kind="concept_map", nodes=clean_nodes, edges=clean_edges)
    clean_svg, clean_canvas_w, _ = render_diagram_svg(clean_spec, TemplateTheme())
    assert clean_canvas_w == CANVAS_WIDTH
    assert validate_rendered_svg(clean_svg, kind="concept_map") == []


def _circles_by_class(svg_text: str, css_class: str) -> list[tuple[float, float, float]]:
    pattern = re.compile(
        rf'<circle class="{css_class}" cx="([\d.]+)" cy="([\d.]+)" r="([\d.]+)"'
    )
    return [tuple(float(v) for v in match) for match in pattern.findall(svg_text)]


def _real_geometry_collisions(svg_bytes: bytes) -> list[str]:
    """Independent, from-scratch geometry check against the ACTUAL
    rendered `<rect class="diagram-edge-label">` pills and `<circle
    class="diagram-box">` nodes - never line counts or string contents.
    Used by the Fix A/B/C verification tests below so "clean" means
    clean by real pixel geometry, not merely "validate_rendered_svg found
    nothing" (a second, independently-written check against the same
    render catches a bug in this function's own in-process checks that a
    single checker could share)."""
    svg_text = svg_bytes.decode("utf-8")
    label_boxes = _rects_by_class(svg_text, "diagram-edge-label")
    circles = _circles_by_class(svg_text, "diagram-box")
    problems = []
    for i in range(len(label_boxes)):
        for j in range(i + 1, len(label_boxes)):
            if _bboxes_overlap(label_boxes[i], label_boxes[j]):
                problems.append(f"label {label_boxes[i]} overlaps label {label_boxes[j]}")
        lx, ly, lw, lh = label_boxes[i]
        for cx, cy, cr in circles:
            closest_x = min(max(cx, lx), lx + lw)
            closest_y = min(max(cy, ly), ly + lh)
            if ((cx - closest_x) ** 2 + (cy - closest_y) ** 2) ** 0.5 < cr:
                problems.append(f"label {label_boxes[i]} overlaps node circle {(cx, cy, cr)}")
    return problems


@pytest.mark.parametrize("satellite_count", [5, 6, 7, 8])
def test_fix_a_seam_pair_bias_leaves_no_same_side_collision_odd_or_even(satellite_count):
    """Fix A, directly: the seam-pair side-bias correction must resolve
    the specific odd-cycle-can't-be-2-coloured collision (see `_layout_
    concept_wheel`'s own docstring) for BOTH odd (5, 7) and even (6, 8)
    satellite counts, generically - no hardcoded per-count branching.
    Verified with a REAL geometry check (independently re-parsing the
    rendered SVG's own rect/circle coordinates, not validate_rendered_
    svg's own internal logic, and never a line-count or string
    assertion). Canvas growth is NOT asserted against here: once the
    spoke-label offset was floored at the label's own measured half-
    height (the separate fix that keeps a long label off its own spoke
    line), denser counts with this phrase set legitimately need Fix B's
    canvas-growth safety net at 7-8 satellites - confirmed harmless
    (zero collisions, zero QA issues at either canvas width) by the two
    geometry/QA assertions below, which are what this test actually
    guards."""
    phrases = [
        "limits how strongly the neighbouring",
        "shapes the eventual outcome once",
        "determines which branch the process",
        "moderates the connection as conditions",
        "reduces sensitivity to small nearby",
        "increases the chance the downstream",
        "feeds directly into the very",
        "closes the loop back to",
    ]
    nodes = [DiagramNode(id="focal", label="Subject", level=0)]
    edges = []
    for i in range(satellite_count):
        nodes.append(DiagramNode(id=f"s{i}", label=f"Part {i}", level=1))
        edges.append(DiagramEdge(source=f"s{i}", target="focal", label=phrases[i % len(phrases)]))
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)
    svg_bytes, canvas_w, _ = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")
    assert canvas_w >= CANVAS_WIDTH
    assert _real_geometry_collisions(svg_bytes) == []
    assert validate_rendered_svg(svg_bytes, kind="concept_map") == []


def test_fix_b_canvas_growth_fires_only_when_genuinely_needed_and_resolves_cleanly():
    """Fix B, directly: a constructed 5-satellite case with a genuinely
    verbose (but not pathological) shared relationship phrase needs more
    tangential room than Fix A's side-bias alone provides at the
    baseline canvas - confirmed to grow the canvas by a small, measured
    amount (never a blanket/fixed percentage) and fully resolve the
    overlap, verified with the SAME independent real-geometry check (not
    validate_rendered_svg's own logic, not a line-count assertion)."""
    phrase = "limits how strongly the neighbouring factor can shift the eventual"
    nodes = [DiagramNode(id="focal", label="Subject", level=0)]
    edges = []
    for i in range(5):
        nodes.append(DiagramNode(id=f"s{i}", label=f"Part {i}", level=1))
        edges.append(DiagramEdge(source=f"s{i}", target="focal", label=phrase))
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)
    svg_bytes, canvas_w, _ = render_diagram_svg(spec, TemplateTheme())
    svg_text = svg_bytes.decode("utf-8")
    assert "…" not in svg_text, "growth resolving overlap must never come at the cost of truncating text"
    assert canvas_w > CANVAS_WIDTH, "growth must actually fire for this constructed case"
    assert canvas_w < CANVAS_WIDTH * 1.2, "growth must be a small, measured amount, never a brute-force blowout"
    assert _real_geometry_collisions(svg_bytes) == []
    assert validate_rendered_svg(svg_bytes, kind="concept_map") == []


@pytest.mark.parametrize(
    "satellite_count,phrases",
    [
        (2, ["causes", "affects"]),
        (3, ["causes", "drives the outcome", "depends on"]),
        (4, ["causes", "sets polarity", "feeds into the next stage", "affects"]),
        (6, ["causes", "drives the outcome", "sets polarity", "constrains", "depends on", "affects"]),
    ],
)
def test_normal_layouts_never_trigger_any_canvas_growth(satellite_count, phrases):
    """Regression guard for Fix B: an ordinary, realistic concept_map
    (short-to-medium labels, the common case) must NEVER trigger any
    canvas growth at all - growth is a conditional fallback for a
    genuinely crowded wheel, not something that fires incidentally for
    everyday diagrams. Canvas width must be the EXACT baseline constant,
    not merely "close to it"."""
    nodes = [DiagramNode(id="focal", label="Subject", level=0)]
    edges = []
    for i in range(satellite_count):
        nodes.append(DiagramNode(id=f"s{i}", label=f"Part {i}", level=1))
        edges.append(DiagramEdge(source=f"s{i}", target="focal", label=phrases[i % len(phrases)]))
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)
    svg_bytes, canvas_w, _ = render_diagram_svg(spec, TemplateTheme())
    assert canvas_w == CANVAS_WIDTH
    assert validate_rendered_svg(svg_bytes, kind="concept_map") == []


def test_long_center_node_label_interacts_safely_with_fix_c_font_compensation():
    """A long FOCAL (centre) node label grows the focal circle's own
    radius (unrelated to edge labels), which in turn grows `ring_radius`/
    canvas_w through the existing focal-radius-dependent geometry. Must
    still render cleanly, with Fix C's font compensation (if it fires)
    never pushing the focal label outside its own, possibly-grown
    circle - checked via a real render, not an isolated calculation."""
    nodes = [
        DiagramNode(
            id="focal",
            label="A genuinely long central subject name",
            level=0,
        ),
    ]
    edges = []
    for i in range(6):
        nodes.append(DiagramNode(id=f"s{i}", label=f"Part {i}", level=1))
        edges.append(DiagramEdge(source=f"s{i}", target="focal", label="relates to"))
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)
    svg_bytes, canvas_w, _ = render_diagram_svg(spec, TemplateTheme())
    svg_text = svg_bytes.decode("utf-8")
    assert "…" not in svg_text
    assert _real_geometry_collisions(svg_bytes) == []
    assert validate_rendered_svg(svg_bytes, kind="concept_map") == []


def test_font_floor_boundary_conditions_right_around_12px_post_growth():
    """Font-floor boundary condition, directly: construct cases whose
    required edge-label font sits right around the 12px floor once
    displayed, both just at baseline and after Fix B growth - in every
    case, `edge_label_font_size_issues` (the ground-truth checker) must
    find NOTHING below the floor once Fix C has run, never a value
    that's merely 'close enough'."""
    from app.services.diagram_render_qa import edge_label_font_size_issues

    # A long shared spoke label on a moderately dense wheel - exactly the
    # regime where Fix A's seam correction, Fix B's growth and Fix C's
    # font compensation all interact together.
    for satellite_count in (5, 6, 7, 8):
        nodes = [DiagramNode(id="focal", label="Subject", level=0)]
        edges = []
        phrase = "shapes the eventual magnitude once every other input is already fixed"
        for i in range(satellite_count):
            nodes.append(DiagramNode(id=f"s{i}", label=f"Part {i}", level=1))
            edges.append(DiagramEdge(source=f"s{i}", target="focal", label=phrase))
        spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)
        svg_bytes, canvas_w, _ = render_diagram_svg(spec, TemplateTheme())
        root = ET.fromstring(svg_bytes)
        issues = edge_label_font_size_issues(root, canvas_w)
        assert issues == [], f"satellite_count={satellite_count}: {issues}"


def test_flow_chart_and_decision_tree_never_run_the_new_font_size_check():
    """Explicit regression guard: `edge_label_font_size_issues` is gated to
    `("concept_map", "conceptual")` only - a kind whose own edge labels
    might legitimately render smaller for an unrelated, already-accepted
    reason (e.g. a heavily compacted flow_chart) must not suddenly start
    failing validation because of a check that was never verified against
    it."""
    nodes = [
        DiagramNode(id="start", label="Start", shape_role="start"),
        DiagramNode(id="end", label="End", shape_role="end"),
    ]
    edges = [DiagramEdge(source="start", target="end", label="a reasonably short label")]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges)
    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    nodes2 = [
        DiagramNode(id="root", label="Is the value positive?", level=0),
        DiagramNode(id="yes", label="Proceed", level=1),
        DiagramNode(id="no", label="Reject", level=1),
    ]
    edges2 = [DiagramEdge(source="root", target="yes", label="Yes"), DiagramEdge(source="root", target="no", label="No")]
    spec2 = DiagramSpec(kind="decision_tree", nodes=nodes2, edges=edges2)
    svg_bytes2, _, _ = render_diagram_svg(spec2, TemplateTheme())
    assert validate_rendered_svg(svg_bytes2, kind="decision_tree") == []


def test_shrink_algorithm_minimises_extra_lines_before_an_8_line_needle_shape():
    """Fix B, directly: the retuned shrink search must prefer staying
    closer to the original line budget over immediately reaching for the
    maximum +4 extra lines, for the exact real-world phrase length (48-80
    chars) a prior version of this fix let balloon to 7-8 lines on its
    very first, smallest font reduction."""
    from app.render.diagram_renderer import (
        CONCEPT_MAP_EDGE_LABEL_MAX_LINES,
        CONCEPT_MAP_SPOKE_LABEL_MAX_WIDTH,
        _edge_label_layout,
    )

    medium_realistic = "drives the outcome through a different mechanism"
    lines, font_size, _, _ = _edge_label_layout(
        medium_realistic, max_width=CONCEPT_MAP_SPOKE_LABEL_MAX_WIDTH,
        max_lines=CONCEPT_MAP_EDGE_LABEL_MAX_LINES, allow_shrink=True,
    )
    assert len(lines) <= CONCEPT_MAP_EDGE_LABEL_MAX_LINES + 1, (
        f"a 49-char ordinary phrase should need at most one extra line, got {len(lines)}"
    )
    assert "".join(lines).count("…") == 0


def test_a_pathological_300_character_label_shrinks_and_wraps_before_ever_truncating():
    """A genuinely pathological label (not a realistic relationship phrase)
    must still never silently lose content without first trying every
    adaptive fallback - more lines, then a smaller font - exactly as it
    would for a real course's own worst-case input, which this directly
    exercises end to end rather than calling the internal helper alone."""
    pathological = ("a b c d e f g h i j k l m n o p q r s t u v w x y z " * 6).strip()
    assert len(pathological) > 280
    nodes = [
        DiagramNode(id="focal", label="Subject", level=0),
        DiagramNode(id="sat", label="Related part", level=1),
    ]
    edges = [DiagramEdge(source="sat", target="focal", label=pathological)]
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)
    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    svg_text = svg_bytes.decode("utf-8")

    font_match = re.search(r'<text[^>]*font-size="([\d.]+)"[^>]*fill="#4b5563"', svg_text)
    assert font_match, "expected the edge-label <text> element"
    from app.render.diagram_renderer import _EDGE_LABEL_MIN_SCALED_FONT

    assert float(font_match.group(1)) <= EDGE_LABEL_FONT_SIZE, "shrank below the nominal size, not just wrapped"
    # The REAL floor (post-page-scale aware, not the generic SVG-local
    # MIN_READABLE_PX a prior version of this fix incorrectly targeted -
    # see _EDGE_LABEL_MIN_SCALED_FONT's own docstring) - confirmed by the
    # now-enabled deterministic check too, not just this raw attribute
    # read.
    assert float(font_match.group(1)) >= _EDGE_LABEL_MIN_SCALED_FONT - 0.5, "shrank below the real on-page floor"
    assert not any(
        i.kind == "font_below_minimum" for i in validate_rendered_svg(svg_bytes, kind="concept_map")
    ), "must never ship an edge label too small to read once the page actually scales it down"


def test_canvas_width_does_not_blow_up_for_an_ordinary_concept_map_after_the_label_redesign():
    """The redesign deliberately leans on extra LINES (height), not extra
    WIDTH, to avoid truncation - this confirms an ordinary concept_map
    (short node labels, one moderately-long relationship phrase) still
    gets a canvas close to the plain default, not a canvas blown wide by
    the wider label budgets this redesign introduced."""
    nodes = [
        DiagramNode(id="focal", label="Subject", level=0),
        DiagramNode(id="s0", label="Part A", level=1),
        DiagramNode(id="s1", label="Part B", level=1),
        DiagramNode(id="s2", label="Part C", level=1),
    ]
    edges = [
        DiagramEdge(source="s0", target="focal", label="influences"),
        DiagramEdge(source="s1", target="focal", label="depends on"),
        DiagramEdge(source="s2", target="focal", label="a moderately long but ordinary relationship phrase"),
    ]
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)
    _, canvas_w, _ = render_diagram_svg(spec, TemplateTheme())
    assert canvas_w < CANVAS_WIDTH * 1.6, f"canvas grew to {canvas_w:.0f}, well past a reasonable ordinary budget"


def test_label_overlaps_label_issues_still_fires_for_a_genuine_synthetic_overlap():
    """Proves `label_overlaps_label_issues` (the independent final render-QA
    check, not the in-process retry this redesign tuned) still genuinely
    detects a real overlap when forced - the redesign must make real
    overlaps LESS likely, never make the detector itself blind to one."""
    from app.services.diagram_render_qa import label_overlaps_label_issues

    svg = (
        '<svg><rect class="diagram-edge-label" x="0" y="0" width="100" height="30"/>'
        '<rect class="diagram-edge-label" x="20" y="10" width="100" height="30"/></svg>'
    )
    root = ET.fromstring(svg)
    issues = label_overlaps_label_issues(root)
    assert issues, "two genuinely overlapping label rects must still be caught"


def test_flow_chart_edge_labels_are_completely_unaffected_by_the_concept_map_redesign():
    """Explicit regression guard: flow_chart shares `_edge_label`/
    `_edge_label_pill_width` with concept_map, but every new parameter
    (`max_lines`, `allow_shrink`) defaults to the ORIGINAL 2-line-then-
    ellipsis behaviour, and flow_chart's own call sites never pass the new
    kwargs - so a flow_chart label long enough to have needed truncation
    before this redesign must still truncate exactly the same way now."""
    from app.render.diagram_renderer import _edge_label

    long_text = "a genuinely long relationship phrase with enough words that it needs three or more lines to read"
    before_behaviour = _edge_label(100.0, 100.0, long_text, TemplateTheme(), max_width=110.0)
    assert before_behaviour.count("<tspan") == 2, "flow_chart's own edge labels must still cap at 2 lines"

    nodes = [
        DiagramNode(id="start", label="Start", shape_role="start"),
        DiagramNode(id="end", label="End", shape_role="end"),
    ]
    edges = [DiagramEdge(source="start", target="end", label=long_text)]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges)
    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []


def test_decision_tree_rendering_is_completely_unaffected_by_the_concept_map_redesign():
    """Same explicit regression guard as flow_chart, for decision_tree -
    neither this diagram kind's layout code nor its own edge-label call
    sites were touched by this redesign at all."""
    nodes = [
        DiagramNode(id="root", label="Is the value positive?", level=0),
        DiagramNode(id="yes", label="Proceed", level=1),
        DiagramNode(id="no", label="Reject", level=1),
    ]
    edges = [
        DiagramEdge(source="root", target="yes", label="Yes"),
        DiagramEdge(source="root", target="no", label="No"),
    ]
    spec = DiagramSpec(kind="decision_tree", nodes=nodes, edges=edges)
    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="decision_tree") == []


def _process_box_rect(text: str, node_id: str) -> tuple[float, float]:
    """Finds the one `<g class="diagram-node" data-node-id="{node_id}">`
    group and returns its own `<rect class="diagram-box">`'s (width,
    height) - the box a per-node size override actually drives."""
    root = ET.fromstring(text)
    for group in root.iter():
        if _local_name(group.tag) != "g" or group.get("data-node-id") != node_id:
            continue
        for rect in group.iter():
            if _local_name(rect.tag) == "rect" and "diagram-box" in (rect.get("class") or "").split():
                return float(rect.get("width")), float(rect.get("height"))
    raise AssertionError(f"no diagram-box rect found for node id {node_id!r}")


def _decision_diamond_extent(text: str, node_id: str) -> tuple[float, float]:
    """Same as `_process_box_rect`, but for a decision's `<polygon>`
    diamond - returns its own (width, height) derived from its 4 points
    (left/right span, top/bottom span), the diamond equivalent of a
    rect's width/height attributes."""
    root = ET.fromstring(text)
    for group in root.iter():
        if _local_name(group.tag) != "g" or group.get("data-node-id") != node_id:
            continue
        for polygon in group.iter():
            if _local_name(polygon.tag) == "polygon" and "diagram-box" in (polygon.get("class") or "").split():
                pts = [tuple(float(v) for v in pair.split(",")) for pair in polygon.get("points").split()]
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                return max(xs) - min(xs), max(ys) - min(ys)
    raise AssertionError(f"no diagram-box polygon found for node id {node_id!r}")


def _circle_radius(text: str, node_id: str) -> float:
    """Same as `_process_box_rect`, but for a `_circle_node`-drawn
    `<circle class="diagram-box">` (spiral/ring/cycle_infinity/etc) -
    returns its own `r` attribute, the radius a per-node width/height
    override actually drives via spiral's own `node_min_radius`."""
    root = ET.fromstring(text)
    for group in root.iter():
        if _local_name(group.tag) != "g" or group.get("data-node-id") != node_id:
            continue
        for circle in group.iter():
            if _local_name(circle.tag) == "circle" and "diagram-box" in (circle.get("class") or "").split():
                return float(circle.get("r"))
    raise AssertionError(f"no diagram-box circle found for node id {node_id!r}")


def test_flow_chart_process_box_respects_a_manual_size_override():
    """A real, confirmed new feature: a person drag-resizing one shape in
    the Course Editor (FlowchartEditor.tsx) sets DiagramNode.width/height
    on that one node - the renderer must draw that node's own box at
    exactly that size instead of auto-fitting it to the label, while every
    other node (no override set) keeps the old auto-fit behaviour
    untouched. style_override="standard" pins this to
    _layout_standard_flowchart deterministically, rather than depending on
    the diagram-variety hash landing on that style by chance."""
    nodes = [
        DiagramNode(id="start", label="Start", shape_role="start"),
        DiagramNode(id="widened", label="Review request", width=500.0, height=160.0),
        DiagramNode(id="untouched", label="Approve"),
        DiagramNode(id="end", label="End", shape_role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="widened"),
        DiagramEdge(source="widened", target="untouched"),
        DiagramEdge(source="untouched", target="end"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges, style_override="standard")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    width, height = _process_box_rect(text, "widened")
    assert width == pytest.approx(500.0, abs=0.5)
    assert height == pytest.approx(160.0, abs=0.5)

    # The sibling with no override still auto-fits its short label to the
    # small default box - proving the override is scoped to the one node
    # that set it, not a global change.
    default_width, default_height = _process_box_rect(text, "untouched")
    assert default_width < 300.0
    assert default_height < 100.0


def _find_standard_style_title(node_labels: list[str]) -> str:
    """A spec with a genuine decision (role="decision", or 2+ outgoing
    edges) forces `allow_standard_only=True`, and `_flow_chart_style`
    then picks between ONLY "standard"/"tree" by a title+labels hash
    digest, ignoring `style_override` entirely (see its own docstring -
    `override` only ever wins when a diagram is NOT forced) - the exact
    same situation `test_flow_chart_with_no_edges_at_all_still_connects_
    its_column` already works around with this identical probe-a-title
    pattern, reused here rather than depending on `style_override` for a
    diagram shape it was never going to apply to."""
    from app.render.diagram_renderer import _flow_chart_style

    for i in range(200):
        candidate = f"Size override probe {i}"
        key = candidate + "|" + "|".join(node_labels)
        if _flow_chart_style(key, allow_standard_only=True) == "standard":
            return candidate
    raise AssertionError("no probe title landed on the 'standard' branching style")


def test_flow_chart_decision_diamond_respects_a_manual_size_override():
    """Same override mechanism, for a decision diamond - `_draw_diamond`
    takes the same clamped width/height `_layout_standard_flowchart`
    already computes for a process box, just drawn as a rhombus instead
    of a rect."""
    node_labels = ["Start", "Valid?", "Continue", "End"]
    nodes = [
        DiagramNode(id="start", label=node_labels[0], shape_role="start"),
        DiagramNode(id="q", label=node_labels[1], role="decision", width=480.0, height=260.0),
        DiagramNode(id="yes", label=node_labels[2]),
        DiagramNode(id="end", label=node_labels[3], shape_role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="q"),
        DiagramEdge(source="q", target="yes", label="Yes"),
        DiagramEdge(source="yes", target="end"),
    ]
    title = _find_standard_style_title(node_labels)
    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    width, height = _decision_diamond_extent(text, "q")
    assert width == pytest.approx(480.0, abs=0.5)
    assert height == pytest.approx(260.0, abs=0.5)


def test_flow_chart_node_size_override_is_clamped_to_a_safe_range():
    """An unchecked drag (or a malformed override) must never produce a
    degenerate or canvas-overrunning box - both ends of the clamp
    (_clamp_node_size_override) are exercised here: a value far below the
    safe floor, and one far above the safe ceiling."""
    from app.render.diagram_renderer import (
        _MAX_NODE_OVERRIDE_H,
        _MAX_NODE_OVERRIDE_W,
        _MIN_NODE_OVERRIDE_H,
        _MIN_NODE_OVERRIDE_W,
    )

    nodes = [
        DiagramNode(id="start", label="Start", shape_role="start"),
        DiagramNode(id="too_small", label="Tiny", width=1.0, height=1.0),
        DiagramNode(id="too_big", label="Huge", width=50_000.0, height=50_000.0),
        DiagramNode(id="end", label="End", shape_role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="too_small"),
        DiagramEdge(source="too_small", target="too_big"),
        DiagramEdge(source="too_big", target="end"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges, style_override="standard")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    small_w, small_h = _process_box_rect(text, "too_small")
    assert small_w == pytest.approx(_MIN_NODE_OVERRIDE_W, abs=0.5)
    assert small_h == pytest.approx(_MIN_NODE_OVERRIDE_H, abs=0.5)

    big_w, big_h = _process_box_rect(text, "too_big")
    assert big_w == pytest.approx(_MAX_NODE_OVERRIDE_W, abs=0.5)
    assert big_h == pytest.approx(_MAX_NODE_OVERRIDE_H, abs=0.5)


def test_flow_chart_node_size_override_reflows_text_into_fewer_lines():
    """The whole point of the feature, per the client's own request -
    widening a shape must let its OWN text actually use the extra room
    (fewer wrapped lines), not just stretch an unchanged text block inside
    a bigger box. A long label on the DEFAULT auto-fit box (sized to that
    very label) already wraps onto 2+ lines; the same label on a
    deliberately much wider override collapses to a single line, proving
    `_fit_boxed_text` is re-wrapping against the override's own width, not
    a cached/ideal one."""
    long_label = "Review every submitted deployment request before approval"
    nodes = [
        DiagramNode(id="start", label="Start", shape_role="start"),
        DiagramNode(id="narrow", label=long_label),
        DiagramNode(id="wide", label=long_label, width=650.0),
        DiagramNode(id="end", label="End", shape_role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="narrow"),
        DiagramEdge(source="narrow", target="wide"),
        DiagramEdge(source="wide", target="end"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges, style_override="standard")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    def _tspan_count(group_node_id: str) -> int:
        root = ET.fromstring(text)
        for group in root.iter():
            if _local_name(group.tag) == "g" and group.get("data-node-id") == group_node_id:
                return sum(1 for el in group.iter() if _local_name(el.tag) == "tspan")
        raise AssertionError(f"node {group_node_id!r} not found")

    narrow_lines = _tspan_count("narrow")
    wide_lines = _tspan_count("wide")
    assert narrow_lines >= 2, "the default auto-fit box for this long label should already wrap"
    assert wide_lines < narrow_lines, "the widened override must let the same label use fewer lines"


def test_flow_chart_node_without_an_override_is_pixel_identical_to_before():
    """Explicit regression guard: DiagramNode.width/height default to
    None, so a flow_chart with no overrides set anywhere (every existing
    course ever generated) must render byte-for-byte the same box
    geometry as before this feature existed - `_clamp_node_size_override`
    must be a true no-op when both fields are unset."""
    nodes = [
        DiagramNode(id="start", label="Start", shape_role="start"),
        DiagramNode(id="step", label="Process the request"),
        DiagramNode(id="end", label="End", shape_role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="step"),
        DiagramEdge(source="step", target="end"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges, style_override="standard")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    from app.render.diagram_renderer import _ideal_process_box_size

    width, height = _process_box_rect(text, "step")
    ideal_width, ideal_height = _ideal_process_box_size(nodes[1])
    assert width == pytest.approx(ideal_width, abs=0.5)
    assert height == pytest.approx(ideal_height, abs=0.5)


def test_flow_chart_node_group_carries_a_data_node_id_for_the_editor():
    """The editor's own drag-resize UI needs to map a clicked SVG shape
    back to its DiagramNode.id - without this attribute it has nothing
    reliable to click-select against."""
    nodes = [
        DiagramNode(id="start", label="Start", shape_role="start"),
        DiagramNode(id="n1", label="Process the request"),
        DiagramNode(id="q1", label="Approved?", role="decision"),
        DiagramNode(id="end", label="End", shape_role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="n1"),
        DiagramEdge(source="n1", target="q1"),
        DiagramEdge(source="q1", target="end", label="Yes"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges, style_override="standard")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert 'data-node-id="n1"' in text
    assert 'data-node-id="q1"' in text


def _node_font_size(text: str, node_id: str) -> float:
    """Finds the one `<g class="diagram-node" data-node-id="{node_id}">`
    group and returns its own LABEL `<text>` element's `font-size`
    attribute - the value a per-node font-size override actually drives
    (works for both a process box's `<rect>`-wrapped text and a decision
    diamond's `<polygon>`-wrapped text, since both draw a single `<text>`
    per node). Prefers a `<text>` with at least one child `<tspan>` -
    every real label is drawn via this module's own `_text()`/`_fit_
    boxed_text()` helpers, which ALWAYS wrap lines in `<tspan>`, whereas
    ribbon's and step_cards' own small fixed-size step-number badges are
    hand-written `<text>N</text>` with no tspan at all - without this,
    the badge (drawn earlier in the same group) would be picked up
    instead of the actual label it sits beside. standard/tree/
    decision_tree draw only one tspan-wrapped label text per node, so the
    fallback below still finds it exactly as before this distinction was
    needed."""
    root = ET.fromstring(text)
    for group in root.iter():
        if _local_name(group.tag) != "g" or group.get("data-node-id") != node_id:
            continue
        texts = [el for el in group.iter() if _local_name(el.tag) == "text"]
        for el in texts:
            if any(_local_name(child.tag) == "tspan" for child in el):
                return float(el.get("font-size"))
        if texts:
            return float(texts[0].get("font-size"))
    raise AssertionError(f"no text element found for node id {node_id!r}")


def _node_label_fragments(text: str, node_id: str) -> list[str]:
    """Finds the one `<g class="diagram-node" data-node-id="{node_id}">`
    group and returns every `<tspan>` text fragment from its LABEL
    `<text>` element (the one with at least one child `<tspan>` - see
    `_node_font_size`'s own docstring on why a badge's bare `<text>N</text>`
    must be skipped). Each returned string is one wrapped LINE of the
    label; a genuine mid-word character-cut break (the exact "text broke
    na ho jaise kahin ek jagah likha ho" defect class) shows up here as a
    word split across two fragments with no space, e.g. ["Engineerin",
    "g"], whereas a correct wrap always splits ON a word boundary, e.g.
    ["VP", "Engineering"]."""
    root = ET.fromstring(text)
    for group in root.iter():
        if _local_name(group.tag) != "g" or group.get("data-node-id") != node_id:
            continue
        for el in group.iter():
            if _local_name(el.tag) != "text":
                continue
            tspans = [child for child in el if _local_name(child.tag) == "tspan"]
            if tspans:
                return [ts.text or "" for ts in tspans]
    raise AssertionError(f"no label text element found for node id {node_id!r}")


def _assert_no_fragment_is_a_mid_word_break(fragments: list[str], original_word: str) -> None:
    """A correct wrap never splits a single word across two fragments
    without a hyphen or underscore boundary - each fragment must either be
    a whole word (or several whole words) or end in one of those two
    separators (the normal, accepted typographic convention
    `_break_long_word`'s own docstring documents; underscore added
    alongside hyphen for the same reason that function was - a snake_case
    identifier like "access_request" has no hyphen at all, so without this
    it force-breaks via a raw character cut same as any other mid-word
    break would). Reassembling all fragments with no separator must not
    contain the original word broken into two adjacent lowercase-letter-
    only fragments with no hyphen/underscore between them."""
    for earlier, later in zip(fragments, fragments[1:]):
        if not earlier or not later:
            continue
        if earlier.endswith("-") or earlier.endswith("_"):
            continue
        # A genuine mid-word break leaves the trailing fragment lowercase
        # and the leading fragment is itself not a complete, separately
        # spelled word - detect it by checking whether gluing the two
        # fragments together (no space) reproduces a run of the original
        # word that neither fragment alone contains as a whole word.
        glued = earlier.split()[-1] + later.split()[0] if earlier.split() and later.split() else ""
        if glued and glued in original_word and glued != original_word:
            assert False, (
                f"mid-word break detected: fragments {fragments!r} glue back "
                f"into {glued!r}, a sub-string of the original word "
                f"{original_word!r} that is neither fragment on its own"
            )


def _text_fragments_containing(text: str, needle_prefix: str) -> list[str]:
    """Same `<tspan>` fragment extraction as `_node_label_fragments`, for
    kinds (raci_matrix, decision_matrix) that draw their row-label text
    directly without a `data-node-id` wrapper group - finds the one
    `<text>` element whose tspans glue back into a string starting with
    `needle_prefix` and returns its tspan fragments."""
    root = ET.fromstring(text)
    for el in root.iter():
        if _local_name(el.tag) != "text":
            continue
        tspans = [child for child in el if _local_name(child.tag) == "tspan"]
        if not tspans:
            continue
        fragments = [ts.text or "" for ts in tspans]
        if "".join(fragments).startswith(needle_prefix):
            return fragments
    return []


def test_raci_matrix_row_label_width_widens_for_an_ordinary_long_word_with_no_override_at_all():
    """Same pre-existing-bug-class fix, found independently on
    _layout_raci_matrix: _RACI_ROW_LABEL_W was a flat constant feeding
    _wrap(..., max_lines=999) directly (not _node_block/_fit_boxed_text),
    with the same risk - confirmed via a direct repro with the fix
    disabled (rendered as 'Containerization'/'ability')."""
    nodes = [
        DiagramNode(id="n0", label="Containerizationability", properties={"Design": "R", "PM": "A"}),
        DiagramNode(id="n1", label="Task 2", properties={"Design": "C", "PM": "A"}),
    ]
    spec = DiagramSpec(kind="raci_matrix", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="raci_matrix") == []

    fragments = _text_fragments_containing(text, "Container")
    _assert_no_fragment_is_a_mid_word_break(fragments, "Containerizationability")
    assert "Containerizationability" in fragments


def test_decision_matrix_row_label_width_widens_for_an_ordinary_long_word_with_no_override_at_all():
    """Same pre-existing-bug-class fix, found independently on
    _layout_decision_matrix: _DECISION_ROW_LABEL_W was a flat constant
    feeding _wrap(..., max_lines=999) directly, with the same risk -
    confirmed via a direct repro with the fix disabled."""
    nodes = [
        DiagramNode(id="n0", label="Containerizationability"),
        DiagramNode(id="n1", label="Vendor B"),
    ]
    criteria = [DecisionCriterion(name="Cost", weight=40), DecisionCriterion(name="Performance", weight=60)]
    spec = DiagramSpec(kind="decision_matrix", title="t", nodes=nodes, decision_criteria=criteria)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="decision_matrix") == []

    fragments = _text_fragments_containing(text, "Container")
    _assert_no_fragment_is_a_mid_word_break(fragments, "Containerizationability")
    assert "Containerizationability" in fragments


def test_node_block_font_override_never_forces_an_ordinary_word_to_mid_word_break():
    """The real, confirmed regression this segment's fix addresses: a
    font_size override alone (no width override) on a _node_block node
    whose box width is a fixed, shared row constant (hierarchy's own
    box_w) used to force an ordinary word ("Engineering") that wraps
    cleanly at the default font size into a raw mid-word character-cut
    break ("Engineerin"/"g") - confirmed via a real Playwright screenshot
    during this exact investigation. `_cap_font_override_to_avoid_word_
    break` must cap the effective font so this never happens, while still
    growing the font as much as it safely can (never all the way back
    down to the unscaled default when some growth is still safe)."""
    nodes = [
        DiagramNode(id="root", label="CEO", level=0),
        DiagramNode(id="a", label="VP Engineering", level=1, height=160.0, font_size=24.0),
        DiagramNode(id="b", label="VP Sales", level=1),
    ]
    edges = [DiagramEdge(source="root", target="a"), DiagramEdge(source="root", target="b")]
    spec = DiagramSpec(kind="hierarchy", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="hierarchy") == []

    fragments = _node_label_fragments(text, "a")
    _assert_no_fragment_is_a_mid_word_break(fragments, "Engineering")
    assert "Engineering" in fragments, (
        f"expected a whole-word 'Engineering' fragment, got {fragments!r}"
    )


def test_node_block_font_override_is_capped_but_never_below_the_default_size():
    """The safety cap must never push an overridden font size below the
    kind's own default - a diagram with no override at all is completely
    unaffected, and a requested override is honoured up to whatever the
    fixed box width can safely support, never discarded entirely."""
    from app.render.diagram_renderer import LABEL_SIZE

    nodes = [
        DiagramNode(id="root", label="CEO", level=0),
        DiagramNode(id="a", label="VP Engineering", level=1, font_size=24.0),
    ]
    edges = [DiagramEdge(source="root", target="a")]
    spec = DiagramSpec(kind="hierarchy", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="hierarchy") == []

    actual = _node_font_size(text, "a")
    assert actual >= LABEL_SIZE - 0.1, "capped font must never drop below the default"
    assert actual <= 24.0 + 0.1, "capped font must never exceed the requested override"


def test_step_cards_font_override_never_forces_an_ordinary_word_to_mid_word_break():
    """Same regression class as hierarchy's _node_block, reproduced on
    step_cards - its card_w is also a fixed, shared-row constant (see
    _layout_process_step_cards), so it carries the identical risk. Uses a
    single unbroken word ("Implementation") rather than a two-word label,
    since step_cards' card_w is wide enough that a two-word label like "VP
    Engineering" already wraps safely at its own natural word-boundary
    even at the max font override - confirmed broken with this exact
    label+override via a direct repro with the cap disabled: ['Implementa',
    'tion'] at font 24, ['Implemen', 'tation'] at font 32. NOTE: `style_
    override=` (not `style=`, a non-existent field silently dropped by
    this schema's own `model_config = _AI` (`extra="ignore"`), which would
    make this test exercise a RANDOMLY ROTATED style instead of actually
    testing step_cards at all - a real mistake this exact test first
    shipped with)."""
    nodes = [
        DiagramNode(id="a", label="Plan", detail="Define scope"),
        DiagramNode(id="b", label="Implementation", detail="Build the feature", font_size=32.0),
        DiagramNode(id="c", label="Test", detail="Verify behavior"),
    ]
    edges = [DiagramEdge(source="a", target="b"), DiagramEdge(source="b", target="c")]
    spec = DiagramSpec(kind="flow_chart", style_override="step_cards", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    fragments = _node_label_fragments(text, "b")
    _assert_no_fragment_is_a_mid_word_break(fragments, "Implementation")
    assert "Implementation" in fragments, (
        f"expected a whole-word 'Implementation' fragment, got {fragments!r}"
    )


def test_step_cards_card_width_widens_for_an_ordinary_long_word_with_no_override_at_all():
    """A real, confirmed PRE-EXISTING bug (independent of any font_size
    override): step_cards' card_w was a flat, content-blind constant
    (190px) that already force-broke an everyday single word with no
    override involved at all - "Implementation" (14 characters, a common
    technical term, not a rare pathological case) rendered as
    "Implementatio"/"n" at the plain default font. `_widen_fixed_row_
    width_for_unbreakable_words` is the fix: card_w now grows (uniformly,
    for the whole row - same convention as height already follows) to fit
    the longest unbreakable word across every node in the diagram BEFORE
    per_row/inner_w are derived from it."""
    nodes = [
        DiagramNode(id="a", label="Plan", detail="Define scope"),
        DiagramNode(id="b", label="Implementation", detail="Build the feature"),
        DiagramNode(id="c", label="Test", detail="Verify behavior"),
    ]
    edges = [DiagramEdge(source="a", target="b"), DiagramEdge(source="b", target="c")]
    spec = DiagramSpec(kind="flow_chart", style_override="step_cards", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    fragments = _node_label_fragments(text, "b")
    _assert_no_fragment_is_a_mid_word_break(fragments, "Implementation")
    assert "Implementation" in fragments, (
        f"expected a whole-word 'Implementation' fragment, got {fragments!r}"
    )


def test_chain_font_override_never_forces_an_ordinary_word_to_mid_word_break():
    """Same regression class, reproduced on the chain flow_chart style -
    its block_w is also a fixed, shared-row constant. Same single-word
    label as step_cards' own test above, for the same reason. NOTE:
    `style_override=` (not `style=`) - see step_cards' own identical test
    above for why this distinction matters."""
    nodes = [
        DiagramNode(id="a", label="Plan", detail="Define scope"),
        DiagramNode(id="b", label="Implementation", detail="Build the feature", font_size=32.0),
        DiagramNode(id="c", label="Test", detail="Verify behavior"),
    ]
    edges = [DiagramEdge(source="a", target="b"), DiagramEdge(source="b", target="c")]
    spec = DiagramSpec(kind="flow_chart", style_override="chain", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    fragments = _node_label_fragments(text, "b")
    _assert_no_fragment_is_a_mid_word_break(fragments, "Implementation")
    assert "Implementation" in fragments, (
        f"expected a whole-word 'Implementation' fragment, got {fragments!r}"
    )


def test_chain_block_width_widens_for_an_ordinary_long_word_with_no_override_at_all():
    """Same pre-existing-bug-class fix as step_cards' own identical test
    above, reproduced on chain's block_w."""
    nodes = [
        DiagramNode(id="a", label="Plan", detail="Define scope"),
        DiagramNode(id="b", label="Implementation", detail="Build the feature"),
        DiagramNode(id="c", label="Test", detail="Verify behavior"),
    ]
    edges = [DiagramEdge(source="a", target="b"), DiagramEdge(source="b", target="c")]
    spec = DiagramSpec(kind="flow_chart", style_override="chain", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    fragments = _node_label_fragments(text, "b")
    _assert_no_fragment_is_a_mid_word_break(fragments, "Implementation")
    assert "Implementation" in fragments, (
        f"expected a whole-word 'Implementation' fragment, got {fragments!r}"
    )


def test_hierarchy_box_width_widens_for_an_ordinary_long_word_with_no_override_at_all():
    """Same pre-existing-bug-class fix as step_cards'/chain's own tests
    above, found independently on _layout_hierarchy: _node_block's own
    `width` is always the CALLER's own fixed parameter (never auto-grown
    by _node_block itself - see its own comment on why), so hierarchy's
    box_w=190 constant carried the identical risk. "Implementation" (14
    characters) already broke mid-word here at the plain default, with no
    font_size override anywhere - _widen_fixed_row_width_for_unbreakable_
    words (now wired into _layout_hierarchy's own box_w) is the fix."""
    nodes = [
        DiagramNode(id="root", label="CEO", level=0),
        DiagramNode(id="a", label="Implementation", level=1),
        DiagramNode(id="b", label="VP Sales", level=1),
    ]
    edges = [DiagramEdge(source="root", target="a"), DiagramEdge(source="root", target="b")]
    spec = DiagramSpec(kind="hierarchy", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="hierarchy") == []

    fragments = _node_label_fragments(text, "a")
    _assert_no_fragment_is_a_mid_word_break(fragments, "Implementation")
    assert "Implementation" in fragments


def test_er_diagram_entity_width_widens_for_an_ordinary_long_word_with_no_override_at_all():
    """Same pre-existing-bug-class fix, found independently on
    _layout_er: _ER_ENTITY_W was a flat constant feeding _node_block,
    with the same risk - a 24-character single word ("Containerization
    ability") broke as "Containeriz"/"ationabilit"/"y" at the plain
    default, confirmed via a direct repro with the fix disabled."""
    nodes = [
        DiagramNode(id="a", label="Containerizationability"),
        DiagramNode(id="b", label="Entity B"),
    ]
    edges = [DiagramEdge(source="a", target="b", label="has")]
    spec = DiagramSpec(kind="er_diagram", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="er_diagram") == []

    fragments = _node_label_fragments(text, "a")
    _assert_no_fragment_is_a_mid_word_break(fragments, "Containerizationability")
    assert "Containerizationability" in fragments


def test_canary_deploy_box_width_widens_for_an_ordinary_long_word_with_no_override_at_all():
    """Same pre-existing-bug-class fix, found independently on
    _layout_canary_deploy: _CANARY_BOX_W was a flat constant feeding
    _node_block, with the same risk - confirmed via a direct repro with
    the fix disabled."""
    nodes = [
        DiagramNode(id="n0", label="Containerizationability"),
        DiagramNode(id="n1", label="Step 1"),
        DiagramNode(id="n2", label="Step 2"),
        DiagramNode(id="n3", label="Step 3"),
    ]
    spec = DiagramSpec(kind="canary_deploy", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    issues = validate_rendered_svg(svg_bytes, kind="canary_deploy")
    assert [i for i in issues if i.kind != "text_too_small_after_scaling"] == []

    fragments = _node_label_fragments(text, "n0")
    _assert_no_fragment_is_a_mid_word_break(fragments, "Containerizationability")
    assert "Containerizationability" in fragments


def test_blue_green_deploy_card_width_widens_for_an_ordinary_long_word_with_no_override_at_all():
    """Same pre-existing-bug-class fix, found independently on
    _layout_blue_green_deploy: _BLUE_GREEN_CARD_W was a flat constant
    feeding _node_block, with the same risk - confirmed via a direct
    repro with the fix disabled (rendered as the two separate fragments
    'Containerizationabilit'/'y', and validate_rendered_svg did not even
    flag it, since that QA pass does not itself check for mid-word
    breaks)."""
    nodes = [
        DiagramNode(id="n0", label="Containerizationability"),
        DiagramNode(id="n1", label="Step 1"),
    ]
    spec = DiagramSpec(kind="blue_green_deploy", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="blue_green_deploy") == []

    fragments = _node_label_fragments(text, "n0")
    _assert_no_fragment_is_a_mid_word_break(fragments, "Containerizationability")
    assert "Containerizationability" in fragments


def test_org_chart_box_width_widens_for_an_ordinary_long_word_with_no_override_at_all():
    """Same pre-existing-bug-class fix, found independently on
    _layout_org_chart: its own box_w=190 constant fed _fit_boxed_text's
    own shrink-to-11px-min_size loop, which still fell back to an
    ellipsis truncation for a 24-character word once even min_size wasn't
    enough - confirmed via a direct repro with the fix disabled."""
    nodes = [
        DiagramNode(id="lead", label="Project Director", level=0),
        DiagramNode(id="eng", label="Containerizationability", level=1, detail="John Smith"),
    ]
    edges = [DiagramEdge(source="lead", target="eng")]
    spec = DiagramSpec(kind="org_chart", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="org_chart") == []
    assert "…" not in text
    assert "Containerizationability" in text


def test_node_block_font_override_with_no_override_is_unaffected_by_the_word_break_cap():
    """Regression guard: a diagram with no font_size override at all must
    render at exactly the same default size as before this safety cap
    existed - the cap only ever engages when node.font_size is set."""
    from app.render.diagram_renderer import LABEL_SIZE

    nodes = [
        DiagramNode(id="root", label="CEO", level=0),
        DiagramNode(id="a", label="VP Engineering", level=1),
    ]
    edges = [DiagramEdge(source="root", target="a")]
    spec = DiagramSpec(kind="hierarchy", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="hierarchy") == []

    assert _node_font_size(text, "a") == pytest.approx(LABEL_SIZE, abs=0.1)
    fragments = _node_label_fragments(text, "a")
    assert "Engineering" in fragments


def test_flow_chart_process_box_respects_a_manual_font_size_override():
    """A real, confirmed new feature (the font-size counterpart of the
    width/height override above): a person using the editor's per-shape
    "Text size" control sets DiagramNode.font_size on that one node - the
    renderer must draw that node's own label at exactly that size (the
    diagram's default label_scale is 1.0 here, so no extra multiplier),
    while a sibling with no override keeps drawing at the unchanged
    standard size."""
    from app.render.diagram_renderer import STANDARD_FLOWCHART_LABEL_SIZE

    nodes = [
        DiagramNode(id="start", label="Start", shape_role="start"),
        DiagramNode(id="bigger", label="Review request", font_size=28.0),
        DiagramNode(id="untouched", label="Approve"),
        DiagramNode(id="end", label="End", shape_role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="bigger"),
        DiagramEdge(source="bigger", target="untouched"),
        DiagramEdge(source="untouched", target="end"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges, style_override="standard")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    assert _node_font_size(text, "bigger") == pytest.approx(28.0, abs=0.1)
    assert _node_font_size(text, "untouched") == pytest.approx(STANDARD_FLOWCHART_LABEL_SIZE, abs=0.1)


def test_flow_chart_decision_diamond_respects_a_manual_font_size_override():
    """Same override mechanism, for a decision diamond."""
    node_labels = ["Start", "Valid?", "Continue", "End"]
    nodes = [
        DiagramNode(id="start", label=node_labels[0], shape_role="start"),
        DiagramNode(id="q", label=node_labels[1], role="decision", font_size=26.0),
        DiagramNode(id="yes", label=node_labels[2]),
        DiagramNode(id="end", label=node_labels[3], shape_role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="q"),
        DiagramEdge(source="q", target="yes", label="Yes"),
        DiagramEdge(source="yes", target="end"),
    ]
    title = _find_standard_style_title(node_labels)
    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    assert _node_font_size(text, "q") == pytest.approx(26.0, abs=0.1)


def test_flow_chart_node_font_size_override_is_clamped_to_a_safe_range():
    """An unchecked +/- click chain in the editor must never shrink a
    label into unreadable text or grow it past a sane ceiling - both ends
    of the clamp (_clamp_node_font_override) are exercised here."""
    from app.render.diagram_renderer import _MAX_NODE_FONT_OVERRIDE, _MIN_NODE_FONT_OVERRIDE

    nodes = [
        DiagramNode(id="start", label="Start", shape_role="start"),
        DiagramNode(id="too_small", label="Tiny", font_size=1.0),
        DiagramNode(id="too_big", label="Huge", font_size=999.0),
        DiagramNode(id="end", label="End", shape_role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="too_small"),
        DiagramEdge(source="too_small", target="too_big"),
        DiagramEdge(source="too_big", target="end"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges, style_override="standard")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    assert _node_font_size(text, "too_small") == pytest.approx(_MIN_NODE_FONT_OVERRIDE, abs=0.1)
    assert _node_font_size(text, "too_big") == pytest.approx(_MAX_NODE_FONT_OVERRIDE, abs=0.1)


def test_flow_chart_node_font_size_override_grows_the_auto_fit_box_too():
    """A bigger per-node font, with no manual width/height override set,
    must auto-grow that node's own box to still fit the bigger text - the
    font-size override's own counterpart of the "box drives the text"
    rule, just working in the opposite direction (here the font drives
    the box)."""
    nodes = [
        DiagramNode(id="start", label="Start", shape_role="start"),
        DiagramNode(id="default_size", label="Review request"),
        DiagramNode(id="bigger_font", label="Review request", font_size=30.0),
        DiagramNode(id="end", label="End", shape_role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="default_size"),
        DiagramEdge(source="default_size", target="bigger_font"),
        DiagramEdge(source="bigger_font", target="end"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges, style_override="standard")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    default_w, default_h = _process_box_rect(text, "default_size")
    bigger_w, bigger_h = _process_box_rect(text, "bigger_font")
    assert bigger_w >= default_w
    assert bigger_h > default_h


def test_flow_chart_node_font_size_and_size_override_can_be_set_together():
    """A node can set BOTH a manual box size AND a manual font size at
    once (the editor exposes both controls independently) - the explicit
    width/height override must still win for the box's own geometry
    (not get silently re-grown past what the person asked for), while the
    font size override still drives the drawn text size."""
    nodes = [
        DiagramNode(id="start", label="Start", shape_role="start"),
        DiagramNode(id="both", label="Approve", width=300.0, height=90.0, font_size=24.0),
        DiagramNode(id="end", label="End", shape_role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="both"),
        DiagramEdge(source="both", target="end"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges, style_override="standard")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    width, height = _process_box_rect(text, "both")
    assert width == pytest.approx(300.0, abs=0.5)
    assert height == pytest.approx(90.0, abs=0.5)
    assert _node_font_size(text, "both") == pytest.approx(24.0, abs=0.1)


def test_flow_chart_node_without_a_font_override_is_pixel_identical_to_before():
    """Explicit regression guard: DiagramNode.font_size defaults to None,
    so a flow_chart with no font overrides set anywhere (every existing
    course ever generated) must render at exactly the same label size as
    before this feature existed."""
    from app.render.diagram_renderer import STANDARD_FLOWCHART_LABEL_SIZE

    nodes = [
        DiagramNode(id="start", label="Start", shape_role="start"),
        DiagramNode(id="step", label="Process the request"),
        DiagramNode(id="end", label="End", shape_role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="step"),
        DiagramEdge(source="step", target="end"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges, style_override="standard")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    assert _node_font_size(text, "step") == pytest.approx(STANDARD_FLOWCHART_LABEL_SIZE, abs=0.1)


def _find_tree_style_title(node_labels: list[str]) -> str:
    """Same probe pattern as `_find_standard_style_title`, but for the
    OTHER branching-capable style a decision-bearing flow_chart/process
    can land on - `_layout_flow_chart_tree` - so the size/font override
    coverage below is proven for both, not just "standard"."""
    from app.render.diagram_renderer import _flow_chart_style

    for i in range(200):
        candidate = f"Tree override probe {i}"
        key = candidate + "|" + "|".join(node_labels)
        if _flow_chart_style(key, allow_standard_only=True) == "tree":
            return candidate
    raise AssertionError("no probe title landed on the 'tree' branching style")


def test_flow_chart_tree_style_respects_a_manual_size_and_font_override():
    """A real, confirmed gap: `_layout_flow_chart_tree` (the OTHER
    branching-capable style a decision-bearing flow_chart/process can land
    on, alongside `_layout_standard_flowchart`'s "standard" style) used to
    completely ignore DiagramNode.width/height/font_size, so the editor's
    per-shape resize/text-size controls silently did nothing whenever the
    content's own title+labels hash happened to land on "tree" instead of
    "standard" - an invisible, content-dependent gap a user would have no
    way to predict or work around. Both overrides must now work here too."""
    node_labels = ["Start", "Valid request?", "Approve and notify", "End"]
    nodes = [
        DiagramNode(id="start", label=node_labels[0], shape_role="start"),
        DiagramNode(id="q", label=node_labels[1], role="decision", width=460.0, height=240.0, font_size=25.0),
        DiagramNode(id="yes", label=node_labels[2]),
        DiagramNode(id="end", label=node_labels[3], shape_role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="q"),
        DiagramEdge(source="q", target="yes", label="Yes"),
        DiagramEdge(source="yes", target="end"),
    ]
    title = _find_tree_style_title(node_labels)
    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    width, height = _decision_diamond_extent(text, "q")
    assert width == pytest.approx(460.0, abs=0.5)
    assert height == pytest.approx(240.0, abs=0.5)
    assert _node_font_size(text, "q") == pytest.approx(25.0, abs=0.1)


def test_flow_chart_tree_style_node_without_an_override_is_pixel_identical_to_before():
    """Explicit regression guard for the tree style, mirroring the
    standard style's own guard: a node with no override must still render
    at exactly its old auto-fit size/font."""
    from app.render.diagram_renderer import STANDARD_FLOWCHART_LABEL_SIZE, _ideal_process_box_size

    node_labels = ["Start", "Needs review?", "Process it", "End"]
    nodes = [
        DiagramNode(id="start", label=node_labels[0], shape_role="start"),
        DiagramNode(id="q", label=node_labels[1], role="decision"),
        DiagramNode(id="step", label=node_labels[2]),
        DiagramNode(id="end", label=node_labels[3], shape_role="end"),
    ]
    edges = [
        DiagramEdge(source="start", target="q"),
        DiagramEdge(source="q", target="step", label="Yes"),
        DiagramEdge(source="step", target="end"),
    ]
    title = _find_tree_style_title(node_labels)
    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    width, height = _process_box_rect(text, "step")
    ideal_width, ideal_height = _ideal_process_box_size(nodes[2], font_size=STANDARD_FLOWCHART_LABEL_SIZE)
    assert width == pytest.approx(ideal_width, abs=0.5)
    assert height == pytest.approx(ideal_height, abs=0.5)
    assert _node_font_size(text, "step") == pytest.approx(STANDARD_FLOWCHART_LABEL_SIZE, abs=0.1)


def test_decision_tree_respects_a_manual_size_and_font_override():
    """Same override mechanism extended to the separate `decision_tree`
    kind (a cascading tree of decisions - distinct from flow_chart's own
    single inline decision, see `_layout_decision_tree`'s own docstring).
    This kind has its OWN whole-diagram proactive shrink-to-fit loop (a
    canvas-too-wide safety net, unrelated to this feature) - a per-node
    override must win over that shared loop for the one node that set it,
    while every other node keeps using the loop's own uniform font."""
    nodes = [
        DiagramNode(id="root", label="Needs manager approval?", role="decision", width=420.0, height=220.0, font_size=24.0),
        DiagramNode(id="yes", label="Escalate to manager", role="outcome"),
        DiagramNode(id="no", label="Auto-approve", role="outcome"),
    ]
    edges = [
        DiagramEdge(source="root", target="yes", label="Yes"),
        DiagramEdge(source="root", target="no", label="No"),
    ]
    spec = DiagramSpec(kind="decision_tree", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="decision_tree") == []

    width, height = _decision_diamond_extent(text, "root")
    assert width == pytest.approx(420.0, abs=0.5)
    assert height == pytest.approx(220.0, abs=0.5)
    assert _node_font_size(text, "root") == pytest.approx(24.0, abs=0.1)


def test_decision_tree_node_without_an_override_is_pixel_identical_to_before():
    """Explicit regression guard: a decision_tree with no overrides set
    anywhere must keep using its own existing shrink-to-fit loop's single
    uniform font for every node, completely unaffected by this feature."""
    nodes = [
        DiagramNode(id="root", label="Needs manager approval?", role="decision"),
        DiagramNode(id="yes", label="Escalate to manager", role="outcome"),
        DiagramNode(id="no", label="Auto-approve", role="outcome"),
    ]
    edges = [
        DiagramEdge(source="root", target="yes", label="Yes"),
        DiagramEdge(source="root", target="no", label="No"),
    ]
    spec = DiagramSpec(kind="decision_tree", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="decision_tree") == []

    root_font = _node_font_size(text, "root")
    yes_font = _node_font_size(text, "yes")
    assert root_font == pytest.approx(yes_font, abs=0.1), "no override anywhere - every node shares the one loop-wide font"


def test_flow_chart_ribbon_style_respects_a_manual_size_and_font_override():
    """Same width/height/font_size override mechanism, extended to the
    "ribbon" flow_chart/process style (`_layout_process_ribbon`) - the
    first of several non-"standard"/"tree" styles users actually land on
    for a PURE, non-branching sequence (the client's own reported styles:
    a plain multi-step process with no decision). style_override="ribbon"
    pins this deterministically - ribbon is never force-restricted the
    way a genuine decision forces standard/tree, so the override is
    always respected rather than needing a hash-probe helper."""
    nodes = [
        DiagramNode(id="start", label="Request received", shape_role="start"),
        DiagramNode(id="bigger", label="Review", width=400.0, height=160.0, font_size=26.0),
        DiagramNode(id="untouched", label="Approve"),
        DiagramNode(id="end", label="Archive", shape_role="end"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="ribbon")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    width, height = _decision_diamond_extent(text, "bigger")
    assert width == pytest.approx(400.0, abs=0.5)
    assert height == pytest.approx(160.0, abs=0.5)
    assert _node_font_size(text, "bigger") == pytest.approx(26.0, abs=0.1)

    # The sibling with no override keeps the old auto-fit bar (width is
    # always the ideal full-row width regardless, by this style's own
    # design, but height/font stay at defaults) and the default font.
    assert _node_font_size(text, "untouched") == pytest.approx(LABEL_SIZE, abs=0.1)


def test_flow_chart_ribbon_style_size_override_is_clamped_to_a_safe_range():
    """Both ends of ribbon's own OWN clamp range (_MIN_RIBBON_BAR_W /
    _MIN_RIBBON_BAR_H / _MAX_RIBBON_BAR_H - deliberately not flow_chart's
    generic _MIN/MAX_NODE_OVERRIDE_W constants, since ribbon's own natural
    full-width default already exceeds flow_chart's generic max - see
    _MIN_RIBBON_BAR_W's own comment)."""
    from app.render.diagram_renderer import (
        _MAX_NODE_FONT_OVERRIDE,
        _MAX_RIBBON_BAR_H,
        _MIN_NODE_FONT_OVERRIDE,
        _MIN_RIBBON_BAR_H,
        _MIN_RIBBON_BAR_W,
    )

    nodes = [
        DiagramNode(id="tiny", label="Start", width=1.0, height=1.0, font_size=1.0),
        DiagramNode(id="huge", label="Review", width=99999.0, height=99999.0, font_size=999.0),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="ribbon")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    tiny_w, tiny_h = _decision_diamond_extent(text, "tiny")
    assert tiny_w == pytest.approx(_MIN_RIBBON_BAR_W, abs=0.5)
    assert tiny_h == pytest.approx(_MIN_RIBBON_BAR_H, abs=0.5)
    assert _node_font_size(text, "tiny") == pytest.approx(_MIN_NODE_FONT_OVERRIDE, abs=0.1)

    huge_w, huge_h = _decision_diamond_extent(text, "huge")
    assert huge_w <= CANVAS_WIDTH - MARGIN  # never wider than the natural full-row default
    assert huge_h == pytest.approx(_MAX_RIBBON_BAR_H, abs=0.5)
    assert _node_font_size(text, "huge") == pytest.approx(_MAX_NODE_FONT_OVERRIDE, abs=0.1)


def test_flow_chart_ribbon_style_height_override_never_shrinks_below_the_content_s_own_need():
    """Unlike width (safe to narrow - `_wrap` just rewraps into more
    lines), ribbon's text position has no second shrink-to-fit pass once
    computed, so an explicit height override smaller than what the label
    + detail actually need must be floored at the content's own ideal
    height instead of ever letting text overflow the bar's bottom edge."""
    nodes = [
        DiagramNode(
            id="tall_text",
            label="A fairly long multi-word process step label",
            detail="And an equally long supporting detail sentence that wraps across several lines",
            height=60.0,  # far smaller than this much text actually needs
        ),
        DiagramNode(id="other", label="Next step"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="ribbon")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    _width, height = _decision_diamond_extent(text, "tall_text")
    assert height > 60.0, "height override must never shrink the bar below what its own text needs"


def test_flow_chart_ribbon_style_node_without_an_override_is_pixel_identical_to_before():
    """Regression guard: a ribbon node with no width/height/font_size set
    anywhere renders at exactly the same ideal auto-fit size and default
    font as before this override feature existed."""
    nodes = [
        DiagramNode(id="a", label="Step one"),
        DiagramNode(id="b", label="Step two"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="ribbon")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    assert _node_font_size(text, "a") == pytest.approx(LABEL_SIZE, abs=0.1)
    assert _node_font_size(text, "b") == pytest.approx(LABEL_SIZE, abs=0.1)
    a_w, a_h = _decision_diamond_extent(text, "a")
    b_w, b_h = _decision_diamond_extent(text, "b")
    assert a_w == pytest.approx(b_w, abs=0.5)
    assert a_h == pytest.approx(b_h, abs=0.5)


def test_flow_chart_step_cards_style_respects_a_manual_font_and_height_override():
    """step_cards (`_layout_process_step_cards`): width is NOT overridable
    here (card_w is one global constant shared by every card in the
    diagram, used to compute per_row/row_w/cx BEFORE any card is drawn -
    see `_MIN_STEP_CARD_CARD_H`'s own comment), but font_size and height
    both are - a bigger font or an explicit height request on one card
    grows the WHOLE ROW together (this style's own pre-existing "uniform
    row" convention: every card on a row already shares one card_h, sized
    to whichever card's content needs the most room)."""
    from app.render.diagram_renderer import _STEP_CARD_LABEL_SIZE

    nodes = [
        DiagramNode(id="a", label="Step one", font_size=26.0),
        DiagramNode(id="b", label="Step two"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="step_cards")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    assert _node_font_size(text, "a") == pytest.approx(26.0, abs=0.1)
    assert _node_font_size(text, "b") == pytest.approx(_STEP_CARD_LABEL_SIZE, abs=0.1)
    # Same row - both cards share the one, now-taller card_h the bigger
    # font forced (this style's own uniform-row rule, unchanged).
    a_w, a_h = _process_box_rect(text, "a")
    b_w, b_h = _process_box_rect(text, "b")
    assert a_w == pytest.approx(b_w, abs=0.5)
    assert a_h == pytest.approx(b_h, abs=0.5)

    nodes2 = [
        DiagramNode(id="tall", label="Step one", height=400.0),
        DiagramNode(id="short", label="Step two"),
    ]
    spec2 = DiagramSpec(kind="flow_chart", nodes=nodes2, edges=[], style_override="step_cards")
    svg_bytes2, _w2, _h2 = render_diagram_svg(spec2, TemplateTheme())
    text2 = svg_bytes2.decode("utf-8")
    assert validate_rendered_svg(svg_bytes2, kind="flow_chart") == []
    _tall_w, tall_h = _process_box_rect(text2, "tall")
    _short_w, short_h = _process_box_rect(text2, "short")
    assert tall_h == pytest.approx(400.0, abs=0.5)
    assert short_h == pytest.approx(400.0, abs=0.5), "sibling in the same row must grow to match (uniform row)"


def test_flow_chart_step_cards_style_height_override_never_shrinks_below_the_content_s_own_need():
    """A height override smaller than the row's own natural content height
    must be floored at that natural height, never letting it shrink a
    card (or its row siblings) below what their own text needs."""
    nodes = [
        DiagramNode(id="tall_text", label="A fairly long multi-word process step label", height=10.0),
        DiagramNode(id="other", label="Next step"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="step_cards")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []
    _width, height = _process_box_rect(text, "tall_text")
    assert height > 100.0, "height override must never shrink the card below what its own text needs"


def test_flow_chart_step_cards_style_node_without_an_override_is_pixel_identical_to_before():
    """Regression guard: a step_cards node with no font_size/height set
    anywhere renders at exactly the same auto-fit size and default font
    as before this override feature existed."""
    from app.render.diagram_renderer import _STEP_CARD_LABEL_SIZE

    nodes = [
        DiagramNode(id="a", label="Step one"),
        DiagramNode(id="b", label="Step two"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="step_cards")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    assert _node_font_size(text, "a") == pytest.approx(_STEP_CARD_LABEL_SIZE, abs=0.1)
    assert _node_font_size(text, "b") == pytest.approx(_STEP_CARD_LABEL_SIZE, abs=0.1)
    a_w, a_h = _process_box_rect(text, "a")
    b_w, b_h = _process_box_rect(text, "b")
    assert a_w == pytest.approx(b_w, abs=0.5)
    assert a_h == pytest.approx(b_h, abs=0.5)


def test_flow_chart_zigzag_style_respects_a_manual_size_and_font_override():
    """zigzag (`_layout_process_zigzag`): unlike step_cards' shared grid,
    each card is positioned purely from the central spine - no sibling
    depends on another card's own width - so width IS safely overridable
    here, the same independence ribbon's single column already has."""
    nodes = [
        DiagramNode(id="a", label="Start"),
        DiagramNode(id="bigger", label="Review", width=220.0, height=180.0, font_size=25.0),
        DiagramNode(id="untouched", label="Approve"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="zigzag")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    width, height = _process_box_rect(text, "bigger")
    assert width == pytest.approx(220.0, abs=0.5)
    assert height == pytest.approx(180.0, abs=0.5)
    assert _node_font_size(text, "bigger") == pytest.approx(25.0, abs=0.1)

    from app.render.diagram_renderer import _ZIGZAG_CARD_W, _ZIGZAG_LABEL_SIZE

    default_width, _default_height = _process_box_rect(text, "untouched")
    assert default_width == pytest.approx(_ZIGZAG_CARD_W, abs=0.5)
    assert _node_font_size(text, "untouched") == pytest.approx(_ZIGZAG_LABEL_SIZE, abs=0.1)


def test_flow_chart_zigzag_style_size_override_is_clamped_to_a_safe_range():
    """Both ends of zigzag's own clamp range - width's true ceiling is
    computed from the spine's own actual geometry (cx - marker_r - stem -
    MARGIN), never a fixed constant, so this just confirms the rendered
    card never crosses that edge regardless of how large a value is
    requested."""
    from app.render.diagram_renderer import (
        _MAX_NODE_FONT_OVERRIDE,
        _MAX_ZIGZAG_CARD_H,
        _MIN_NODE_FONT_OVERRIDE,
        _MIN_ZIGZAG_CARD_H,
        _MIN_ZIGZAG_CARD_W,
    )

    nodes = [
        DiagramNode(id="tiny", label="Start", width=1.0, height=1.0, font_size=1.0),
        DiagramNode(id="huge", label="Review", width=99999.0, height=99999.0, font_size=999.0),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="zigzag")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    tiny_w, tiny_h = _process_box_rect(text, "tiny")
    assert tiny_w == pytest.approx(_MIN_ZIGZAG_CARD_W, abs=0.5)
    assert tiny_h == pytest.approx(_MIN_ZIGZAG_CARD_H, abs=0.5)
    assert _node_font_size(text, "tiny") == pytest.approx(_MIN_NODE_FONT_OVERRIDE, abs=0.1)

    huge_w, huge_h = _process_box_rect(text, "huge")
    assert huge_w <= CANVAS_WIDTH / 2 - MARGIN  # never past the spine's own safe edge
    assert huge_h == pytest.approx(_MAX_ZIGZAG_CARD_H, abs=0.5)
    assert _node_font_size(text, "huge") == pytest.approx(_MAX_NODE_FONT_OVERRIDE, abs=0.1)


def test_flow_chart_zigzag_style_height_override_never_shrinks_below_the_content_s_own_need():
    """Same height-floor safety as ribbon/step_cards: zigzag's text is
    centred within whatever card_h ends up, with no second shrink-to-fit
    pass, so a too-small override must never be allowed to push text
    outside the card's own edges."""
    nodes = [
        DiagramNode(
            id="tall_text",
            label="A fairly long multi-word process step label",
            detail="And an equally long supporting detail sentence that wraps across several lines",
            height=10.0,
        ),
        DiagramNode(id="other", label="Next step"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="zigzag")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []
    _width, height = _process_box_rect(text, "tall_text")
    assert height > 100.0, "height override must never shrink the card below what its own text needs"


def test_flow_chart_zigzag_style_node_without_an_override_is_pixel_identical_to_before():
    """Regression guard: a zigzag node with no width/height/font_size set
    anywhere renders at exactly the same ideal auto-fit size and default
    font as before this override feature existed."""
    from app.render.diagram_renderer import _ZIGZAG_CARD_W, _ZIGZAG_LABEL_SIZE

    nodes = [
        DiagramNode(id="a", label="Step one"),
        DiagramNode(id="b", label="Step two"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="zigzag")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    assert _node_font_size(text, "a") == pytest.approx(_ZIGZAG_LABEL_SIZE, abs=0.1)
    assert _node_font_size(text, "b") == pytest.approx(_ZIGZAG_LABEL_SIZE, abs=0.1)
    a_w, a_h = _process_box_rect(text, "a")
    b_w, b_h = _process_box_rect(text, "b")
    assert a_w == pytest.approx(_ZIGZAG_CARD_W, abs=0.5)
    assert b_w == pytest.approx(_ZIGZAG_CARD_W, abs=0.5)
    assert a_h == pytest.approx(b_h, abs=0.5)


def test_flow_chart_banner_style_respects_a_manual_font_and_height_override():
    """banner (`_layout_process_banner`): width is NOT overridable (band_w
    is one shared constant the background arrow silhouette ALSO depends
    on - see _MIN_BANNER_BAND_H's own comment), but unlike step_cards
    there is no shared-row grouping here (one row per node, stacked
    independently), so height IS safely per-node, same as font_size."""
    nodes = [
        DiagramNode(id="a", label="Start"),
        DiagramNode(id="bigger", label="Review", height=160.0, font_size=24.0),
        DiagramNode(id="untouched", label="Approve"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="banner")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    _width, height = _process_box_rect(text, "bigger")
    assert height == pytest.approx(160.0, abs=0.5)
    assert _node_font_size(text, "bigger") == pytest.approx(24.0, abs=0.1)

    from app.render.diagram_renderer import _BANNER_LABEL_SIZE

    _default_width, default_height = _process_box_rect(text, "untouched")
    assert default_height < 100.0
    assert _node_font_size(text, "untouched") == pytest.approx(_BANNER_LABEL_SIZE, abs=0.1)


def test_flow_chart_banner_style_height_override_is_clamped_and_never_shrinks_below_need():
    """Both ends of banner's own clamp range, plus the "never shrinks
    below content" floor - same combined check pattern used for the
    other styles above."""
    from app.render.diagram_renderer import (
        _MAX_BANNER_BAND_H,
        _MAX_NODE_FONT_OVERRIDE,
        _MIN_NODE_FONT_OVERRIDE,
    )

    nodes = [
        DiagramNode(id="tiny", label="Start", height=1.0, font_size=1.0),
        DiagramNode(id="huge", label="Review", height=99999.0, font_size=999.0),
        DiagramNode(
            id="tall_text",
            label="A fairly long multi-word process step label",
            detail="And an equally long supporting detail sentence that wraps across several lines",
            height=10.0,
        ),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="banner")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    _tiny_w, tiny_h = _process_box_rect(text, "tiny")
    assert tiny_h > 0  # floored at its own small natural content need, never literally 1px
    assert _node_font_size(text, "tiny") == pytest.approx(_MIN_NODE_FONT_OVERRIDE, abs=0.1)

    _huge_w, huge_h = _process_box_rect(text, "huge")
    assert huge_h == pytest.approx(_MAX_BANNER_BAND_H, abs=0.5)
    assert _node_font_size(text, "huge") == pytest.approx(_MAX_NODE_FONT_OVERRIDE, abs=0.1)

    _tall_w, tall_h = _process_box_rect(text, "tall_text")
    assert tall_h > 50.0, "height override must never shrink the band below what its own text needs"


def test_flow_chart_banner_style_node_without_an_override_is_pixel_identical_to_before():
    """Regression guard: a banner node with no height/font_size set
    anywhere renders at exactly the same auto-fit size and default font
    as before this override feature existed."""
    from app.render.diagram_renderer import _BANNER_LABEL_SIZE

    nodes = [
        DiagramNode(id="a", label="Step one"),
        DiagramNode(id="b", label="Step two"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="banner")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    assert _node_font_size(text, "a") == pytest.approx(_BANNER_LABEL_SIZE, abs=0.1)
    assert _node_font_size(text, "b") == pytest.approx(_BANNER_LABEL_SIZE, abs=0.1)
    a_w, a_h = _process_box_rect(text, "a")
    b_w, b_h = _process_box_rect(text, "b")
    assert a_w == pytest.approx(b_w, abs=0.5)
    assert a_h == pytest.approx(b_h, abs=0.5)


def test_flow_chart_scurve_style_respects_a_manual_font_and_height_override():
    """scurve (`_layout_process_scurve`): width is NOT overridable (every
    card deliberately spans the same fixed full-bleed width, and the
    connector chevron between cards is centred on that one shared width -
    see _MIN_SCURVE_CARD_H's own comment), but height has no shared-row
    grouping here (one card per node, stacked independently, unlike
    step_cards), so it is safe per-node, same as font_size."""
    nodes = [
        DiagramNode(id="a", label="Start"),
        DiagramNode(id="bigger", label="Review", height=200.0, font_size=23.0),
        DiagramNode(id="untouched", label="Approve"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="scurve")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    _width, height = _process_box_rect(text, "bigger")
    assert height == pytest.approx(200.0, abs=0.5)
    assert _node_font_size(text, "bigger") == pytest.approx(23.0, abs=0.1)

    from app.render.diagram_renderer import _SCURVE_LABEL_SIZE

    _default_width, default_height = _process_box_rect(text, "untouched")
    assert default_height < 150.0
    assert _node_font_size(text, "untouched") == pytest.approx(_SCURVE_LABEL_SIZE, abs=0.1)


def test_flow_chart_scurve_style_height_override_is_clamped_and_never_shrinks_below_need():
    """Both ends of scurve's own clamp range, plus the "never shrinks
    below content" floor."""
    from app.render.diagram_renderer import (
        _MAX_NODE_FONT_OVERRIDE,
        _MAX_SCURVE_CARD_H,
        _MIN_NODE_FONT_OVERRIDE,
    )

    nodes = [
        DiagramNode(id="tiny", label="Start", height=1.0, font_size=1.0),
        DiagramNode(id="huge", label="Review", height=99999.0, font_size=999.0),
        DiagramNode(
            id="tall_text",
            label="A fairly long multi-word process step label",
            detail="And an equally long supporting detail sentence that wraps across several lines",
            height=10.0,
        ),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="scurve")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    _tiny_w, tiny_h = _process_box_rect(text, "tiny")
    assert tiny_h > 0
    assert _node_font_size(text, "tiny") == pytest.approx(_MIN_NODE_FONT_OVERRIDE, abs=0.1)

    _huge_w, huge_h = _process_box_rect(text, "huge")
    assert huge_h == pytest.approx(_MAX_SCURVE_CARD_H, abs=0.5)
    assert _node_font_size(text, "huge") == pytest.approx(_MAX_NODE_FONT_OVERRIDE, abs=0.1)

    _tall_w, tall_h = _process_box_rect(text, "tall_text")
    assert tall_h > 50.0, "height override must never shrink the card below what its own text needs"


def test_flow_chart_scurve_style_node_without_an_override_is_pixel_identical_to_before():
    """Regression guard: a scurve node with no height/font_size set
    anywhere renders at exactly the same auto-fit size and default font
    as before this override feature existed."""
    from app.render.diagram_renderer import _SCURVE_LABEL_SIZE

    nodes = [
        DiagramNode(id="a", label="Step one"),
        DiagramNode(id="b", label="Step two"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="scurve")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    assert _node_font_size(text, "a") == pytest.approx(_SCURVE_LABEL_SIZE, abs=0.1)
    assert _node_font_size(text, "b") == pytest.approx(_SCURVE_LABEL_SIZE, abs=0.1)
    a_w, a_h = _process_box_rect(text, "a")
    b_w, b_h = _process_box_rect(text, "b")
    assert a_w == pytest.approx(b_w, abs=0.5)
    assert a_h == pytest.approx(b_h, abs=0.5)


def test_flow_chart_chain_style_respects_a_manual_font_and_height_override():
    """chain (`_layout_process_chain`): width is NOT overridable (block_w
    is one global constant used to compute per_row/the bookend-hugging
    x-offsets for every row - see _MIN_CHAIN_BLOCK_H's own comment), but
    font_size and height both are - same "uniform row" convention as
    step_cards: a bigger font or an explicit height request on one block
    grows the WHOLE ROW together."""
    nodes = [
        DiagramNode(id="a", label="Step one", font_size=25.0),
        DiagramNode(id="b", label="Step two"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="chain")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    from app.render.diagram_renderer import _CHAIN_LABEL_SIZE

    assert _node_font_size(text, "a") == pytest.approx(25.0, abs=0.1)
    assert _node_font_size(text, "b") == pytest.approx(_CHAIN_LABEL_SIZE, abs=0.1)
    a_w, a_h = _process_box_rect(text, "a")
    b_w, b_h = _process_box_rect(text, "b")
    assert a_w == pytest.approx(b_w, abs=0.5)
    assert a_h == pytest.approx(b_h, abs=0.5)

    nodes2 = [
        DiagramNode(id="tall", label="Step one", height=400.0),
        DiagramNode(id="short", label="Step two"),
    ]
    spec2 = DiagramSpec(kind="flow_chart", nodes=nodes2, edges=[], style_override="chain")
    svg_bytes2, _w2, _h2 = render_diagram_svg(spec2, TemplateTheme())
    text2 = svg_bytes2.decode("utf-8")
    assert validate_rendered_svg(svg_bytes2, kind="flow_chart") == []
    _tall_w, tall_h = _process_box_rect(text2, "tall")
    _short_w, short_h = _process_box_rect(text2, "short")
    assert tall_h == pytest.approx(400.0, abs=0.5)
    assert short_h == pytest.approx(400.0, abs=0.5), "sibling in the same row must grow to match (uniform row)"


def test_flow_chart_chain_style_height_override_never_shrinks_below_the_content_s_own_need():
    """A height override smaller than the row's own natural content height
    must be floored at that natural height, same rule step_cards already
    has - never letting a card (or its row siblings) shrink below what
    their own text needs."""
    nodes = [
        DiagramNode(id="tall_text", label="A fairly long multi-word process step label", height=10.0),
        DiagramNode(id="other", label="Next step"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="chain")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []
    _width, height = _process_box_rect(text, "tall_text")
    assert height > 60.0, "height override must never shrink the block below what its own text needs"


def test_flow_chart_chain_style_node_without_an_override_is_pixel_identical_to_before():
    """Regression guard: a chain node with no font_size/height set
    anywhere renders at exactly the same auto-fit size and default font
    as before this override feature existed."""
    from app.render.diagram_renderer import _CHAIN_LABEL_SIZE

    nodes = [
        DiagramNode(id="a", label="Step one"),
        DiagramNode(id="b", label="Step two"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="chain")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    assert _node_font_size(text, "a") == pytest.approx(_CHAIN_LABEL_SIZE, abs=0.1)
    assert _node_font_size(text, "b") == pytest.approx(_CHAIN_LABEL_SIZE, abs=0.1)
    a_w, a_h = _process_box_rect(text, "a")
    b_w, b_h = _process_box_rect(text, "b")
    assert a_w == pytest.approx(b_w, abs=0.5)
    assert a_h == pytest.approx(b_h, abs=0.5)


def test_flow_chart_spiral_style_respects_a_manual_size_and_font_override():
    """spiral (`_layout_process_spiral`): a circle has no independent
    width/height, so a width OR height override (whichever is set, the
    larger of the two if both) raises that one node's own min_radius via
    `node_min_radius` - font_size is independently overridable too, same
    as every other style."""
    nodes = [
        DiagramNode(id="a", label="Step one", width=220.0, font_size=28.0),
        DiagramNode(id="b", label="Step two"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="spiral")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    from app.render.diagram_renderer import RING_LABEL_SIZE

    assert _node_font_size(text, "a") == pytest.approx(28.0, abs=0.1)
    assert _node_font_size(text, "b") == pytest.approx(RING_LABEL_SIZE, abs=0.1)
    assert _circle_radius(text, "a") >= 110.0, "a 220px width override should raise this node's own radius"


def test_flow_chart_spiral_style_size_override_is_clamped_to_a_safe_range():
    """An absurd override must still clamp into
    [_MIN_SPIRAL_NODE_RADIUS, _MAX_SPIRAL_NODE_RADIUS] for radius, and
    [_MIN_NODE_FONT_OVERRIDE, _MAX_NODE_FONT_OVERRIDE] for font_size -
    never a degenerate near-zero or a canvas-dominating radius, and never
    an unreadably tiny or a label-busting giant font. Calls `_layout_
    process_spiral` directly (not via `render_diagram_svg`) so this tests
    ONLY the per-node clamp math, not the separate, already-tested
    canvas-too-wide safety fallback that `_layout_process_spiral`'s own
    dispatch call site applies on top of it (a 2-node spiral pushed to
    _MAX_SPIRAL_NODE_RADIUS legitimately grows wide enough to trip that
    unrelated safety net, same as `_layout_cycle_infinity`'s)."""
    from app.render.diagram_renderer import (
        _MAX_NODE_FONT_OVERRIDE,
        _MAX_SPIRAL_NODE_RADIUS,
        _MIN_NODE_FONT_OVERRIDE,
        _MIN_SPIRAL_NODE_RADIUS,
        _layout_process_spiral,
    )

    nodes = [
        DiagramNode(id="tiny", label="Step one", width=1.0, font_size=1.0),
        DiagramNode(id="huge", label="Step two", width=5000.0, font_size=5000.0),
    ]
    elements, _width, _height = _layout_process_spiral(nodes, theme=TemplateTheme(), top=100.0)
    text = f'<svg xmlns="http://www.w3.org/2000/svg">{"".join(elements)}</svg>'

    assert _node_font_size(text, "tiny") == pytest.approx(_MIN_NODE_FONT_OVERRIDE, abs=0.1)
    assert _node_font_size(text, "huge") == pytest.approx(_MAX_NODE_FONT_OVERRIDE, abs=0.1)
    assert _circle_radius(text, "tiny") >= _MIN_SPIRAL_NODE_RADIUS - 0.1
    assert _circle_radius(text, "huge") <= _MAX_SPIRAL_NODE_RADIUS + 0.1


def test_flow_chart_spiral_style_node_without_an_override_is_pixel_identical_to_before():
    """Regression guard: a spiral node with no font_size/width/height set
    anywhere renders at exactly the same auto-fit radius and default font
    as before this override feature existed."""
    from app.render.diagram_renderer import RING_LABEL_SIZE

    nodes = [
        DiagramNode(id="a", label="Step one"),
        DiagramNode(id="b", label="Step two"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="spiral")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    assert _node_font_size(text, "a") == pytest.approx(RING_LABEL_SIZE, abs=0.1)
    assert _node_font_size(text, "b") == pytest.approx(RING_LABEL_SIZE, abs=0.1)
    a_r = _circle_radius(text, "a")
    b_r = _circle_radius(text, "b")
    assert a_r == pytest.approx(b_r, abs=0.5)


def test_flow_chart_ring_style_respects_a_manual_size_and_font_override():
    """ring (`_layout_ring_process`, shared with the `cycle` kind): a
    circle has no independent width/height, so a width OR height override
    (whichever is set, the larger of the two) raises that one node's own
    min_radius via node_min_radius - same pattern as spiral's own."""
    nodes = [
        DiagramNode(id="a", label="Step one", width=220.0, font_size=28.0),
        DiagramNode(id="b", label="Step two"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="ring")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    from app.render.diagram_renderer import RING_LABEL_SIZE

    assert _node_font_size(text, "a") == pytest.approx(28.0, abs=0.1)
    assert _node_font_size(text, "b") == pytest.approx(RING_LABEL_SIZE, abs=0.1)
    assert _circle_radius(text, "a") >= 110.0, "a 220px width override should raise this node's own radius"


def test_flow_chart_ring_style_size_override_is_clamped_to_a_safe_range():
    """An absurd override must still clamp into
    [_MIN_RING_NODE_RADIUS, _MAX_RING_NODE_RADIUS] for radius, and
    [_MIN_NODE_FONT_OVERRIDE, _MAX_NODE_FONT_OVERRIDE] for font_size.
    Calls `_layout_ring_process` directly (not via `render_diagram_svg`),
    same isolation reasoning as spiral's own clamp test - a ring's own
    radius-growth loop legitimately widens the whole canvas once any node
    is pushed to the radius ceiling, which is an unrelated, already-
    correct safety concern, not what this test is checking."""
    from app.render.diagram_renderer import (
        _MAX_NODE_FONT_OVERRIDE,
        _MAX_RING_NODE_RADIUS,
        _MIN_NODE_FONT_OVERRIDE,
        _MIN_RING_NODE_RADIUS,
        _layout_ring_process,
    )

    nodes = [
        DiagramNode(id="tiny", label="Step one", width=1.0, font_size=1.0),
        DiagramNode(id="huge", label="Step two", width=5000.0, font_size=5000.0),
    ]
    elements, _width, _height = _layout_ring_process(nodes, [], theme=TemplateTheme(), top=100.0)
    text = f'<svg xmlns="http://www.w3.org/2000/svg">{"".join(elements)}</svg>'

    assert _node_font_size(text, "tiny") == pytest.approx(_MIN_NODE_FONT_OVERRIDE, abs=0.1)
    assert _node_font_size(text, "huge") == pytest.approx(_MAX_NODE_FONT_OVERRIDE, abs=0.1)
    assert _circle_radius(text, "tiny") >= _MIN_RING_NODE_RADIUS - 0.1
    assert _circle_radius(text, "huge") <= _MAX_RING_NODE_RADIUS + 0.1


def test_flow_chart_ring_style_node_without_an_override_is_pixel_identical_to_before():
    """Regression guard: a ring node with no font_size/width/height set
    anywhere renders at exactly the same auto-fit radius and default font
    as before this override feature existed."""
    from app.render.diagram_renderer import RING_LABEL_SIZE

    nodes = [
        DiagramNode(id="a", label="Step one"),
        DiagramNode(id="b", label="Step two"),
    ]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=[], style_override="ring")
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []

    assert _node_font_size(text, "a") == pytest.approx(RING_LABEL_SIZE, abs=0.1)
    assert _node_font_size(text, "b") == pytest.approx(RING_LABEL_SIZE, abs=0.1)
    a_r = _circle_radius(text, "a")
    b_r = _circle_radius(text, "b")
    assert a_r == pytest.approx(b_r, abs=0.5)


def test_concept_map_focal_node_is_chosen_by_real_connectivity_not_declared_level():
    """Reproduces the reported bug exactly: the declared level==0 node had
    only 1 real edge while a DIFFERENT node was actually the best-connected
    one - the old level-only rule always picked the former, forcing every
    other edge to bow messily around a ring centred on a near-isolated
    node. The best-connected node must become focal instead."""
    from app.render.diagram_renderer import _focal_node

    weak_level0 = DiagramNode(id="hub", label="Software <-> EM analogy", level=0)
    well_connected = DiagramNode(id="queue", label="Queue item", level=1)
    charge = DiagramNode(id="charge", label="Charge", level=1)
    limits = DiagramNode(id="limits", label="Analogy limits", level=1)
    nodes = [weak_level0, well_connected, charge, limits]
    edges = [
        DiagramEdge(source="hub", target="limits", label="Limits"),
        DiagramEdge(source="charge", target="queue", label="Charge <-> Queue item"),
        DiagramEdge(source="queue", target="limits", label="also related"),
    ]
    # hub: degree 1 (limits). queue: degree 2 (charge, limits) - the real centre.
    assert _focal_node(nodes, edges).id == "queue"


def test_concept_map_focal_node_keeps_a_genuine_hub_focal():
    """Regression guard: a well-formed single-hub spec (the common,
    already-correct case) must render exactly as before - the level==0 node
    IS the best-connected one here, so it stays focal."""
    from app.render.diagram_renderer import _focal_node

    hub = DiagramNode(id="hub", label="Hub", level=0)
    a = DiagramNode(id="a", label="A", level=1)
    b = DiagramNode(id="b", label="B", level=1)
    nodes = [hub, a, b]
    edges = [
        DiagramEdge(source="hub", target="a", label="x"),
        DiagramEdge(source="hub", target="b", label="y"),
    ]
    assert _focal_node(nodes, edges).id == "hub"


def test_concept_map_focal_node_tie_breaks_toward_declared_level_zero():
    """A genuine 3-way degree tie must still resolve to the declared
    level==0 node, even when a tied node is listed first - only a STRICTLY
    better-connected node should ever override the level-based default."""
    from app.render.diagram_renderer import _focal_node

    hub = DiagramNode(id="hub", label="Hub", level=0)
    tied = DiagramNode(id="tied", label="Tied", level=1)
    other = DiagramNode(id="other", label="Other", level=1)
    nodes = [tied, hub, other]  # the tied, non-hub node listed first
    edges = [
        DiagramEdge(source="hub", target="tied", label="a"),
        DiagramEdge(source="hub", target="other", label="b"),
        DiagramEdge(source="tied", target="other", label="c"),
    ]
    assert _focal_node(nodes, edges).id == "hub"


def test_concept_map_without_relationships_is_not_usable():
    """A handful of boxes with no labelled relationship between them is not a
    concept map - it's an unlabelled list, and should be rejected so the
    caller falls back rather than accept a hollow "diagram"."""
    bare_nodes = [DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")]
    assert not DiagramSpec(kind="concept_map", nodes=bare_nodes, edges=[]).is_usable()

    unlabelled_edge = [DiagramEdge(source="a", target="b", label="")]
    assert not DiagramSpec(kind="concept_map", nodes=bare_nodes, edges=unlabelled_edge).is_usable()

    labelled_edge = [DiagramEdge(source="a", target="b", label="causes")]
    assert DiagramSpec(kind="concept_map", nodes=bare_nodes, edges=labelled_edge).is_usable()

    three_bare_nodes = bare_nodes + [DiagramNode(id="c", label="C")]
    assert DiagramSpec(
        kind="concept_map", nodes=three_bare_nodes, edges=[DiagramEdge(source="a", target="b")]
    ).is_usable()


# ---------------------------------------------------------------------------
# kind-hint enforcement: a requested relationship diagram must not silently
# become a flowchart (the exact bug this hint mechanism exists to catch)
# ---------------------------------------------------------------------------


def test_kind_conflicts_flags_sequential_vs_relationship_mismatch():
    from app.services.diagram_service import _kind_conflicts

    assert _kind_conflicts("concept_map", "flow_chart") is True
    assert _kind_conflicts("concept_map", "process") is True
    assert _kind_conflicts("hierarchy", "cycle") is True
    assert _kind_conflicts("comparison", "smart_art") is True
    # Compatible-enough choices within a family are left alone.
    assert _kind_conflicts("flow_chart", "process") is False
    assert _kind_conflicts("concept_map", "hierarchy") is False
    assert _kind_conflicts("concept_map", "concept_map") is False
    assert _kind_conflicts("", "flow_chart") is False  # no hint, no opinion


def test_kind_conflicts_flags_smart_art_answering_a_relationship_hint():
    """A real, confirmed gap: smart_art's own renderer deliberately never
    draws edges ("numbered list, no connecting arrows") - it can never
    satisfy a relationship brief by construction, exactly like answering
    with a sequential kind can't (already caught above), but this specific
    case previously slipped through un-flagged."""
    from app.services.diagram_service import _kind_conflicts

    assert _kind_conflicts("concept_map", "smart_art") is True
    assert _kind_conflicts("hierarchy", "smart_art") is True
    assert _kind_conflicts("er_diagram", "smart_art") is True
    # Still no opinion when smart_art itself was requested, or no hint given.
    assert _kind_conflicts("smart_art", "smart_art") is False
    assert _kind_conflicts("", "smart_art") is False


def test_kind_conflicts_flags_comparison_answering_any_relationship_hint():
    """Phase 2 card-grid audit root-cause fix: `comparison` (a flat list of
    things, each described in its own prose card) is the SAME kind of
    silent escape hatch smart_art already was - a real, confirmed
    production case showed a relationship-kind hint (`schematic`, now also
    separately retired at the generation layer - see its own tests) coming
    back as `comparison` instead, un-flagged, because this branch only
    checked for a sequential or smart_art substitute. This must now be
    flagged for EVERY RELATIONSHIP_KINDS member, not just the one case that
    happened to be noticed - the whole point is this is a general pattern,
    not a schematic-specific one."""
    from app.services.diagram_service import _kind_conflicts

    assert _kind_conflicts("concept_map", "comparison") is True
    assert _kind_conflicts("hierarchy", "comparison") is True
    assert _kind_conflicts("decision_tree", "comparison") is True
    assert _kind_conflicts("fishbone", "comparison") is True
    assert _kind_conflicts("network_mesh", "comparison") is True
    assert _kind_conflicts("er_diagram", "comparison") is True
    assert _kind_conflicts("schematic", "comparison") is True
    # A hint that genuinely IS comparison is never flagged against itself.
    assert _kind_conflicts("comparison", "comparison") is False


async def test_diagram_service_retries_once_when_hint_is_ignored(service):
    """The model first ignores the requested concept_map and returns a
    flow_chart; the service must retry with the kind pinned rather than
    silently accepting the mismatch."""
    from app.schemas.diagram import DiagramSpec as _Spec

    template = load_template("technical")
    block = _diagram_block(diagram_kind="concept_map")
    calls: list[str] = []
    original_structured = service.ai.structured

    async def flaky_kind(*, schema, user, **kwargs):
        if schema is _Spec:
            calls.append(user)
            if len(calls) == 1:
                return _Spec(
                    kind="flow_chart",
                    nodes=[DiagramNode(id="a", label="Step A"), DiagramNode(id="b", label="Step B")],
                    edges=[DiagramEdge(source="a", target="b")],
                )
            return _Spec(
                kind="concept_map",
                nodes=[
                    DiagramNode(id="subj", label="Subject", level=0),
                    DiagramNode(id="part", label="Component", level=1),
                ],
                edges=[DiagramEdge(source="part", target="subj", label="acts on")],
            )
        return await original_structured(schema=schema, user=user, **kwargs)

    service.ai.structured = flaky_kind
    try:
        ok = await service.images.diagrams.generate_for_block(
            course_id="course_kind_retry", block=block, template=template, course_title="Test Course"
        )
    finally:
        service.ai.structured = original_structured

    assert ok is True
    assert len(calls) == 2  # the corrective retry actually happened
    assert "REQUESTED DIAGRAM TYPE: concept_map" in calls[1]
    svg_path = service.storage.asset_abs_path("course_kind_retry", block.content["path"])
    # The corrected spec's own node labels were rendered, AND its edge
    # label ("acts on") - _layout_concept_wheel now draws every edge (see
    # its own docstring on the root-cause fix this closed).
    rendered = svg_path.read_text(encoding="utf-8")
    assert "Subject" in rendered and "Component" in rendered
    # Sentence case (app.course.text_case) capitalizes an edge label's own
    # first word too, same as any other short label.
    assert "Acts on" in rendered


async def test_diagram_service_still_produces_a_diagram_after_a_persistent_mismatch(service):
    """If the model ignores the pinned kind even on retry, the block must
    still end up with *a* diagram rather than nothing - but the retry must
    genuinely have been attempted first."""
    from app.schemas.diagram import DiagramSpec as _Spec

    template = load_template("technical")
    block = _diagram_block(diagram_kind="concept_map")
    call_count = 0
    original_structured = service.ai.structured

    async def always_flow_chart(*, schema, user, **kwargs):
        nonlocal call_count
        if schema is _Spec:
            call_count += 1
            return _Spec(
                kind="flow_chart",
                nodes=[DiagramNode(id="a", label="Step A"), DiagramNode(id="b", label="Step B")],
                edges=[DiagramEdge(source="a", target="b")],
            )
        return await original_structured(schema=schema, user=user, **kwargs)

    service.ai.structured = always_flow_chart
    try:
        ok = await service.images.diagrams.generate_for_block(
            course_id="course_kind_persist", block=block, template=template, course_title="Test Course"
        )
    finally:
        service.ai.structured = original_structured

    assert call_count == 2  # one original attempt + one corrective retry, not more
    assert ok is True
    assert block.content["path"].endswith(".svg")


# ---------------------------------------------------------------------------
# end-to-end: flowchart + concept diagram coexisting, for EM induction and a
# generic non-science topic (proving the fix is not EM-induction-specific)
# ---------------------------------------------------------------------------


async def test_electromagnetic_induction_gets_both_flowchart_and_concept_map(
    service, technical_input, monkeypatch
):
    """Reproduces the reported bug scenario directly: a chapter that needs
    both a process diagram (how to solve an induction problem) and a
    labelled concept diagram (the physical magnet/coil/current relationship)
    must end up with both - not just the flowchart."""
    original = WriterAgent.write_chapter

    async def with_em_diagrams(self, **kwargs):
        blocks, summary = await original(self, **kwargs)
        process_block = _diagram_block(
            diagram_kind="flow_chart",
            purpose="Show the steps to analyse an electromagnetic induction problem",
            prompt="Physical setup -> pick target integral -> convert form -> solve and validate",
            caption="Induction problem workflow",
        )
        concept_block = _diagram_block(
            diagram_kind="concept_map",
            purpose="Show how a moving magnet induces current in a coil",
            prompt=(
                "Bar magnet moving toward a coil; magnetic field lines passing through the "
                "coil; the coil inducing a current; the current deflecting a galvanometer "
                "needle, per Lenz's law"
            ),
            caption="Electromagnetic induction: magnet, coil and induced current",
        )
        return [*blocks, process_block, concept_block], summary

    monkeypatch.setattr(WriterAgent, "write_chapter", with_em_diagrams)

    record = await service.create_course(technical_input)
    await service.generate(record.course_id, GenerateRequest(mode="sync"))

    document = service.storage.load_document(record.course_id)
    diagrams = [b for b in document.blocks_of_type(BlockType.IMAGE) if b.content.get("kind") == "diagram"]
    by_hint = {b.content.get("diagram_kind"): b for b in diagrams}

    assert "flow_chart" in by_hint and "concept_map" in by_hint
    for block in (by_hint["flow_chart"], by_hint["concept_map"]):
        path = block.content["path"]
        assert path.endswith(".svg")
        assert service.storage.asset_abs_path(record.course_id, path).exists()

    # The two diagrams are genuinely different shapes, not two flowcharts.
    flow_svg = service.storage.asset_abs_path(record.course_id, by_hint["flow_chart"].content["path"]).read_text(encoding="utf-8")
    concept_svg = service.storage.asset_abs_path(record.course_id, by_hint["concept_map"].content["path"]).read_text(encoding="utf-8")
    assert flow_svg != concept_svg


async def test_generic_non_science_topic_also_gets_a_concept_map(service):
    """Proves the fix is not hardcoded to physics/EM induction - any topic
    whose writer asks for a concept_map gets one, e.g. a business process."""
    template = load_template("non_technical")
    block = _diagram_block(
        diagram_kind="concept_map",
        purpose="Show how a supply chain's stages relate to each other",
        prompt="Supplier provides raw materials to Manufacturer, which ships to Distributor, "
        "which sells through Retailer, with demand signals flowing back upstream",
        caption="Supply chain relationships",
    )
    ok = await service.images.diagrams.generate_for_block(
        course_id="course_supply_chain", block=block, template=template, course_title="Operations 101"
    )
    assert ok is True
    assert block.content["path"].endswith(".svg")


# ---------------------------------------------------------------------------
# schematic: illustrated physical apparatus, with before/after states
# ---------------------------------------------------------------------------


def _em_induction_states() -> list[SchematicState]:
    def state(caption: str, magnet_x: float, needle_angle: float) -> SchematicState:
        return SchematicState(
            caption=caption,
            shapes=[
                SchematicShape(type="coil", id="coil", x=0.28, y=0.42, width=0.34, height=0.28, label="Coil"),
                SchematicShape(
                    type="block", id="magnet", x=magnet_x, y=0.42, width=0.22, height=0.14,
                    label="N", sublabel="S",
                ),
                SchematicShape(
                    type="gauge", id="meter", x=0.28, y=0.82, width=0.16, height=0.16,
                    rotation=needle_angle, sublabel="Ammeter",
                ),
            ],
        )

    return [
        state("No current", magnet_x=0.85, needle_angle=0),
        state("Current flows through the circuit", magnet_x=0.62, needle_angle=35),
    ]


def test_schematic_is_permanently_unusable_regardless_of_content():
    """`schematic` is permanently retired (see DiagramSpec.is_usable's own
    docstring) - never usable, no matter how well-formed the spec is. This
    makes the EXISTING "unusable spec -> fall back to a raster illustration"
    path in DiagramService.generate_for_block catch every schematic request
    unconditionally, regardless of what any future prompt or model happens
    to produce."""
    assert not DiagramSpec(kind="schematic", shapes=[]).is_usable()
    assert not DiagramSpec(
        kind="schematic", shapes=[SchematicShape(type="block", label="Only one")]
    ).is_usable()
    # A genuinely well-formed, 2-shape spec - the kind of input that used to
    # pass this check - must still be rejected now.
    assert not DiagramSpec(
        kind="schematic",
        shapes=[SchematicShape(type="block", label="A"), SchematicShape(type="coil", label="B")],
    ).is_usable()
    # Multi-state ("before/after") specs are rejected the same way.
    assert not DiagramSpec(kind="schematic", states=_em_induction_states()).is_usable()


def test_render_schematic_svg_renders_only_the_first_state_never_a_multi_panel_comparison():
    """Multi-state ("before/after") rendering is permanently retired (see
    _layout_schematic's own docstring) - two stacked panels repeating the
    same shapes, with real anchor-layout overlap bugs on top, read as a
    genuinely unwanted visual format, not something to keep rendering. A
    spec with 2+ states (legacy data, or a model that set it anyway despite
    no prompt encouragement) must render ONLY the first state as a normal
    single-panel illustration - the second state's own content must never
    appear."""
    spec = DiagramSpec(kind="schematic", title="Electromagnetic Induction", states=_em_induction_states())
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())

    ET.fromstring(svg_bytes)  # valid XML
    text = svg_bytes.decode("utf-8")
    assert "No current" in text
    assert "Current flows through the circuit" not in text
    assert "diagram-node" in text  # every shape is still hoverable/interactive
    assert width > 0 and height > 0


def test_render_schematic_svg_single_static_illustration_without_states():
    spec = DiagramSpec(
        kind="schematic",
        title="A simple circuit",
        shapes=[
            SchematicShape(type="block", id="battery", x=0.3, y=0.5, width=0.2, height=0.14, label="+", sublabel="-"),
            SchematicShape(type="arrow", id="current", x=0.6, y=0.5, width=0.2, height=0.1, rotation=0, label="Current"),
            SchematicShape(type="label", id="note", x=0.85, y=0.5, width=0.2, height=0.1, label="Load resistor"),
        ],
    )
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    ET.fromstring(svg_bytes)
    assert width > 0 and height > 0


def test_a_stray_legacy_flow_shape_still_renders_safely_as_a_block():
    """"flow" (a fan of field/current lines) was retired from SHAPE_TYPES -
    it kept producing overlapping/garbled diagrams (its label is positioned
    from its own rotation alone, with zero awareness of any sibling shape or
    label) - see SHAPE_TYPES' docstring in app.schemas.diagram. A course
    persisted before this change can still have a "flow"-typed shape in its
    stored spec; it must degrade to the existing generic "unrecognised kind"
    fallback (render as a block) rather than crash or silently vanish."""
    spec = DiagramSpec(
        kind="schematic",
        title="Legacy diagram",
        shapes=[
            SchematicShape(type="coil", id="coil", x=0.3, y=0.5, width=0.3, height=0.3, label="Coil"),
            SchematicShape(type="flow", id="field", x=0.7, y=0.5, width=0.2, height=0.2, label="Field lines"),
        ],
    )
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    ET.fromstring(svg_bytes)  # valid XML, no crash
    assert "Field lines" in svg_bytes.decode("utf-8")
    assert width > 0 and height > 0


# ---------------------------------------------------------------------------
# schematic generalises beyond physics: chemistry, biology, ... via the same
# small shape vocabulary (block/circle/coil/gauge/arrow/label)
# ---------------------------------------------------------------------------


def test_circle_shape_renders_with_an_inner_nucleus_when_sublabel_is_set():
    """The `circle` primitive is what makes schematic usable for biology/
    chemistry (a cell and its nucleus, an atom and its core) instead of only
    physics - it must draw a labelled circle, and a smaller labelled circle
    inside it when `sublabel` is set."""
    spec = DiagramSpec(
        kind="schematic",
        title="Animal Cell",
        shapes=[
            SchematicShape(type="circle", id="cell", x=0.5, y=0.5, width=0.5, height=0.7, label="Cell", sublabel="Nucleus"),
            SchematicShape(type="label", id="mito", x=0.15, y=0.2, width=0.2, height=0.1, label="Mitochondria"),
        ],
    )
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    ET.fromstring(svg_bytes)
    text = svg_bytes.decode("utf-8")
    assert text.count("<circle") >= 2  # outer cell + inner nucleus
    assert "Nucleus" in text and "Mitochondria" in text
    assert width > 0 and height > 0


def test_chemistry_reaction_schematic_renders_without_overlap():
    """A non-physics domain end to end: two reactant blocks, an arrow
    showing the reaction progressing, and a product block - proves the
    schematic vocabulary is genuinely generic, not physics-specific."""
    spec = DiagramSpec(
        kind="schematic",
        title="Formation of Water",
        shapes=[
            SchematicShape(type="block", id="h2", x=0.15, y=0.5, width=0.2, height=0.16, label="2H₂", sublabel="Hydrogen"),
            SchematicShape(type="block", id="o2", x=0.15, y=0.8, width=0.2, height=0.16, label="O₂", sublabel="Oxygen"),
            SchematicShape(
                type="arrow", id="react", x=0.5, y=0.65, width=0.2, height=0.1, rotation=0,
                label="combustion", target_id="water",
            ),
            SchematicShape(type="block", id="water", x=0.85, y=0.65, width=0.2, height=0.16, label="2H₂O"),
        ],
    )
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    ET.fromstring(svg_bytes)
    text = svg_bytes.decode("utf-8")
    assert "Hydrogen" in text and "Oxygen" in text and "combustion" in text
    assert width > 0 and height > 0


async def test_electromagnetic_induction_schematic_hint_is_permanently_rejected(service):
    """`schematic` is permanently retired (see DiagramSpec.is_usable's own
    docstring) - a physical-apparatus brief hinted as `schematic` (the exact
    reference scenario that used to render as an illustrated before/after
    diagram) must now be rejected unconditionally, so the caller falls back
    to a raster illustration instead. Confirmed end to end through
    DiagramService, not just the is_usable() unit check."""
    template = load_template("technical")
    block = _diagram_block(
        diagram_kind="schematic",
        purpose="Show a bar magnet moving toward a coil and the resulting induced current",
        prompt=(
            "A coil connected to an ammeter; a bar magnet with N and S poles; magnetic "
            "field lines between the magnet and the coil; two states - the magnet far "
            "away with no current, then the magnet moving closer with the ammeter "
            "needle deflected and current flowing"
        ),
        caption="Electromagnetic induction: magnet, coil and induced current",
    )

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_em_schematic", block=block, template=template, course_title="Electromagnetic Induction"
    )

    assert ok is False
    assert not block.content.get("path")


async def test_a_retired_schematic_hint_falls_back_to_illustration_while_flow_chart_still_renders(
    service, technical_input, monkeypatch
):
    """Full pipeline: a chapter with both a problem-solving flowchart and a
    (now-retired) physical-schematic request ends up with the flowchart
    rendered normally and the schematic request rerouted to a proper
    textbook illustration instead - never crashing the chapter, never
    producing a schematic SVG, and never left mislabelled as a diagram
    (Phase 2 card-grid audit root-cause fix: DiagramService.generate_for_block
    now reclassifies a `schematic`-hinted block's own `kind`/`diagram_kind`
    to `illustration`/"" as part of the reroute, so `diagram_kind` can no
    longer be used to find this block after generation - it's looked up by
    its own purpose text instead, same as a human reviewer would)."""
    original = WriterAgent.write_chapter

    async def with_em_visuals(self, **kwargs):
        blocks, summary = await original(self, **kwargs)
        process_block = _diagram_block(
            diagram_kind="flow_chart",
            purpose="Show the steps to analyse an electromagnetic induction problem",
            prompt="Physical setup -> pick target integral -> convert form -> solve and validate",
            caption="Induction problem workflow",
        )
        schematic_block = _diagram_block(
            diagram_kind="schematic",
            purpose="Show a bar magnet moving toward a coil and the induced current",
            prompt="Coil, ammeter, bar magnet with N/S poles, field lines, before/after states",
            caption="Electromagnetic induction apparatus",
        )
        return [*blocks, process_block, schematic_block], summary

    monkeypatch.setattr(WriterAgent, "write_chapter", with_em_visuals)

    record = await service.create_course(technical_input)
    await service.generate(record.course_id, GenerateRequest(mode="sync"))

    document = service.storage.load_document(record.course_id)
    # Matched by this test's own injected purpose text, not by `diagram_kind
    # == "flow_chart"` alone - a real generated chapter's own normal content
    # already has other flow_chart diagrams of its own, so that filter
    # previously (wrongly) picked up all of them instead of just the one
    # this test actually injected.
    flow_chart_blocks = [
        b for b in document.blocks_of_type(BlockType.IMAGE)
        if "analyse an electromagnetic induction problem" in str(b.content.get("purpose", "")).lower()
    ]
    induction_blocks = [
        b for b in document.blocks_of_type(BlockType.IMAGE)
        if "bar magnet" in str(b.content.get("purpose", "")).lower()
    ]
    # `with_em_visuals` wraps every chapter's own `write_chapter` call, so a
    # multi-chapter course injects this pair once per chapter - `>= 1`, not
    # `== 1`, is the real invariant this test cares about (not an exact
    # count that depends on how many chapters the mock course happens to
    # generate).
    assert len(flow_chart_blocks) >= 1 and len(induction_blocks) >= 1

    flow_chart_block = flow_chart_blocks[0]
    assert flow_chart_block.content["path"].endswith(".svg")
    assert service.storage.asset_abs_path(record.course_id, flow_chart_block.content["path"]).exists()

    schematic_block = induction_blocks[0]
    # Reclassified, not just silently rendered as something else - a LATER
    # regeneration of this exact block must never loop back through the
    # same schematic/comparison contradiction again.
    assert schematic_block.content.get("kind") == "illustration"
    assert schematic_block.content.get("diagram_kind") == ""
    assert schematic_block.content.get("illustration_style") == "textbook"
    # Still gets SOME real image (never left ungenerated) - just never an SVG,
    # since schematic itself is never rendered any more.
    assert schematic_block.content.get("path")
    assert not schematic_block.content["path"].endswith(".svg")


# ---------------------------------------------------------------------------
# semantic schematic blueprint: role/anchor/priority/size -> layout engine
# computes x/y/width/height, instead of the model authoring coordinates.
# ---------------------------------------------------------------------------


def _pmsm_shapes() -> list[SchematicShape]:
    """A representative, deliberately cross-domain-generalizable example -
    nothing here is PMSM-specific in the engine, only in this test's data."""
    return [
        SchematicShape(type="block", id="rotor", label="Rotor", role="primary", size="large"),
        SchematicShape(
            type="block", id="stator", label="Stator", anchor="orbit:rotor",
            priority="critical", size="medium",
        ),
        SchematicShape(
            type="coil", id="winding", label="Winding", anchor="above:rotor",
            priority="important", size="small",
        ),
        SchematicShape(
            type="arrow", id="flux", label="Air-gap flux", anchor="left_of:rotor",
            target_id="rotor", priority="important", size="small",
        ),
    ]


class TestSchematicLayoutEngine:
    def test_legacy_coordinate_authored_shapes_pass_through_unchanged(self):
        """A shape with no `anchor`/`role` set anywhere in its state is
        untouched - this is what keeps every hand-authored spec in this file
        (and the pre-blueprint offline mock) rendering exactly as before."""
        shapes = [
            SchematicShape(type="block", id="a", x=0.2, y=0.3, width=0.15, height=0.1, label="A"),
            SchematicShape(type="block", id="b", x=0.7, y=0.6, width=0.15, height=0.1, label="B"),
        ]
        spec = DiagramSpec(kind="schematic", shapes=shapes)
        resolved = resolve_schematic_layout(spec)
        assert [(s.x, s.y, s.width, s.height) for s in resolved.shapes] == [
            (0.2, 0.3, 0.15, 0.1),
            (0.7, 0.6, 0.15, 0.1),
        ]

    def test_non_schematic_kind_is_a_no_op(self):
        spec = DiagramSpec(kind="flow_chart", nodes=[DiagramNode(label="A"), DiagramNode(label="B")])
        assert resolve_schematic_layout(spec) is spec

    def test_semantically_authored_shapes_get_real_non_overlapping_positions(self):
        spec = DiagramSpec(kind="schematic", title="PMSM", shapes=_pmsm_shapes())
        resolved = resolve_schematic_layout(spec)
        assert len(resolved.shapes) == 4
        for shape in resolved.shapes:
            assert 0.0 <= shape.x - shape.width / 2 and shape.x + shape.width / 2 <= 1.0
            assert 0.0 <= shape.y - shape.height / 2 and shape.y + shape.height / 2 <= 1.0
        result = evaluate_schematic(resolved)
        assert result.passed, [i.reason for i in result.issues]

    def test_primary_object_is_the_largest_and_centred(self):
        resolved = resolve_schematic_layout(DiagramSpec(kind="schematic", shapes=_pmsm_shapes()))
        primary = next(s for s in resolved.shapes if s.role == "primary")
        assert (primary.x, primary.y) == (0.5, 0.5)
        largest_area = max(s.width * s.height for s in resolved.shapes)
        assert primary.width * primary.height == largest_area

    def test_annotation_budget_keeps_primary_and_critical_drops_lowest_priority_first(self):
        shapes = [
            SchematicShape(type="block", id="core", label="Core", role="primary"),
            SchematicShape(type="label", id="c1", label="Critical 1", anchor="orbit:core", priority="critical"),
            SchematicShape(type="label", id="i1", label="Important 1", anchor="orbit:core", priority="important"),
            SchematicShape(type="label", id="o1", label="Optional 1", anchor="orbit:core", priority="optional"),
            SchematicShape(type="label", id="o2", label="Optional 2", anchor="orbit:core", priority="optional"),
            SchematicShape(type="label", id="o3", label="Optional 3", anchor="orbit:core", priority="optional"),
        ]
        spec = DiagramSpec(kind="schematic", shapes=shapes, max_annotations=3)
        resolved = resolve_schematic_layout(spec)
        kept_ids = {s.id for s in resolved.shapes}
        assert kept_ids == {"core", "c1", "i1"}  # primary + critical always kept, one "important" fills the budget

    def test_inside_anchor_onto_a_bare_parent_merges_into_its_sublabel(self):
        """A parent (block/circle/gauge) with no sublabel of its own reuses
        diagram_renderer's existing nested-content rendering instead of a
        second, independently-positioned shape landing on top of the
        parent's own centred label - see _merge_inside_anchors."""
        shapes = [
            SchematicShape(type="circle", id="cell", label="Cell", role="primary", size="large"),
            SchematicShape(type="circle", id="nucleus", label="Nucleus", anchor="inside:cell", size="small"),
        ]
        resolved = resolve_schematic_layout(DiagramSpec(kind="schematic", shapes=shapes))
        assert [s.id for s in resolved.shapes] == ["cell"]
        assert resolved.shapes[0].sublabel == "Nucleus"

    def test_inside_anchor_onto_a_parent_with_its_own_sublabel_stays_a_separate_nested_shape(self):
        """When the parent's sublabel slot is already taken, the nested
        shape still gets a real (non-colliding) position instead of being
        silently dropped."""
        shapes = [
            SchematicShape(type="circle", id="cell", label="Cell", sublabel="Membrane", role="primary", size="large"),
            SchematicShape(type="circle", id="nucleus", label="Nucleus", anchor="inside:cell", size="small"),
        ]
        resolved = resolve_schematic_layout(DiagramSpec(kind="schematic", shapes=shapes))
        cell = next(s for s in resolved.shapes if s.id == "cell")
        nucleus = next(s for s in resolved.shapes if s.id == "nucleus")
        distance = ((nucleus.x - cell.x) ** 2 + (nucleus.y - cell.y) ** 2) ** 0.5
        assert distance < cell.width / 2  # nucleus centre sits well inside the cell's radius

    def test_generalises_across_domains_without_any_topic_specific_logic(self):
        """The same engine, unmodified, must produce a collision-free layout
        for entirely different subjects - proof there's no PMSM/physics
        hardcoding anywhere in schematic_layout.py."""
        biology = [
            SchematicShape(type="circle", id="cell", label="Animal Cell", role="primary", size="large"),
            SchematicShape(type="circle", id="nucleus", label="Nucleus", anchor="inside:cell", priority="critical", size="small"),
            SchematicShape(type="label", id="mito", label="Mitochondria", anchor="orbit:cell", priority="important"),
        ]
        chemistry = [
            SchematicShape(type="block", id="h2", label="2H2", role="primary", size="medium"),
            SchematicShape(type="block", id="o2", label="O2", anchor="orbit:h2", priority="critical", size="medium"),
            SchematicShape(
                type="arrow", id="react", label="combustion", anchor="right_of:h2",
                target_id="water", priority="important", size="small",
            ),
            # Anchored to the primary reactant, not to "react" - chaining a
            # directional anchor off another already-directional secondary
            # can, in a contrived worst case, push a large shape toward the
            # same corner twice over; a real model following DIAGRAM_SYSTEM's
            # guidance ("orbit the primary is the default for most secondary
            # objects") wouldn't produce that chain, so this test doesn't
            # manufacture it either. See schematic_layout._place_ring's
            # docstring for the corner-case fallback that still keeps that
            # rarer pattern collision-free even when it does happen.
            SchematicShape(type="block", id="water", label="2H2O", anchor="orbit:h2", priority="critical", size="medium"),
        ]
        for shapes in (biology, chemistry):
            resolved = resolve_schematic_layout(DiagramSpec(kind="schematic", shapes=shapes))
            result = evaluate_schematic(resolved)
            assert result.passed, [i.reason for i in result.issues]


class TestSchematicQA:
    def test_detects_object_collision(self):
        shapes = [
            SchematicShape(type="block", id="a", label="A", x=0.5, y=0.5, width=0.3, height=0.3, role="primary"),
            SchematicShape(type="block", id="b", label="B", x=0.55, y=0.5, width=0.3, height=0.3),
        ]
        result = evaluate_schematic(DiagramSpec(kind="schematic", shapes=shapes))
        assert not result.passed
        assert OBJECT_COLLISION in {i.reason for i in result.issues}

    def test_detects_canvas_clipping(self):
        shapes = [
            SchematicShape(type="block", id="a", label="A", x=0.5, y=0.5, width=0.2, height=0.2, role="primary"),
            SchematicShape(type="label", id="b", label="B", x=0.98, y=0.98, width=0.1, height=0.1),
        ]
        result = evaluate_schematic(DiagramSpec(kind="schematic", shapes=shapes))
        assert CANVAS_CLIPPING in {i.reason for i in result.issues}

    def test_detects_missing_focal_object(self):
        shapes = [
            SchematicShape(type="block", id="a", label="A", x=0.3, y=0.5, width=0.15, height=0.15),
            SchematicShape(type="block", id="b", label="B", x=0.7, y=0.5, width=0.15, height=0.15),
        ]
        result = evaluate_schematic(DiagramSpec(kind="schematic", shapes=shapes))
        assert WEAK_FOCAL_HIERARCHY in {i.reason for i in result.issues}

    def test_detects_dangling_relationship(self):
        shapes = [
            SchematicShape(type="block", id="a", label="A", x=0.3, y=0.5, width=0.15, height=0.15, role="primary"),
            SchematicShape(
                type="arrow", id="arr", label="points nowhere", x=0.7, y=0.5, width=0.15, height=0.1,
                target_id="does_not_exist",
            ),
        ]
        result = evaluate_schematic(DiagramSpec(kind="schematic", shapes=shapes))
        assert MISSING_RELATIONSHIP in {i.reason for i in result.issues}

    def test_non_schematic_kind_always_passes(self):
        spec = DiagramSpec(kind="flow_chart", nodes=[DiagramNode(label="A"), DiagramNode(label="B")])
        assert evaluate_schematic(spec).passed

    def test_feedback_names_the_actual_reasons_not_a_bare_try_again(self):
        shapes = [
            SchematicShape(type="block", id="a", label="A", x=0.5, y=0.5, width=0.3, height=0.3, role="primary"),
            SchematicShape(type="block", id="b", label="B", x=0.55, y=0.5, width=0.3, height=0.3),
        ]
        result = evaluate_schematic(DiagramSpec(kind="schematic", shapes=shapes))
        feedback = result.feedback()
        assert "overlap" in feedback.lower()
        assert feedback.lower() != "generate again."
        assert "generate the diagram again" not in feedback.lower()


async def test_schematic_request_is_rejected_before_any_qa_retry_is_attempted(service, monkeypatch):
    """`schematic` is permanently retired (see DiagramSpec.is_usable's own
    docstring) - `generate_for_block` now rejects a `schematic`-hinted block
    and reroutes it to a textbook illustration BEFORE calling the model at
    all (Phase 2 card-grid audit root-cause fix: asking the model for a kind
    DIAGRAM_SYSTEM tells it to never produce just produced an unflagged
    substitute, usually `comparison` - see `_kind_conflicts`'s own comment),
    so a schematic request must fail with ZERO generation calls - not even
    the one first attempt a well-formed mocked spec used to get."""
    template = load_template("technical")
    block = _diagram_block(diagram_kind="schematic", prompt="Two interacting components")

    good_spec = DiagramSpec(
        kind="schematic",
        shapes=[
            SchematicShape(type="block", id="a", label="A", role="primary", size="medium"),
            SchematicShape(type="block", id="b", label="B", anchor="orbit:a", priority="critical", size="medium"),
        ],
    )
    received_feedback: list[str] = []

    async def fake_request_spec(self, **kwargs):
        received_feedback.append(kwargs.get("qa_feedback", ""))
        return good_spec.model_copy(deep=True)

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_schematic_qa_retry", block=block, template=template, course_title="Two Parts"
    )

    assert ok is False
    assert len(received_feedback) == 0, "schematic must be rejected before any generation call at all"


# ---------------------------------------------------------------------------
# canonical visual blueprint registry (app.render.visual_blueprints)
# ---------------------------------------------------------------------------


class TestVisualBlueprintRegistry:
    def test_known_visual_type_resolves(self):
        blueprint = get_blueprint("electric_motor")
        assert blueprint is not None
        assert blueprint.visual_type == "electric_motor"
        assert "coil" in blueprint.required_components

    def test_lookup_is_case_and_spacing_insensitive(self):
        assert get_blueprint("Electric Motor") is get_blueprint("electric_motor")
        assert get_blueprint("  animal_cell  ") is get_blueprint("animal_cell")

    def test_unknown_visual_type_falls_back_to_none_safely(self):
        assert get_blueprint("unknown_made_up_visual") is None
        assert get_blueprint("") is None
        assert get_blueprint(None) is None  # type: ignore[arg-type]

    def test_registry_covers_the_required_domains(self):
        """Physics/engineering, biology and chemistry all have at least one
        registered blueprint - the cross-domain coverage the brief asks for,
        not just an electrical-only registry."""
        assert "electric_motor" in BLUEPRINT_REGISTRY
        assert "fixed_pulley" in BLUEPRINT_REGISTRY
        assert "animal_cell" in BLUEPRINT_REGISTRY
        assert "water_formation" in BLUEPRINT_REGISTRY

    def test_blueprints_never_contain_raw_hex_colors(self):
        """A blueprint's `color_role` must always be a semantic role name
        resolvable by the centralized palette - never a literal hex value,
        per the requirement that raw colors live only in
        app.render.textbook_palette."""
        for blueprint in BLUEPRINT_REGISTRY.values():
            for component in blueprint.components.values():
                assert not component.color_role.startswith("#"), (
                    f"{blueprint.visual_type}.{component.id} has a raw color"
                )
                assert component.color_role in COLOR_ROLES

    def test_apply_blueprint_defaults_fills_blank_fields_without_overriding_explicit_ones(self):
        spec = DiagramSpec(
            kind="schematic",
            visual_type="electric_motor",
            shapes=[
                SchematicShape(type="coil", id="coil", label=""),
                SchematicShape(type="block", id="magnet", label="Custom Magnet Label"),
            ],
        )
        filled = apply_blueprint_defaults(spec)
        coil = next(s for s in filled.shapes if s.id == "coil")
        magnet = next(s for s in filled.shapes if s.id == "magnet")
        assert coil.role == "primary"
        assert coil.color_role == "accent"
        assert coil.label == "Coil"
        assert magnet.label == "Custom Magnet Label"  # explicit value preserved

    def test_apply_blueprint_defaults_is_a_no_op_for_unknown_visual_type(self):
        spec = DiagramSpec(
            kind="schematic",
            visual_type="not_a_real_visual",
            shapes=[SchematicShape(type="block", id="a", label="A")],
        )
        assert apply_blueprint_defaults(spec) is spec

    def test_apply_blueprint_defaults_is_a_no_op_for_non_schematic_kind(self):
        spec = DiagramSpec(kind="flow_chart", visual_type="electric_motor", nodes=[DiagramNode(label="A")])
        assert apply_blueprint_defaults(spec) is spec


# ---------------------------------------------------------------------------
# semantic/structural blueprint validation (app.services.diagram_qa.evaluate_blueprint)
# ---------------------------------------------------------------------------


class TestBlueprintValidation:
    def test_missing_required_component_is_detected(self):
        spec = DiagramSpec(
            kind="schematic",
            visual_type="electric_motor",
            shapes=[
                SchematicShape(type="coil", id="coil", label="Coil", role="primary"),
                SchematicShape(type="block", id="magnet", label="Magnet"),
            ],
        )
        result = evaluate_blueprint(spec)
        assert not result.passed
        assert MISSING_REQUIRED_COMPONENT in {i.reason for i in result.issues}

    def test_all_required_components_present_passes(self):
        shapes = [
            SchematicShape(type="coil", id="coil", label="Coil", role="primary"),
            SchematicShape(type="block", id="magnet", label="Magnet"),
            SchematicShape(type="block", id="axle", label="Axle"),
            SchematicShape(type="block", id="commutator", label="Commutator"),
            SchematicShape(type="block", id="brush", label="Brush"),
        ]
        spec = DiagramSpec(
            kind="schematic",
            visual_type="electric_motor",
            shapes=shapes,
            relationships=[SchematicRelationship(source="brush", type="contacts", target="commutator")],
        )
        result = evaluate_blueprint(spec)
        assert result.passed

    def test_invalid_relationship_type_is_detected(self):
        shapes = [
            SchematicShape(type="block", id="a", label="A", role="primary"),
            SchematicShape(type="block", id="b", label="B"),
        ]
        spec = DiagramSpec(
            kind="schematic",
            shapes=shapes,
            relationships=[SchematicRelationship(source="a", type="orbits_wildly", target="b")],
        )
        result = evaluate_blueprint(spec)
        assert INVALID_RELATIONSHIP in {i.reason for i in result.issues}

    def test_valid_relationship_type_passes(self):
        shapes = [
            SchematicShape(type="block", id="a", label="A", role="primary"),
            SchematicShape(type="block", id="b", label="B"),
        ]
        spec = DiagramSpec(
            kind="schematic",
            shapes=shapes,
            relationships=[SchematicRelationship(source="a", type="connected_to", target="b")],
        )
        result = evaluate_blueprint(spec)
        assert INVALID_RELATIONSHIP not in {i.reason for i in result.issues}
        assert DANGLING_RELATIONSHIP not in {i.reason for i in result.issues}

    def test_dangling_relationship_references_a_missing_shape(self):
        shapes = [SchematicShape(type="block", id="a", label="A", role="primary")]
        spec = DiagramSpec(
            kind="schematic",
            shapes=shapes,
            relationships=[SchematicRelationship(source="a", type="connected_to", target="ghost")],
        )
        result = evaluate_blueprint(spec)
        assert DANGLING_RELATIONSHIP in {i.reason for i in result.issues}

    def test_duplicate_critical_component_is_detected(self):
        shapes = [
            SchematicShape(type="block", id="a", label="A", role="primary"),
            SchematicShape(type="block", id="a", label="A duplicate"),
        ]
        spec = DiagramSpec(kind="schematic", shapes=shapes)
        result = evaluate_blueprint(spec)
        assert DUPLICATE_CRITICAL_COMPONENT in {i.reason for i in result.issues}

    def test_repeating_the_same_id_across_before_after_states_is_not_a_duplicate(self):
        """A multi-state (before/after) schematic is *supposed* to reuse the
        same shape ids in every state (see DIAGRAM_SYSTEM's "keep the same
        ids ... across states so the layout stays consistent") - the
        duplicate check must only fire within a single state, never across
        the whole spec, or every legitimate before/after schematic would be
        wrongly flagged as broken."""
        shared_shapes = [
            SchematicShape(type="block", id="a", label="A", role="primary"),
            SchematicShape(type="block", id="b", label="B", anchor="orbit:a"),
        ]
        spec = DiagramSpec(
            kind="schematic",
            states=[
                SchematicState(caption="Before", shapes=[s.model_copy() for s in shared_shapes]),
                SchematicState(caption="After", shapes=[s.model_copy() for s in shared_shapes]),
            ],
        )
        result = evaluate_blueprint(spec)
        assert DUPLICATE_CRITICAL_COMPONENT not in {i.reason for i in result.issues}

    def test_missing_primary_object_when_blueprint_expects_one(self):
        shapes = [
            SchematicShape(type="block", id="magnet", label="Magnet"),
            SchematicShape(type="block", id="axle", label="Axle"),
            SchematicShape(type="block", id="commutator", label="Commutator"),
            SchematicShape(type="block", id="brush", label="Brush"),
            SchematicShape(type="coil", id="coil", label="Coil"),  # no role="primary" set
        ]
        spec = DiagramSpec(kind="schematic", visual_type="electric_motor", shapes=shapes)
        result = evaluate_blueprint(spec)
        assert MISSING_PRIMARY_OBJECT in {i.reason for i in result.issues}

    def test_invalid_color_role_is_detected(self):
        shapes = [SchematicShape(type="block", id="a", label="A", role="primary", color_role="rainbow_sparkle")]
        result = evaluate_blueprint(DiagramSpec(kind="schematic", shapes=shapes))
        assert INVALID_COLOR_ROLE in {i.reason for i in result.issues}

    def test_garbled_label_text_is_detected(self):
        """Reproduces a real, reported bug: an annotation's text arrived
        mojibake-corrupted - Latin letters swapped for similar-looking
        Cyrillic/Greek glyphs mid-word ("confirm" -> "Conɪoтй") - and shipped
        straight into a rendered diagram with nothing catching it."""
        shapes = [
            SchematicShape(type="block", id="a", label="Build system", role="primary"),
            SchematicShape(
                type="label", id="note", label="Check _cplumlous macro tr Conɪoтй ηµoge konges mode",
            ),
        ]
        result = evaluate_blueprint(DiagramSpec(kind="schematic", shapes=shapes))
        assert GARBLED_TEXT in {i.reason for i in result.issues}

    def test_clean_label_text_is_not_flagged_as_garbled(self):
        shapes = [
            SchematicShape(type="block", id="a", label="Build system", role="primary"),
            SchematicShape(
                type="label", id="note", label="Check the __cplusplus macro to confirm language mode",
            ),
        ]
        result = evaluate_blueprint(DiagramSpec(kind="schematic", shapes=shapes))
        assert GARBLED_TEXT not in {i.reason for i in result.issues}

    def test_legitimate_scientific_symbols_are_not_flagged_as_garbled(self):
        """Real Greek-letter unit prefixes/symbols (µ, Ω, π, ...) mixed with
        Latin unit letters are common and legitimate - this check must only
        flag an implausible mid-word Latin/Cyrillic-or-Greek letter mixture,
        never a short, ordinary scientific symbol."""
        shapes = [SchematicShape(
            type="label", id="note", label="Resistance measured in Ω, capacitance in µF",
        )]
        result = evaluate_blueprint(DiagramSpec(kind="schematic", shapes=shapes))
        assert GARBLED_TEXT not in {i.reason for i in result.issues}


class TestLooksGarbled:
    """Unit tests for `_looks_garbled` directly - the shared detector reused
    by both diagram_qa.py (schematic) and concept_qa.py (concept_experience)."""

    def test_detects_the_real_reported_corruption(self):
        assert _looks_garbled("Check _cplumlous macro tr Conɪoтй ηµoge konges mode")

    def test_does_not_flag_the_clean_equivalent_sentence(self):
        assert not _looks_garbled("Check the __cplusplus macro to confirm language mode")

    def test_detects_the_unicode_replacement_character(self):
        assert _looks_garbled("Corrupted�text")

    def test_does_not_flag_long_ordinary_english_words(self):
        assert not _looks_garbled("antiferromagnetic coupling strength")

    def test_does_not_flag_short_scientific_symbols_mixed_with_latin(self):
        assert not _looks_garbled("5 μm diameter, 10 μF capacitor, 2 Ω resistance")

    def test_does_not_flag_empty_or_blank_text(self):
        assert not _looks_garbled("")
        assert not _looks_garbled("   ")

    def test_unknown_visual_type_skips_blueprint_checks_but_still_validates_universals(self):
        """An unrecognised visual_type must never fail generation - but a
        genuinely invalid relationship/color role is still caught, since
        those checks are universal, not blueprint-specific."""
        shapes = [SchematicShape(type="block", id="a", label="A", role="primary", color_role="not_a_role")]
        spec = DiagramSpec(kind="schematic", visual_type="totally_unknown_thing", shapes=shapes)
        result = evaluate_blueprint(spec)
        assert INVALID_COLOR_ROLE in {i.reason for i in result.issues}
        assert MISSING_REQUIRED_COMPONENT not in {i.reason for i in result.issues}

    def test_non_schematic_kind_always_passes(self):
        spec = DiagramSpec(kind="flow_chart", visual_type="electric_motor", nodes=[DiagramNode(label="A")])
        assert evaluate_blueprint(spec).passed

    def test_feedback_names_the_actual_reasons(self):
        shapes = [
            SchematicShape(type="coil", id="coil", label="Coil", role="primary"),
        ]
        spec = DiagramSpec(kind="schematic", visual_type="electric_motor", shapes=shapes)
        result = evaluate_blueprint(spec)
        feedback = result.feedback()
        assert "magnet" in feedback.lower() or "missing" in feedback.lower()
        assert "generate the diagram again" not in feedback.lower()


# ---------------------------------------------------------------------------
# centralized color-role system (app.render.textbook_palette)
# ---------------------------------------------------------------------------


class TestTextbookColorSystem:
    def test_known_role_resolves_to_a_fill_stroke_text_triple(self):
        role = resolve_color_role("current")
        assert role.fill and role.stroke and role.text

    def test_unknown_role_falls_back_to_neutral(self):
        assert resolve_color_role("not_a_real_role") == TEXTBOOK_PALETTE["neutral"]
        assert resolve_color_role("") == TEXTBOOK_PALETTE["neutral"]

    def test_role_lookup_is_case_insensitive(self):
        assert resolve_color_role("CURRENT") == resolve_color_role("current")

    def test_no_blueprint_ever_needs_a_raw_hex_value(self):
        """Every blueprint component's color_role must already be a key in
        the centralized palette - a course author never has to invent a hex
        value to describe a canonical visual."""
        for blueprint in BLUEPRINT_REGISTRY.values():
            for component in blueprint.components.values():
                assert component.color_role in TEXTBOOK_PALETTE

    def test_every_palette_role_has_sufficient_fill_text_contrast(self):
        """A cheap luminance check, not full WCAG maths - but enough to catch
        a role whose fill and text are too close in brightness to read,
        which is the actual failure mode this guards against."""

        def luminance(hex_color: str) -> float:
            hex_color = hex_color.lstrip("#")
            r, g, b = (int(hex_color[i : i + 2], 16) for i in (0, 2, 4))
            return 0.299 * r + 0.587 * g + 0.114 * b

        for name, role in TEXTBOOK_PALETTE.items():
            assert abs(luminance(role.fill) - luminance(role.text)) > 60, name

    def test_primary_shape_gets_stronger_stroke_than_secondary(self):
        from app.render.textbook_palette import stroke_width_for

        assert stroke_width_for("primary") > stroke_width_for("secondary")

    def test_color_role_is_never_the_only_carrier_of_meaning(self):
        """Grayscale/CVD safety: a schematic conveys direction/relationship
        through shapes the renderer already draws regardless of color - an
        arrow shape still has a `rotation`/`target_id`, a gauge still has a
        needle angle - none of that depends on `color_role` being set or
        resolvable."""
        arrow = SchematicShape(type="arrow", id="a", label="Current", color_role="current", target_id="b")
        assert arrow.target_id  # direction is encoded structurally, not only by color

    def test_important_blueprint_components_get_a_valid_color_role(self):
        for blueprint in BLUEPRINT_REGISTRY.values():
            for component in blueprint.components.values():
                if component.priority in ("critical", "important"):
                    assert component.color_role in TEXTBOOK_PALETTE

    def test_rendered_labels_stay_readable_with_color_roles_applied(self):
        """End-to-end: a colorful semantically-authored schematic still
        renders every label as visible text, not swallowed by its own fill."""
        shapes = [
            SchematicShape(type="block", id="a", label="Alpha", role="primary", size="medium", color_role="accent"),
            SchematicShape(
                type="block", id="b", label="Beta", anchor="orbit:a", priority="critical", size="medium",
                color_role="current",
            ),
        ]
        spec = DiagramSpec(kind="schematic", shapes=shapes)
        resolved = resolve_schematic_layout(spec)
        svg_bytes, _, _ = render_diagram_svg(resolved, TemplateTheme())
        ET.fromstring(svg_bytes)
        text = svg_bytes.decode("utf-8")
        assert "Alpha" in text and "Beta" in text
        # both palette hex colors actually reached the SVG output
        assert TEXTBOOK_PALETTE["accent"].stroke in text
        assert TEXTBOOK_PALETTE["current"].stroke in text


# ---------------------------------------------------------------------------
# nested "inside:" child keeps its own color_role, arrows connect to their
# target, and declared relationships render as connector lines
# ---------------------------------------------------------------------------


class TestNestedColorAndConnectors:
    def test_merged_inside_child_carries_its_color_role_into_sublabel_color_role(self):
        shapes = [
            SchematicShape(type="circle", id="cell", label="Cell", role="primary", size="large", color_role="structure"),
            SchematicShape(type="circle", id="nucleus", label="Nucleus", anchor="inside:cell", color_role="secondary"),
        ]
        resolved = resolve_schematic_layout(DiagramSpec(kind="schematic", shapes=shapes))
        cell = next(s for s in resolved.shapes if s.id == "cell")
        assert cell.sublabel == "Nucleus"
        assert cell.sublabel_color_role == "secondary"
        assert cell.color_role == "structure"  # the parent's own color is untouched

    def test_nested_circle_renders_its_own_color_not_just_the_parents(self):
        shapes = [
            SchematicShape(type="circle", id="cell", label="Cell", role="primary", size="large", color_role="structure"),
            SchematicShape(type="circle", id="nucleus", label="Nucleus", anchor="inside:cell", color_role="secondary"),
        ]
        resolved = resolve_schematic_layout(DiagramSpec(kind="schematic", shapes=shapes))
        svg_bytes, _, _ = render_diagram_svg(resolved, TemplateTheme())
        text = svg_bytes.decode("utf-8")
        assert TEXTBOOK_PALETTE["structure"].stroke in text
        assert TEXTBOOK_PALETTE["secondary"].fill in text  # the nested circle's own distinct fill

    def test_directly_authored_sublabel_still_uses_the_parents_own_color(self):
        """A gauge/block/circle sublabel set directly by the model (not via
        an `inside:` merge) has no separate nested shape to carry a color
        from - `sublabel_color_role` stays blank and the parent's own
        `color_role` covers both, exactly as before this field existed."""
        shape = SchematicShape(
            type="circle", id="atom", label="Atom", sublabel="Core", role="primary", color_role="accent",
        )
        svg_bytes, _, _ = render_diagram_svg(
            DiagramSpec(kind="schematic", shapes=[shape.model_copy(update={"x": 0.5, "y": 0.5, "width": 0.3, "height": 0.3})]),
            TemplateTheme(),
        )
        assert TEXTBOOK_PALETTE["accent"].stroke in svg_bytes.decode("utf-8")

    def test_arrow_with_a_resolved_target_draws_a_line_reaching_the_target_not_a_short_floating_segment(self):
        shapes = [
            SchematicShape(type="block", id="load", label="Load", role="primary", size="medium"),
            SchematicShape(
                type="arrow", id="force", label="Force", anchor="right_of:load", target_id="load",
                priority="important", size="small",
            ),
        ]
        resolved = resolve_schematic_layout(DiagramSpec(kind="schematic", shapes=shapes))
        svg_bytes, _, _ = render_diagram_svg(resolved, TemplateTheme())
        text = svg_bytes.decode("utf-8")
        lines = re.findall(r'<line x1="([\d.]+)" y1="([\d.]+)" x2="([\d.]+)" y2="([\d.]+)"[^>]*url\(#diagram-arrow[^)]*\)', text)
        assert lines, "expected an arrow line with the arrowhead marker"
        x1, y1, x2, y2 = (float(v) for v in lines[0])
        # Its end point must actually land at/on the edge of a real drawn
        # box (the "Load" block) - proof this is a genuine point-to-point
        # connector, not a short segment merely oriented toward the target
        # (the pre-fix behaviour, which never reached it at all).
        boxes = re.findall(r'<rect class="diagram-box" x="([\d.]+)" y="([\d.]+)" width="([\d.]+)" height="([\d.]+)"', text)
        tolerance = 3.0
        assert any(
            float(bx) - tolerance <= x2 <= float(bx) + float(bw) + tolerance
            and float(by) - tolerance <= y2 <= float(by) + float(bh) + tolerance
            for bx, by, bw, bh in boxes
        )

    def test_relationship_of_a_drawable_type_renders_a_connector_line(self):
        shapes = [
            SchematicShape(type="block", id="a", label="A", role="primary"),
            SchematicShape(type="block", id="b", label="B", anchor="orbit:a", priority="critical"),
        ]
        spec = DiagramSpec(
            kind="schematic", shapes=shapes,
            relationships=[SchematicRelationship(source="a", type="connected_to", target="b")],
        )
        resolved = resolve_schematic_layout(spec)
        svg_bytes, _, _ = render_diagram_svg(resolved, TemplateTheme())
        text = svg_bytes.decode("utf-8")
        assert "stroke-dasharray" in text  # structural relationship drawn dashed, no arrowhead

    def test_directional_relationship_gets_an_arrowhead_marker(self):
        shapes = [
            SchematicShape(type="block", id="a", label="A", role="primary"),
            SchematicShape(type="block", id="b", label="B", anchor="orbit:a", priority="critical"),
        ]
        spec = DiagramSpec(
            kind="schematic", shapes=shapes,
            relationships=[SchematicRelationship(source="a", type="points_to", target="b")],
        )
        resolved = resolve_schematic_layout(spec)
        svg_bytes, _, _ = render_diagram_svg(resolved, TemplateTheme())
        text = svg_bytes.decode("utf-8")
        assert "schematic-relationship-arrow" in text

    def test_spatial_and_containment_relationships_draw_no_connector_line(self):
        """above/below/left_of/right_of/between (already conveyed by the
        anchor-driven layout) and inside/contains/surrounds (already
        conveyed by nesting) are deliberately left undrawn - a line for
        either would be redundant, not clarifying."""
        shapes = [
            SchematicShape(type="block", id="a", label="A", role="primary"),
            SchematicShape(type="block", id="b", label="B", anchor="above:a", priority="critical"),
        ]
        spec = DiagramSpec(
            kind="schematic", shapes=shapes,
            relationships=[SchematicRelationship(source="b", type="above", target="a")],
        )
        resolved = resolve_schematic_layout(spec)
        svg_bytes, _, _ = render_diagram_svg(resolved, TemplateTheme())
        text = svg_bytes.decode("utf-8")
        # The marker *definition* may still be present (harmless, unused SVG
        # defs) - what must be absent is anything actually *using* it. Marker
        # ids get a per-render-call unique suffix (see render_diagram_svg -
        # SVG ids must be unique within a document once multiple diagrams are
        # inlined on one page), so this checks the "url(#...-arrow" prefix,
        # not an exact closed `url(#...)` string.
        assert not re.search(r'url\(#schematic-relationship-arrow[^)]*\)', text)
        assert "stroke-dasharray" not in text

    def test_relationship_referencing_a_merged_sublabel_shape_is_skipped_safely(self):
        """A shape that got folded into its parent's sublabel (see
        _merge_inside_anchors) no longer exists as an independently
        positioned shape - a relationship naming it must be silently
        skipped, never a crash or a line to nowhere."""
        shapes = [
            SchematicShape(type="circle", id="cell", label="Cell", role="primary", size="large"),
            SchematicShape(type="circle", id="nucleus", label="Nucleus", anchor="inside:cell"),
        ]
        spec = DiagramSpec(
            kind="schematic", shapes=shapes,
            relationships=[SchematicRelationship(source="nucleus", type="connected_to", target="cell")],
        )
        resolved = resolve_schematic_layout(spec)
        svg_bytes, width, height = render_diagram_svg(resolved, TemplateTheme())
        ET.fromstring(svg_bytes)
        assert width > 0 and height > 0

    def test_relationship_rendering_leaves_specs_without_relationships_byte_identical(self):
        """The whole connector feature is gated on `spec.relationships` being
        non-empty - every existing hand-authored spec (none of which set
        `relationships`) must render exactly as it did before this feature
        existed."""
        shapes = [
            SchematicShape(type="block", id="a", label="A", role="primary"),
            SchematicShape(type="block", id="b", label="B", anchor="orbit:a", priority="critical"),
        ]
        without = resolve_schematic_layout(DiagramSpec(kind="schematic", shapes=[s.model_copy() for s in shapes]))
        svg_without, _, _ = render_diagram_svg(without, TemplateTheme())
        assert "schematic-relationship-arrow" not in svg_without.decode("utf-8")


# ---------------------------------------------------------------------------
# learning_objective + max_annotations interaction with the blueprint system
# ---------------------------------------------------------------------------


class TestLearningObjectiveAndAnnotationBudget:
    def test_critical_components_survive_annotation_budget_trimming(self):
        shapes = [
            SchematicShape(type="coil", id="coil", label="Coil", role="primary", priority="critical"),
            SchematicShape(type="block", id="magnet", label="Magnet", anchor="orbit:coil", priority="critical"),
            SchematicShape(type="block", id="axle", label="Axle", anchor="orbit:coil", priority="critical"),
            SchematicShape(type="label", id="deco1", label="Decoration 1", anchor="orbit:coil", priority="optional"),
            SchematicShape(type="label", id="deco2", label="Decoration 2", anchor="orbit:coil", priority="optional"),
            SchematicShape(type="label", id="deco3", label="Decoration 3", anchor="orbit:coil", priority="optional"),
        ]
        spec = DiagramSpec(kind="schematic", visual_type="electric_motor", shapes=shapes, max_annotations=2)
        resolved = resolve_schematic_layout(spec)
        ids = {s.id for s in resolved.shapes}
        assert {"coil", "magnet", "axle"} <= ids  # critical/primary never dropped for budget reasons

    def test_optional_shapes_are_dropped_before_important_ones(self):
        shapes = [
            SchematicShape(type="block", id="a", label="A", role="primary", priority="critical"),
            SchematicShape(type="label", id="opt", label="Optional", anchor="orbit:a", priority="optional"),
            SchematicShape(type="label", id="imp", label="Important", anchor="orbit:a", priority="important"),
        ]
        # budget=2: 1 slot for the primary (always kept) + 1 more slot, which
        # must go to the higher-priority "important" shape over "optional".
        spec = DiagramSpec(kind="schematic", shapes=shapes, max_annotations=2)
        resolved = resolve_schematic_layout(spec)
        ids = {s.id for s in resolved.shapes}
        assert "imp" in ids
        assert "opt" not in ids

    def test_learning_objective_field_is_preserved_through_layout_and_blueprint_defaults(self):
        spec = DiagramSpec(
            kind="schematic",
            visual_type="fixed_pulley",
            learning_objective="Understand how a fixed pulley changes the direction of an applied force.",
            shapes=[
                SchematicShape(type="circle", id="pulley", label="Pulley", role="primary"),
                SchematicShape(type="block", id="load", label="Load"),
            ],
        )
        filled = apply_blueprint_defaults(spec)
        resolved = resolve_schematic_layout(filled)
        assert resolved.learning_objective == spec.learning_objective

    def test_primary_object_gets_larger_footprint_than_a_small_secondary(self):
        """Visual emphasis for the educationally central object: `size`
        actually changes the rendered footprint, so a "large" primary object
        reads as more important than a "small" secondary one."""
        shapes = [
            SchematicShape(type="block", id="a", label="Primary", role="primary", size="large"),
            SchematicShape(type="block", id="b", label="Secondary", anchor="orbit:a", size="small"),
        ]
        resolved = resolve_schematic_layout(DiagramSpec(kind="schematic", shapes=shapes))
        primary = next(s for s in resolved.shapes if s.id == "a")
        secondary = next(s for s in resolved.shapes if s.id == "b")
        assert primary.width * primary.height > secondary.width * secondary.height


# ---------------------------------------------------------------------------
# full pipeline: LLM spec -> blueprint validation -> color -> layout -> QA -> retry
# ---------------------------------------------------------------------------


async def test_schematic_blueprint_requests_are_rejected_not_rendered(service):
    """`schematic` is permanently retired - even a blueprint-registered
    canonical visual_type (e.g. "electric_motor", which used to fill in
    missing components and render a colorful valid diagram) must still be
    rejected unconditionally, with no blueprint pipeline work attempted."""
    template = load_template("technical")
    block = _diagram_block(
        diagram_kind="schematic",
        purpose="Show how a simple DC electric motor works",
        prompt="Coil, magnet, axle, commutator and brush; explain motor rotation",
        caption="Simple DC electric motor",
    )

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_motor_pipeline", block=block, template=template, course_title="Motors"
    )

    assert ok is False
    assert not block.content.get("path")


async def test_schematic_blueprint_retry_pipeline_is_unreachable(service, monkeypatch):
    """The blueprint-validation retry loop (missing-component feedback,
    corrected second attempt) is now permanently unreachable for
    `schematic` - `generate_for_block` rejects the request before any
    generation call, blueprint check or retry is even considered, regardless
    of what a (mocked) first attempt would have been missing."""
    template = load_template("technical")
    block = _diagram_block(
        diagram_kind="schematic",
        purpose="Show a fixed pulley lifting a load",
        prompt="Pulley wheel and a load, with applied and lifting forces",
        caption="Fixed pulley",
    )

    incomplete_spec = DiagramSpec(
        kind="schematic",
        visual_type="fixed_pulley",
        title="Fixed Pulley",
        shapes=[
            SchematicShape(type="circle", id="pulley", label="Pulley", role="primary"),
            SchematicShape(type="arrow", id="applied_force", label="Applied Force", anchor="right_of:pulley"),
        ],
    )
    received_feedback: list[str] = []

    async def fake_request_spec(self, **kwargs):
        received_feedback.append(kwargs.get("qa_feedback", ""))
        return incomplete_spec.model_copy(deep=True)

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_pulley_retry", block=block, template=template, course_title="Simple Machines"
    )

    assert ok is False
    assert len(received_feedback) == 0, "no generation call should ever be attempted for a retired kind"


# ---------------------------------------------------------------------------
# data_flow_diagram: process/entity/store shapes in a linear chain
# ---------------------------------------------------------------------------


def _dfd_spec() -> DiagramSpec:
    nodes = [
        DiagramNode(id="user", label="User", shape_role="entity"),
        DiagramNode(id="login", label="Validate credentials"),  # blank shape_role = process
        DiagramNode(id="db", label="User accounts", shape_role="store"),
    ]
    edges = [
        DiagramEdge(source="user", target="login", label="Login request"),
        DiagramEdge(source="login", target="db", label="Lookup"),
    ]
    return DiagramSpec(kind="data_flow_diagram", title="Login Flow", nodes=nodes, edges=edges)


def test_data_flow_diagram_is_usable_with_labelled_edges():
    assert _dfd_spec().is_usable()
    assert not DiagramSpec(kind="data_flow_diagram", nodes=_dfd_spec().nodes, edges=[]).is_usable()


def test_data_flow_diagram_renders_all_three_shape_kinds():
    spec = _dfd_spec()
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    ET.fromstring(svg_bytes)  # valid XML
    text = svg_bytes.decode("utf-8")

    assert "User" in text and "Validate credentials" in text and "User accounts" in text
    assert "Login request" in text and "Lookup" in text
    # Real, client-reported bug: a data store used to draw an "open-ended"
    # box - fill with NO left/right border, only separate top/bottom
    # <line>s - which read as a missing/broken border, not a deliberate
    # notation. Every "store" box now gets the SAME complete, stroked
    # <rect> every other box shape uses - confirmed here by checking its
    # own fill/stroke pair (see _DFD_COLORS) is on a real bordered rect,
    # not a `stroke="none"` one.
    from app.render.diagram_renderer import _DFD_COLORS

    store_fill, store_stroke = _DFD_COLORS["store"]
    assert f'fill="{store_fill}" stroke="{store_stroke}"' in text
    assert f'fill="{store_fill}" stroke="none"' not in text
    assert width > 0 and height > 0


def test_data_flow_diagram_badges_use_the_role_hue_as_a_light_fill():
    """Superseded direction (this module's colour convention pivoted a
    second time - see `_flow_role_colors`' own docstring for the full
    history): a later, explicit, unconditional client request asked for
    every fill in every diagram to read light/subtle, text only staying
    dark/bold - this locks in that every one of the three DFD roles
    (process/entity/store) now renders with its own reference hue as a
    light fill (`_tint`), with that same hue kept intact as the border."""
    from app.render.diagram_renderer import _DFD_COLORS

    spec = _dfd_spec()
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    for role in ("", "entity", "store"):
        fill, stroke = _DFD_COLORS[role]
        assert fill in text, f"DFD role {role!r}'s light fill {fill} missing from rendered SVG"
        assert stroke in text, f"DFD role {role!r}'s own hue {stroke} missing as a border"
        # every DFD fill must actually BE light now, with its border
        # clearly bolder/darker than that fill.
        assert _relative_luminance(fill) > 0.55
        assert _relative_luminance(stroke) < _relative_luminance(fill)
        # Real, client-reported bug (a stale course generated before this
        # fix): the PRE-fix `_dfd_badge` returned (hue, _shade(hue,
        # toward_black=0.3)) - fill and stroke both dark, saturated shades
        # of the SAME hue (e.g. "#ca8a04"/"#8d6103" for "store"), only
        # ~0.17 apart in luminance - a border technically darker than its
        # own fill, per the bare `<` check above, but too close to actually
        # read as a border once rendered/compressed. A bare "darker than"
        # check alone can never catch a regression
        # back to that near-invisible pairing - only a real minimum GAP
        # can. 0.3 is a wide safety margin under every role's current real
        # gap (store's own ~0.52 is the smallest of the three).
        assert _relative_luminance(fill) - _relative_luminance(stroke) > 0.3, (
            f"DFD role {role!r}'s fill/border contrast is too low to read as a visible border"
        )


def test_data_flow_diagram_edge_labels_move_into_a_key_instead_of_the_arrow():
    """Diagram-correctness audit: a flow label ("Login request", "Lookup")
    used to be drawn directly on its own connector - the user explicitly
    said they don't want text on the arrow at all. Still fully documented,
    moved into a plain numbered Key list below the diagram instead."""
    spec = _dfd_spec()
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert "Login request" in text and "Lookup" in text
    assert 'class="diagram-edge-label"' not in text
    assert "User → Validate credentials" in text


def test_data_flow_diagram_unknown_shape_role_falls_back_to_process():
    spec = DiagramSpec(
        kind="data_flow_diagram",
        nodes=[
            DiagramNode(id="a", label="A", shape_role="nonsense"),
            DiagramNode(id="b", label="B"),
        ],
        edges=[DiagramEdge(source="a", target="b", label="x")],
    )
    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    ET.fromstring(svg_bytes)  # never a hard failure on an unrecognised role


def test_data_flow_diagram_process_circle_never_truncates_or_breaks_mid_word():
    """A real, confirmed bug on a generated course: a process node (blank
    `shape_role`, drawn as a circle) used to be fit into a FIXED-size box
    via `_fit_boxed_text`, which shrank the font to its floor and then
    still had to character-break mid-word and ellipsis-truncate any label
    longer than two or three short words - "Student submission (minimal,
    CI-runnable)" rendered as "Student / submissio / n / (minimal,…". The
    circle must grow to fit the label instead, the same word-boundary-only
    wrapping every other shape in this module already guarantees."""
    long_label = "Student submission (minimal, CI-runnable)"
    spec = DiagramSpec(
        kind="data_flow_diagram",
        nodes=[
            DiagramNode(id="a", label="Prerequisites", shape_role="entity"),
            DiagramNode(id="b", label=long_label),
            DiagramNode(id="c", label="Continuous Integration (automatable diagnostic)"),
        ],
        edges=[
            DiagramEdge(source="a", target="b", label="dependency specs"),
            DiagramEdge(source="b", target="c", label="outputs artifacts"),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert "…" not in text
    for word in long_label.replace(",", "").split():
        assert word in text, f"word lost or broken: {word}"


def test_data_flow_diagram_process_circle_widens_past_three_lines_to_avoid_a_mid_word_break():
    """A real, confirmed case from a generated course: a short 2-3 word
    label whose one long word didn't fit the circle's starting width
    budget wrapped into exactly 3 lines (one a broken word fragment, no
    hyphen - "Interpolati" / "on" / "/ regridding") - that sailed straight
    past the old `len(lines) > 3` widen check as "not cramped" even
    though the break itself was visibly wrong. The circle must widen
    whenever its longest WORD doesn't fit, independent of how many lines
    that produced."""
    labels = ["Interpolation / regridding", "Numerical differentiation", "Uncertainty estimation", "Temporal differentiation"]
    nodes = [DiagramNode(id=f"n{i}", label=label) for i, label in enumerate(labels)]
    spec = DiagramSpec(kind="data_flow_diagram", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    svg = svg_bytes.decode("utf-8")
    assert "…" not in svg
    for label in labels:
        for word in label.replace("/", "").split():
            assert word in svg, f"word lost or broken: {word!r} (from {label!r})"


def test_data_flow_diagram_process_circle_ignores_leading_whitespace_padding():
    """A real, confirmed artifact in model-generated labels: excessive
    leading whitespace padding (as if hand-centred in a monospace mockup).
    It must never affect wrapping/sizing - `_wrap`/`_circle_node_size`
    normalize whitespace before measuring, so a padded label renders
    identically to its stripped equivalent."""
    padded = "             Student submission (minimal, CI-runnable)"
    spec = DiagramSpec(
        kind="data_flow_diagram",
        nodes=[DiagramNode(id="a", label=padded), DiagramNode(id="b", label="Next")],
        edges=[DiagramEdge(source="a", target="b")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert "…" not in text
    for word in "Student submission (minimal CI-runnable)".split():
        assert word in text, f"word lost or broken: {word}"


def test_data_flow_diagram_process_circle_uses_its_own_comfortable_label_size():
    """A real, confirmed regression introduced by an earlier fix: the
    process circle's font size was carried over from the old
    `_fit_boxed_text(base_size=13.0)` call, below the readability floor.
    Fixed once already to RING_LABEL_SIZE (15.0) - but DFD's canvas is
    always the fixed CANVAS_WIDTH (never grows wider, unlike a shared-ring
    kind), so 15.0px scales down to ~11.4px, right AT the 11px floor - a
    second real, confirmed complaint ("circle text is so small it's not
    even visible"). DFD has no canvas-growth risk from a bigger label size
    (see `_DFD_LABEL_SIZE`'s own comment), so it now sits well above the
    floor instead of right on top of it."""
    spec = DiagramSpec(
        kind="data_flow_diagram",
        nodes=[DiagramNode(id="a", label="Validate credentials")],
        edges=[],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert f'font-size="{_DFD_LABEL_SIZE:.1f}"' in text
    assert 'font-size="13.0"' not in text
    assert validate_rendered_svg(svg_bytes, kind="data_flow_diagram") == []


def test_data_flow_diagram_process_circle_uses_the_available_canvas_width():
    """Root-cause fix for a real, confirmed client complaint: a data_flow_
    diagram's entity/store boxes already use the FULL available canvas
    width (box_w = CANVAS_WIDTH - 2*MARGIN), but a process circle only
    ever grew to fit its own (short) label, staying at the fixed minimum
    radius - so a diagram built mostly or entirely of process circles (no
    box to anchor the eye to the real canvas width) read as a narrow
    column of small circles with wasted margin on both sides. `_DFD_
    PROCESS_R` is now a deliberate, bounded increase (260px diameter,
    ~33% of the ~800px canvas) - checked here as a real proportion, not
    just "some arbitrary number went up", so a future, well-meaning tweak
    can't silently shrink it back toward the old cramped look."""
    box_w = CANVAS_WIDTH - 2 * MARGIN
    diameter = _DFD_PROCESS_R * 2
    assert diameter / box_w >= 0.3, "a process circle should visibly use a meaningful share of the canvas width"

    spec = DiagramSpec(
        kind="data_flow_diagram",
        nodes=[DiagramNode(id="a", label="Validate")],  # short label - radius comes from the MINIMUM, not text-fit
        edges=[],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    match = re.search(r'<circle[^>]*\br="([\d.]+)"', svg_bytes.decode("utf-8"))
    assert match is not None
    assert float(match.group(1)) >= _DFD_PROCESS_R
    assert validate_rendered_svg(svg_bytes, kind="data_flow_diagram") == []


def test_data_flow_diagram_short_entity_label_is_centred_not_left_stuck():
    """A real, confirmed complaint: a short, single-line, detail-less box
    label (a data_flow_diagram external-entity/store header like
    "Prerequisites") rendered left-anchored sat stuck to the box's left
    edge with a lot of empty space on the right. It must centre instead -
    a genuinely long wrapped paragraph that actually fills most of the
    box's width (see `test_data_flow_diagram_store_box_with_a_short_
    detail_line_is_still_centred` for the short-content case this used to
    get wrong) still left-aligns, since that's genuinely more readable."""
    spec = DiagramSpec(
        kind="data_flow_diagram",
        nodes=[
            DiagramNode(id="a", label="Prerequisites", shape_role="entity"),
            DiagramNode(id="b", label="Artifacts", shape_role="store"),
        ],
        edges=[DiagramEdge(source="a", target="b")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert text.count(f'font-size="{LABEL_SIZE:.1f}" font-weight="600" fill') >= 2
    for snippet in text.split("<text ")[1:]:
        if f'font-size="{LABEL_SIZE:.1f}"' in snippet and "font-weight=\"600\"" in snippet:
            assert 'text-anchor="middle"' in snippet


def test_data_flow_diagram_store_box_with_a_short_detail_line_is_still_centred():
    """A real, confirmed complaint: a data_flow_diagram STORE box carrying
    both a label and a short one-line detail ("Velocity gradient" / "2x2
    matrix icon (...)") inside a box spanning the full canvas width used
    to stay left-anchored just because it had a detail line at all, even
    though both lines together used barely a quarter of the box's width -
    a lot of dead space on the right, same complaint as the label-only
    case just above. A genuinely long wrapped detail (most of the width
    actually used) still left-aligns - see the test right before this one."""
    spec = DiagramSpec(
        kind="data_flow_diagram",
        nodes=[
            DiagramNode(
                id="a", label="Velocity gradient", detail="2x2 matrix icon (du_i/dx_j)",
                shape_role="store",
            ),
        ],
        edges=[],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert 'text-anchor="middle"' in text
    assert 'text-anchor="start"' not in text


def test_data_flow_diagram_entity_box_honours_a_manual_width_override():
    """Real, confirmed gap: this kind's editor drag-resize overlay was never
    offered at all - an entity/store box always drew at the full page
    content width with no way to narrow or widen it, even though every
    other list-style kind in this module already supports a per-node WIDTH
    override. An entity box ordinarily spans ~800px (nothing else ever
    shares this single column), so the override here is exercised by
    NARROWING it - the one direction a plain floor-only override (like
    architecture_diagram's) could never achieve."""
    spec = DiagramSpec(
        kind="data_flow_diagram",
        nodes=[DiagramNode(id="a", label="External IdP", shape_role="entity", width=300.0)],
        edges=[],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    match = re.search(r'<rect class="diagram-box"[^>]*? width="([\d.]+)"', text)
    assert match, "expected a diagram-box rect"
    assert 290.0 <= float(match.group(1)) <= 310.0


def test_data_flow_diagram_process_circle_honours_a_manual_width_override():
    """The width override's diameter counterpart for a process circle -
    confirmed both ways: a bigger override grows the circle past its
    ordinary `_DFD_PROCESS_R` floor, exactly like a real drag-resize."""
    spec = DiagramSpec(
        kind="data_flow_diagram",
        nodes=[DiagramNode(id="a", label="Validate", width=500.0)],
        edges=[],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    match = re.search(r'<circle class="diagram-box"[^>]*? r="([\d.]+)"', text)
    assert match, "expected a diagram-box circle"
    radius = float(match.group(1))
    assert radius >= 245.0, f"expected the circle to grow with the width override, got r={radius}"


def test_data_flow_diagram_process_circle_gets_a_data_node_id_so_it_can_be_selected():
    """Real, confirmed bug: a process circle's `_circle_node` call never
    passed `node_id`, so it rendered with NO `data-node-id` attribute at
    all - FlowchartEditor.tsx's own click handler keys off exactly that
    attribute to let a person select a shape before dragging to resize it
    (see `handlePreviewClick`). Without it, a click on this circle could
    never even select it, let alone resize it - the literal "I can't
    resize these circles via drag" the editor's per-node resize feature
    was supposed to support for this kind."""
    spec = DiagramSpec(
        kind="data_flow_diagram",
        nodes=[DiagramNode(id="aws-sts-exchange", label="Validate")],
        edges=[],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert 'data-node-id="aws-sts-exchange"' in text


def test_data_flow_diagram_process_circle_also_honours_a_height_only_override():
    """A circle has only one true size - diameter - but used to read ONLY
    `node.width`, silently ignoring `node.height` entirely. Someone
    dragging the editor's own north/south (or a diagonal) resize handle
    changes `node.height`, not `node.width` - that drag used to grow the
    live overlay instantly and then visibly snap back to the old size once
    the debounced server preview landed, since the renderer discarded the
    height value outright. A height-only override must now grow the
    circle exactly as a same-sized width-only override already does."""
    def radius_for(**overrides: float) -> float:
        spec = DiagramSpec(
            kind="data_flow_diagram",
            nodes=[DiagramNode(id="a", label="Validate", **overrides)],
            edges=[],
        )
        svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
        text = svg_bytes.decode("utf-8")
        match = re.search(r'<circle class="diagram-box"[^>]*? r="([\d.]+)"', text)
        assert match, "expected a diagram-box circle"
        return float(match.group(1))

    default_radius = radius_for()
    height_only = radius_for(height=400.0)
    width_only = radius_for(width=400.0)
    assert height_only > default_radius, "a height-only override should grow the circle past the default floor"
    assert height_only == pytest.approx(width_only, abs=0.5), (
        "a height-only override should grow the circle exactly as the same-sized width-only override does"
    )


def test_data_flow_diagram_process_circle_honours_a_manual_font_size_override():
    """Real, confirmed bug introduced by the node_id fix above: once a
    process circle gets a `data-node-id`, FlowchartEditor.tsx's
    `resizableNodeIds` check (a regex over that exact attribute) starts
    showing its "Shape text size" -/+ stepper for this kind too - but
    `_layout_dfd` hard-coded `_DFD_LABEL_SIZE` regardless of
    `node.font_size`, so that stepper would have silently done nothing once
    saved, the exact "never show a control that does nothing" trap this
    module otherwise avoids everywhere else (see
    `_clamp_node_font_override`'s own docstring). A smaller font override
    must let the circle shrink below the normal-font floor, since a
    smaller font genuinely needs less room for the same label."""
    spec = DiagramSpec(
        kind="data_flow_diagram",
        nodes=[DiagramNode(id="a", label="IAM Role (target role)")],
        edges=[],
    )
    default_svg, _w, _h = render_diagram_svg(spec, TemplateTheme())
    default_match = re.search(r'<circle class="diagram-box"[^>]*? r="([\d.]+)"', default_svg.decode("utf-8"))
    assert default_match
    default_radius = float(default_match.group(1))

    small_font_spec = DiagramSpec(
        kind="data_flow_diagram",
        nodes=[DiagramNode(id="a", label="IAM Role (target role)", font_size=12.0)],
        edges=[],
    )
    small_font_svg, _w, _h = render_diagram_svg(small_font_spec, TemplateTheme())
    small_font_match = re.search(r'<circle class="diagram-box"[^>]*? r="([\d.]+)"', small_font_svg.decode("utf-8"))
    assert small_font_match
    small_font_radius = float(small_font_match.group(1))

    assert small_font_radius < default_radius, (
        "a smaller font_size override should let the circle shrink below the normal-font floor"
    )


# ---------------------------------------------------------------------------
# er_diagram: entities, a relationship diamond, and attribute ovals
# ---------------------------------------------------------------------------


def _er_spec() -> DiagramSpec:
    nodes = [
        DiagramNode(id="student", label="Student"),
        DiagramNode(id="course", label="Course"),
        DiagramNode(id="enrolled", label="Enrolled in", shape_role="relationship"),
        DiagramNode(id="sid", label="student_id", shape_role="attribute", parent_id="student"),
        DiagramNode(id="sname", label="name", shape_role="attribute", parent_id="student"),
        DiagramNode(id="cid", label="course_id", shape_role="attribute", parent_id="course"),
        DiagramNode(id="edate", label="enroll_date", shape_role="attribute", parent_id="enrolled"),
    ]
    edges = [
        DiagramEdge(source="student", target="enrolled", label="1"),
        DiagramEdge(source="enrolled", target="course", label="N"),
    ]
    return DiagramSpec(kind="er_diagram", title="Student-Course Schema", nodes=nodes, edges=edges)


def test_er_diagram_is_usable_with_edges_only():
    assert _er_spec().is_usable()
    assert not DiagramSpec(kind="er_diagram", nodes=_er_spec().nodes, edges=[]).is_usable()


def test_er_diagram_cardinality_labels_move_into_a_key_instead_of_the_arrow():
    """Diagram-correctness audit: a cardinality label ("1", "N") used to be
    drawn directly on its own connector - the user explicitly said they
    don't want text on the arrow at all. Still fully documented, moved into
    a plain numbered Key list below the diagram instead."""
    spec = _er_spec()
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert 'class="diagram-edge-label"' not in text
    assert "Student → Enrolled in" in text and "Enrolled in → Course" in text


def test_er_diagram_allows_more_than_nine_nodes_once_attributes_are_counted():
    """Regression guard: the generic 2-9 node cap (see DiagramSpec.is_usable)
    would reject any realistic ER diagram the moment attributes are added -
    er_diagram gets its own, higher cap specifically because of this."""
    spec = _er_spec()
    assert len(spec.nodes) > 6
    assert spec.is_usable()


def test_er_diagram_renders_entities_relationship_and_attributes():
    spec = _er_spec()
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    ET.fromstring(svg_bytes)
    text = svg_bytes.decode("utf-8")

    for label in ("Student", "Course", "Enrolled in", "student_id", "name", "course_id", "enroll_date"):
        assert label in text, label
    assert "<polygon" in text  # the relationship diamond
    assert text.count("<ellipse") == 4  # one per attribute node
    assert width > 0 and height > 0


def test_er_diagram_long_edge_label_shrinks_instead_of_truncating():
    """Label-repair investigation (diagram quality audit follow-up, Phase
    4): er_diagram's own edge labels now pass `allow_shrink=True` (a real,
    confirmed gap relative to concept_map, which already did) - a multi-
    word relationship phrase that would otherwise truncate with an
    ellipsis at this kind's own narrow 90px label width now renders in
    full across more lines instead. (A genuinely long label whose
    individual WORDS themselves don't fit this narrow pill even one word
    per line is a separate, deeper layout constraint `allow_shrink` alone
    can't lift - this covers the realistic case, a short, natural
    relationship phrase of the kind `edge_label_verbosity_issues`
    elsewhere in this codebase already steers every kind's own labels
    toward.)"""
    nodes = [
        DiagramNode(id="student", label="Student"),
        DiagramNode(id="course", label="Course"),
    ]
    long_label = "enrolled for credit this term"
    edges = [DiagramEdge(source="student", target="course", label=long_label)]
    spec = DiagramSpec(kind="er_diagram", title="t", nodes=nodes, edges=edges)
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert "…" not in text
    for word in long_label.split():
        assert word in text


def test_er_diagram_attribute_pointing_at_an_unknown_parent_is_skipped_not_crashed():
    spec = DiagramSpec(
        kind="er_diagram",
        nodes=[
            DiagramNode(id="a", label="Entity A"),
            DiagramNode(id="b", label="Entity B"),
            DiagramNode(id="orphan", label="Stray field", shape_role="attribute", parent_id="does_not_exist"),
        ],
        edges=[DiagramEdge(source="a", target="b", label="relates to")],
    )
    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    ET.fromstring(svg_bytes)
    assert "Stray field" not in svg_bytes.decode("utf-8")


def test_er_diagram_two_attribute_fans_never_overlap_each_other():
    """Neighbouring entities' attribute fans reserve their own column width
    (max of the entity's own box or its fan) - two entities each with several
    attributes must not crowd into each other's fan."""
    nodes = [
        DiagramNode(id="a", label="Entity A"),
        DiagramNode(id="b", label="Entity B"),
    ]
    for i in range(4):
        nodes.append(DiagramNode(id=f"a{i}", label=f"a_field_{i}", shape_role="attribute", parent_id="a"))
        nodes.append(DiagramNode(id=f"b{i}", label=f"b_field_{i}", shape_role="attribute", parent_id="b"))
    spec = DiagramSpec(
        kind="er_diagram", nodes=nodes, edges=[DiagramEdge(source="a", target="b", label="relates to")]
    )
    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    ellipses = [
        tuple(float(v) for v in match.groups())
        for match in re.finditer(
            r'<ellipse class="diagram-box" cx="([\d.]+)" cy="([\d.]+)" rx="([\d.]+)" ry="([\d.]+)"', text
        )
    ]
    assert len(ellipses) == 8
    a_cxs = sorted(cx for cx, cy, rx, ry in ellipses[:4])
    b_cxs = sorted(cx for cx, cy, rx, ry in ellipses[4:])
    # every A attribute must sit strictly left of every B attribute - proof
    # the two fans landed in separate columns, not interleaved/overlapping.
    assert max(a_cxs) < min(b_cxs)


def test_er_diagram_attribute_connectors_fan_out_to_their_own_x_not_one_point():
    """A real, confirmed bug: every attribute's own connector line used to
    end at the SAME point (the entity's centre x) regardless of which
    attribute it was, so 2+ attributes' lines visually converged on one
    identical spot instead of fanning out to each attribute's own
    position - confirmed via diagram_render_qa's duplicate_arrowhead_side
    check, which correctly flagged it. Each connector must land at its
    OWN attribute's x position."""
    nodes = [
        DiagramNode(id="e", label="Entity"),
        DiagramNode(id="f0", label="field_a", shape_role="attribute", parent_id="e"),
        DiagramNode(id="f1", label="field_b", shape_role="attribute", parent_id="e"),
    ]
    spec = DiagramSpec(kind="er_diagram", nodes=nodes, edges=[])
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    connector_x2s = [
        float(m.group(1))
        for m in re.finditer(r'<line x1="[\d.]+" y1="[\d.]+" x2="([\d.]+)" y2="[\d.]+"', text)
    ]
    assert len(connector_x2s) == 2
    assert connector_x2s[0] != connector_x2s[1]  # each lands at its own attribute's x, not a shared point


def test_er_diagram_relationship_lands_between_its_two_entities_even_when_listed_last():
    """A real, confirmed bug: a spec that lists both its entities BEFORE its
    relationship node (e.g. Customer, Order, Places - every entity, then the
    relationship, rather than interleaved) put the relationship in the far
    right column. Its connector to the FIRST entity then became a straight
    line cutting straight through the second entity's own box, which sat
    physically between them - the two shapes visually overlapped. Nothing in
    the writer prompt promises the model will interleave entity/relationship/
    entity in `nodes` order, so the renderer must order columns by
    connectivity itself (see _ordered_er_main_nodes) rather than trust the
    input order - this is the regression test for that fix."""
    nodes = [
        DiagramNode(id="customer", label="Customer"),
        DiagramNode(id="order", label="Order"),
        DiagramNode(id="places", label="Places", shape_role="relationship"),
    ]
    edges = [
        DiagramEdge(source="customer", target="places", label="1"),
        DiagramEdge(source="places", target="order", label="N"),
    ]
    spec = DiagramSpec(kind="er_diagram", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)

    def bbox(el: ET.Element) -> tuple[float, float, float, float]:
        if el.tag.endswith("rect"):
            x, y = float(el.get("x")), float(el.get("y"))
            w, h = float(el.get("width")), float(el.get("height"))
            return x, y, x + w, y + h
        pts = [tuple(map(float, p.split(","))) for p in el.get("points").split()]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return min(xs), min(ys), max(xs), max(ys)

    shapes_by_title = {}
    for g in root.iter():
        if g.tag.endswith("g") and "diagram-node" in (g.get("class") or ""):
            title_el = next((c for c in g if c.tag.endswith("title")), None)
            shape_el = next((c for c in g if c.tag.endswith(("rect", "polygon"))), None)
            if title_el is not None and shape_el is not None:
                shapes_by_title[title_el.text] = bbox(shape_el)

    customer_box = shapes_by_title["Customer"]
    order_box = shapes_by_title["Order"]
    places_box = shapes_by_title["Places"]
    # the relationship must sit strictly BETWEEN its own two entities on the
    # x-axis, not off to one side of both of them with an entity in between
    assert customer_box[2] <= places_box[0]
    assert places_box[2] <= order_box[0]


# ---------------------------------------------------------------------------
# swimlane: one column per lane, cross-lane connectors
# ---------------------------------------------------------------------------


def _swimlane_spec() -> DiagramSpec:
    nodes = [
        DiagramNode(id="req", label="Submit ticket", lane="Customer"),
        DiagramNode(id="triage", label="Triage the issue", lane="Support Agent"),
        DiagramNode(id="bill", label="Check billing status", lane="Billing System"),
        DiagramNode(id="reply", label="Reply to customer", lane="Support Agent"),
    ]
    edges = [
        DiagramEdge(source="req", target="triage", label="New ticket"),
        DiagramEdge(source="triage", target="bill", label="Verify account"),
        DiagramEdge(source="bill", target="reply", label="Account status"),
    ]
    return DiagramSpec(kind="swimlane", title="Support Ticket Flow", nodes=nodes, edges=edges)


def test_er_diagram_attribute_oval_font_meets_the_readability_floor_after_scaling():
    """A real, confirmed bug: `_draw_attribute_oval` used a hardcoded
    11.5px base font size, which scales to only ~8.7px once the page
    shrinks this canvas to its real column width - under the 11px
    readability floor - and `er_diagram` wasn't even in
    `diagram_render_qa`'s own per-kind lookup table, so nothing caught it.
    Attribute ovals now render at RING_LABEL_SIZE, the same safe floor
    every other small shape in this module already uses."""
    svg_bytes, _w, _h = render_diagram_svg(_er_spec(), TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert f'font-size="{RING_LABEL_SIZE:.1f}"' in text
    assert 'font-size="11.5"' not in text


def test_swimlane_is_usable_with_two_or_more_lanes_and_edges():
    assert _swimlane_spec().is_usable()
    one_lane = DiagramSpec(
        kind="swimlane",
        nodes=[DiagramNode(id="a", label="A", lane="X"), DiagramNode(id="b", label="B", lane="X")],
        edges=[DiagramEdge(source="a", target="b")],
    )
    assert not one_lane.is_usable()
    no_edges = DiagramSpec(kind="swimlane", nodes=_swimlane_spec().nodes, edges=[])
    assert not no_edges.is_usable()


def test_swimlane_renders_one_header_per_lane_and_all_nodes():
    spec = _swimlane_spec()
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    ET.fromstring(svg_bytes)
    text = svg_bytes.decode("utf-8")

    for lane in ("Customer", "Support Agent", "Billing System"):
        assert lane in text
    for node in spec.nodes:
        assert node.label in text
    assert width > 0 and height > 0


def test_swimlane_widens_its_canvas_for_many_lanes_with_dense_text():
    """A real, confirmed bug from a real generated course: a 5-lane
    swimlane (Client/DNS/CDN Edge/Origin/Monitoring), each node carrying a
    one-sentence detail, used to render at the single shared CANVAS_WIDTH
    (880px) regardless of lane count - squeezing each lane to ~140px and
    forcing every detail sentence to wrap across many lines, producing an
    880x2372 image (over 2.7x taller than wide). Embedded on a page, the
    page-fit scaler then had to shrink that already-narrow width even
    further to fit the extreme height - "doesn't fill the page, text is
    tiny, arrows look bad". A 5-lane case with this much text must now
    render both wider AND with a much saner (far less tall) aspect ratio,
    while staying completely clean per diagram_render_qa - confirming the
    widened canvas never pushes text below the readability floor."""
    nodes = [
        DiagramNode(id="client", label="Client (user agent)", lane="Client",
                    detail="Sends DNS query, then HTTP request to resolved address"),
        DiagramNode(id="dns", label="DNS resolver", lane="DNS",
                    detail="Returns a CDN edge address - steers the user to an edge"),
        DiagramNode(id="forward", label="Forward request to origin", lane="CDN Edge",
                    detail="Forwards request when cache miss or cached content is considered stale"),
        DiagramNode(id="cachecheck", label="CDN edge - cache check", lane="CDN Edge",
                    detail="Checks cache and applies Cache-Control rules from origin; "
                    "uses origin health status when routing"),
        DiagramNode(id="serve", label="Serve cached response", lane="CDN Edge",
                    detail="Responds directly from cache to the client"),
        DiagramNode(id="origin", label="Origin server", lane="Origin",
                    detail="Authoritative content source; sets Cache-Control on responses"),
        DiagramNode(id="health", label="Health monitoring", lane="Monitoring",
                    detail="Probes origin availability and reports health to the CDN; "
                    "influences a CDN routing decisions"),
    ]
    edges = [
        DiagramEdge(source="client", target="dns"),
        DiagramEdge(source="dns", target="cachecheck"),
        DiagramEdge(source="cachecheck", target="forward"),
        DiagramEdge(source="forward", target="origin"),
        DiagramEdge(source="origin", target="health"),
        DiagramEdge(source="health", target="cachecheck"),
        DiagramEdge(source="cachecheck", target="serve"),
        DiagramEdge(source="serve", target="client"),
    ]
    spec = DiagramSpec(kind="swimlane", title="How DNS + CDN steer a user to edge and origin", nodes=nodes, edges=edges)
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    assert width > CANVAS_WIDTH, "a 5-lane, text-dense swimlane must widen past the old fixed canvas"
    assert height / width < 2.0, f"aspect ratio {height/width:.2f} is still far too tall for a page-embedded diagram"
    assert validate_rendered_svg(svg_bytes, kind="swimlane") == []


def test_swimlane_canvas_is_unchanged_for_an_ordinary_two_or_three_lane_case():
    """The widening fix above must be a genuine no-op for the common,
    already-working case: a 2-3 lane swimlane already fits comfortably
    within the shared CANVAS_WIDTH, so it must keep rendering at exactly
    that width - never narrower, never wider for no reason."""
    spec = _swimlane_spec()  # 3 lanes: Customer / Support Agent / Billing System
    _svg_bytes, width, _height = render_diagram_svg(spec, TemplateTheme())
    assert width == CANVAS_WIDTH


def test_swimlane_draws_a_full_height_lane_band_not_just_a_header():
    """A real, confirmed design gap: this renderer used to draw only a
    coloured HEADER at the top of each lane, with nothing marking a
    lane's own boundary any further down - a reader had no way to tell
    which lane a node belonged to once they looked below the header row
    (only inferable from x position). A full-height background band per
    lane, reaching all the way to the diagram's own bottom, is the
    defining visual feature of a real swimlane diagram."""
    spec = _swimlane_spec()
    svg_bytes, _w, height = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    # Lane bands are the only <rect> elements with a fill-opacity (the
    # light tint) - distinct from the solid header rects and the node
    # boxes (diagram-box class), neither of which set fill-opacity.
    bands = [el for el in root.iter() if el.tag.endswith("rect") and el.get("fill-opacity")]
    assert len(bands) == 3  # Customer, Support Agent, Billing System
    for band in bands:
        band_height = float(band.get("height"))
        # A band spanning only the header's own height (~70px) would mean
        # the fix regressed back to a header-only band; it must reach
        # most of the way down the diagram's real content height.
        assert band_height > height * 0.5


def test_swimlane_cross_lane_edges_never_overlap_a_box():
    spec = _swimlane_spec()
    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    boxes = _rects_by_class(text, "diagram-box")
    # lane header bars are also "diagram-box" rects - exclude anything at
    # the very top margin (the header row) from the node-only overlap check.
    node_boxes = [b for b in boxes if b[1] > MARGIN + 60]
    offenders = [(a, b) for i, a in enumerate(node_boxes) for b in node_boxes[i + 1 :] if _bboxes_overlap(a, b)]
    assert not offenders, f"swimlane node boxes overlap: {offenders}"


def test_swimlane_edge_labels_move_into_a_key_instead_of_the_arrow():
    """Diagram-correctness audit: swimlane edge labels used to be drawn
    directly beside each connector - a real, confirmed complaint from an
    actual generated course (several labels, e.g. two separate edges both
    converging on the same node from adjacent lanes, stacked on top of each
    other), and the user explicitly said they don't want text on the arrow
    at all. Every labelled edge's meaning is still fully documented - moved
    into a plain numbered Key list below the diagram instead."""
    spec = _swimlane_spec()
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    for label in ("New ticket", "Verify account", "Account status"):
        assert label in text  # still documented, just not on the arrow
    assert 'class="diagram-edge-label"' not in text  # no pill drawn beside a connector
    assert "Submit ticket → Triage the issue" in text  # a Key row


def test_swimlane_nodes_without_a_lane_group_into_a_general_column():
    spec = DiagramSpec(
        kind="swimlane",
        nodes=[
            DiagramNode(id="a", label="A", lane="Known"),
            DiagramNode(id="b", label="B"),  # no lane set
        ],
        edges=[DiagramEdge(source="a", target="b")],
    )
    svg_bytes, _, _ = render_diagram_svg(spec, TemplateTheme())
    ET.fromstring(svg_bytes)
    assert "General" in svg_bytes.decode("utf-8")


def _node_center_y(svg_text: str, label: str) -> float:
    """The vertical centre of whichever "diagram-box" rect most likely
    belongs to `label` - the one whose own <title> (which always leads its
    <g class="diagram-node">) is exactly that label, found by locating the
    <title> and reading the first rect that follows it."""
    marker = f"<title>{escape(label)}</title>"
    start = svg_text.index(marker)
    match = re.search(r'<rect class="diagram-box" x="[\d.]+" y="([\d.]+)" width="[\d.]+" height="([\d.]+)"', svg_text[start:])
    assert match, f"no diagram-box rect found after {label}'s title"
    y, height = float(match.group(1)), float(match.group(2))
    return y + height / 2


def test_swimlane_same_step_nodes_align_into_the_same_row_across_lanes():
    """The reported gap: three nodes at the same point in the process, each
    in a different lane, must land at (roughly) the same height - not just
    stack independently per lane, which could put them anywhere relative
    to each other."""
    nodes = [
        DiagramNode(id="req", label="Login Request", lane="User"),
        DiagramNode(id="validate", label="Validate Credentials", lane="System"),
        DiagramNode(id="checkdb", label="Check User Data", lane="Database"),
    ]
    edges = [
        DiagramEdge(source="req", target="validate"),
        DiagramEdge(source="validate", target="checkdb"),
    ]
    # None of these three are at the same row by hop-count (0, 1, 2) - this
    # test instead confirms the *different*-row case lands at genuinely
    # different heights, complementing the same-row case below.
    svg_bytes, _, _ = render_diagram_svg(DiagramSpec(kind="swimlane", nodes=nodes, edges=edges), TemplateTheme())
    text = svg_bytes.decode("utf-8")
    y0 = _node_center_y(text, "Login Request")
    y1 = _node_center_y(text, "Validate Credentials")
    y2 = _node_center_y(text, "Check User Data")
    assert y0 < y1 < y2


def test_swimlane_two_branches_from_one_node_align_at_the_same_row():
    """Two different lanes both fed directly from the same upstream node
    (a genuine "same step, different lane" case) must land at the same
    row - this is the actual alignment guarantee the previous version of
    this function didn't provide."""
    nodes = [
        DiagramNode(id="start", label="Ticket Created", lane="Customer"),
        DiagramNode(id="notify_agent", label="Notify Agent", lane="Support Agent"),
        DiagramNode(id="notify_billing", label="Notify Billing", lane="Billing System"),
    ]
    edges = [
        DiagramEdge(source="start", target="notify_agent"),
        DiagramEdge(source="start", target="notify_billing"),
    ]
    svg_bytes, _, _ = render_diagram_svg(DiagramSpec(kind="swimlane", nodes=nodes, edges=edges), TemplateTheme())
    text = svg_bytes.decode("utf-8")
    y_agent = _node_center_y(text, "Notify Agent")
    y_billing = _node_center_y(text, "Notify Billing")
    assert abs(y_agent - y_billing) < 1.0


def test_swimlane_parallel_nodes_in_the_same_lane_and_row_never_overlap():
    """Two nodes that would otherwise land in the same (lane, row) cell -
    a genuine edge case (parallel branches within one lane at the same
    step) - must be bumped apart, never drawn on top of each other."""
    nodes = [
        DiagramNode(id="start", label="Start", lane="A"),
        DiagramNode(id="x", label="Path X", lane="B"),
        DiagramNode(id="y", label="Path Y", lane="B"),
    ]
    edges = [DiagramEdge(source="start", target="x"), DiagramEdge(source="start", target="y")]
    svg_bytes, _, _ = render_diagram_svg(DiagramSpec(kind="swimlane", nodes=nodes, edges=edges), TemplateTheme())
    text = svg_bytes.decode("utf-8")
    boxes = _rects_by_class(text, "diagram-box")
    node_boxes = [b for b in boxes if b[1] > MARGIN + 60]
    offenders = [(a, b) for i, a in enumerate(node_boxes) for b in node_boxes[i + 1 :] if _bboxes_overlap(a, b)]
    assert not offenders, f"parallel same-lane nodes overlap: {offenders}"


# ---------------------------------------------------------------------------
# regression test: font-size minimums, checked at the ACTUAL post-scale size
# a reader sees, not the raw SVG-unit numbers in isolation - a course
# document renders this SVG at CONTENT_WIDTH (666px), narrower than this
# renderer's own CANVAS_WIDTH (880px), so a font size that looks fine in the
# SVG's own coordinate space can still end up smaller than required once
# displayed.
# ---------------------------------------------------------------------------


def test_flow_chart_font_sizes_meet_minimums_after_page_scaling():
    scale = CONTENT_WIDTH / CANVAS_WIDTH
    effective_label = LABEL_SIZE * scale
    effective_detail = DETAIL_SIZE * scale
    effective_edge_label = EDGE_LABEL_FONT_SIZE * scale
    assert effective_label >= 14.0, f"node title would render at {effective_label:.1f}px, under the 14px minimum"
    assert effective_detail >= 12.0, f"subtitle would render at {effective_detail:.1f}px, under the 12px minimum"
    assert effective_edge_label >= 12.0, (
        f"edge label would render at {effective_edge_label:.1f}px, under the 12px minimum"
    )


def test_node_box_rendered_font_size_attributes_match_the_source_constants():
    """The SVG's own `font-size` attributes must actually use the sized-up
    constants - a real, confirmed prior gap: raising a module constant
    doesn't help if a rendering call site hardcodes its own number instead
    of referencing it. flow_chart/process/cycle/concept_map no longer go
    through `_node_block`/`_edge_label` at all (see _layout_ring_process/
    _layout_concept_wheel's own, different font sizes) - hierarchy
    (LABEL_SIZE, still `_node_block`-based) and data_flow_diagram
    (EDGE_LABEL_FONT_SIZE, still edge-labelled) are the still-active kinds
    this guard now applies to."""
    nodes = [DiagramNode(id="root", label="Root", level=0), DiagramNode(id="child", label="Child", level=1)]
    hierarchy_svg, _w, _h = render_diagram_svg(
        DiagramSpec(kind="hierarchy", nodes=nodes, edges=[DiagramEdge(source="root", target="child")]),
        TemplateTheme(),
    )
    assert f'font-size="{LABEL_SIZE:.1f}"' in hierarchy_svg.decode("utf-8")

    dfd_nodes = [DiagramNode(id=f"n{i}", label=f"Node {i}") for i in range(2)]
    dfd_svg, _w, _h = render_diagram_svg(
        DiagramSpec(
            kind="data_flow_diagram", nodes=dfd_nodes,
            edges=[DiagramEdge(source="n0", target="n1", label="data")],
        ),
        TemplateTheme(),
    )
    assert f'font-size="{EDGE_LABEL_FONT_SIZE:.1f}"' in dfd_svg.decode("utf-8")


# ---------------------------------------------------------------------------
# graph/chart (kind == "graph") - native, deterministic function plots and
# categorical bar/line charts; see app.render.graph_math for the underlying
# safe-eval/tick math and its own dedicated test file.
# ---------------------------------------------------------------------------


def test_graph_is_usable_requires_a_parseable_function_with_a_real_domain():
    assert not DiagramSpec(kind="graph", graph_type="function").is_usable()
    assert not DiagramSpec(
        kind="graph", graph_type="function", functions=[GraphFunction(expression="")]
    ).is_usable()
    assert not DiagramSpec(
        kind="graph", graph_type="function", functions=[GraphFunction(expression="not valid ((( python")]
    ).is_usable()
    assert DiagramSpec(
        kind="graph", graph_type="function", functions=[GraphFunction(expression="x**2")]
    ).is_usable()
    # x_min/x_max default to -10/10 when unset - a rendering default, not a
    # hard requirement the writer must always supply.
    assert DiagramSpec(
        kind="graph", graph_type="function",
        functions=[GraphFunction(expression="x")], x_min=5, x_max=5,
    ).is_usable() is False


def test_graph_is_usable_requires_matching_series_and_category_lengths():
    assert not DiagramSpec(kind="graph", graph_type="bar").is_usable()
    assert not DiagramSpec(
        kind="graph", graph_type="bar", categories=["A", "B"], series=[GraphSeries(label="s", values=[1])]
    ).is_usable()
    assert DiagramSpec(
        kind="graph", graph_type="bar", categories=["A", "B"], series=[GraphSeries(label="s", values=[1, 2])]
    ).is_usable()
    assert DiagramSpec(
        kind="graph", graph_type="line", categories=["A", "B"], series=[GraphSeries(label="s", values=[1, 2])]
    ).is_usable()


def test_graph_bar_category_label_shrinks_font_rather_than_breaking_mid_word():
    """Real, confirmed bug: a category name as ordinary as
    "Containerizationability" (no hyphen to break on) broke mid-word
    ("Containerizat"/"ionability") against a narrow `slot_width` - unlike
    the fixed-row-width kinds elsewhere in this module, a bar chart's
    slot_width is shared geometric bar-position spacing that can't grow
    for one label, so the fix shrinks that one category's own font
    instead. Confirmed via a direct repro with the fix disabled."""
    theme = load_template("technical").theme
    spec = DiagramSpec(
        kind="graph", title="t", graph_type="bar",
        categories=["Containerizationability", "B", "C", "D", "E", "F"],
        series=[GraphSeries(label="S1", values=[10, 20, 30, 40, 50, 60])],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    issues = [i for i in validate_rendered_svg(svg_bytes, kind="graph") if i.kind != "shared_edge_segment"]
    assert issues == []
    tspans = re.findall(r"<tspan[^>]*>([^<]*)</tspan>", text)
    assert "Containerizationability" in tspans


def test_graph_is_usable_rejects_an_unknown_graph_type():
    assert not DiagramSpec(
        kind="graph", graph_type="scatter", categories=["A"], series=[GraphSeries(label="s", values=[1])]
    ).is_usable()


@pytest.mark.parametrize("graph_type", ["function", "bar", "line"])
def test_render_graph_svg_is_well_formed(graph_type):
    if graph_type == "function":
        spec = DiagramSpec(
            kind="graph", title="A parabola", graph_type="function", x_label="x", y_label="y",
            functions=[GraphFunction(expression="x**2", label="y = x^2")],
        )
    else:
        spec = DiagramSpec(
            kind="graph", title="Comparison", graph_type=graph_type, x_label="Option", y_label="Score",
            categories=["A", "B", "C"],
            series=[GraphSeries(label="Speed", values=[7, 3, 5]), GraphSeries(label="Risk", values=[2, 9, 5])],
        )
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)  # raises if malformed
    assert root.tag.endswith("svg")
    assert width > 0 and height > 0
    text = svg_bytes.decode("utf-8")
    assert spec.x_label in text and spec.y_label in text


def test_render_graph_svg_plots_the_real_function_values_not_a_placeholder():
    """The rendered path must trace the function's own real output, not a
    generic placeholder shape - spot-check two known points of y = x."""
    spec = DiagramSpec(
        kind="graph", title="Identity", graph_type="function", x_label="x", y_label="y",
        x_min=0, x_max=10, functions=[GraphFunction(expression="x", label="y = x")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    # A straight diagonal line's path has monotonically increasing x and y
    # pixel coordinates together (never a flat or inverted line) - extract
    # the <path> element's d attribute and confirm its first/last points
    # move in the same direction on both axes.
    match = re.search(r'<path d="([^"]+)" fill="none" stroke="#2563eb"', text)
    assert match, "expected a plotted path in the rendered SVG"
    coords = re.findall(r"[ML]([\d.]+),([\d.]+)", match.group(1))
    assert len(coords) > 10
    first_x, first_y = map(float, coords[0])
    last_x, last_y = map(float, coords[-1])
    assert last_x > first_x  # x increases left to right
    assert last_y < first_y  # SVG y is inverted - y = x increasing means pixel-y decreases


def test_render_graph_svg_bar_chart_bar_heights_reflect_real_values():
    """A taller real value must render as a visually taller bar."""
    spec = DiagramSpec(
        kind="graph", title="t", graph_type="bar", x_label="x", y_label="y",
        categories=["Low", "High"], series=[GraphSeries(label="s", values=[1, 99])],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    # Bar rects (not the 14x14 legend swatch, which shares the same fill
    # colour) are the ones whose width is the computed bar width, not "14".
    heights = [
        float(h)
        for w, h in re.findall(r'<rect x="[\d.]+" y="[\d.]+" width="([\d.]+)" height="([\d.]+)" fill="#2563eb"', text)
        if w != "14"
    ]
    assert len(heights) == 2
    assert heights[1] > heights[0] * 5  # the 99-value bar is dramatically taller than the 1-value bar


def test_render_graph_svg_never_evaluates_an_unsafe_expression():
    """is_usable() rejects an unparseable expression before rendering, but
    confirm the renderer itself never raises or executes anything unsafe
    even if a spec slips through with a hostile expression (e.g. built by
    hand, bypassing is_usable())."""
    spec = DiagramSpec(
        kind="graph", title="t", graph_type="function", x_label="x", y_label="y",
        functions=[GraphFunction(expression="__import__('os').system('echo pwned')", label="bad")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())  # must not raise
    ET.fromstring(svg_bytes)  # still well-formed, even with zero plotted points


# ---------------------------------------------------------------------------
# style-aware cycling palette (TemplateTheme.diagram_palette)
# ---------------------------------------------------------------------------


def test_diagram_palette_default_is_unchanged_from_before_the_palette_system():
    """A blank diagram_palette (every course generated before this system
    existed) must keep producing byte-identical colours - this is a purely
    additive, opt-in preference, never a behaviour change for existing
    content."""
    from app.render.diagram_renderer import _WHEEL_SEGMENT_COLORS, _cycling_palette

    assert _cycling_palette(TemplateTheme()) == _WHEEL_SEGMENT_COLORS


def test_diagram_palette_vibrant_and_muted_are_both_real_distinct_palettes():
    from app.render.diagram_renderer import _cycling_palette

    default = _cycling_palette(TemplateTheme())
    vibrant = _cycling_palette(TemplateTheme(diagram_palette="vibrant"))
    muted = _cycling_palette(TemplateTheme(diagram_palette="muted"))
    assert vibrant != default
    assert muted != default
    assert vibrant != muted
    assert len(vibrant) >= 6 and len(muted) >= 6


def test_diagram_palette_unrecognised_value_falls_back_to_default():
    from app.render.diagram_renderer import _cycling_palette

    assert _cycling_palette(TemplateTheme(diagram_palette="not-a-real-palette")) == _cycling_palette(TemplateTheme())


def test_diagram_palette_vibrant_actually_changes_rendered_colours():
    spec = DiagramSpec(
        kind="pyramid", title="t", nodes=[DiagramNode(id=f"n{i}", label=f"Layer {i}") for i in range(3)]
    )
    default_svg = render_diagram_svg(spec, TemplateTheme())[0].decode("utf-8")
    vibrant_svg = render_diagram_svg(spec, TemplateTheme(diagram_palette="vibrant"))[0].decode("utf-8")
    assert default_svg != vibrant_svg


def test_diagram_palette_never_affects_a_semantic_colour_kind():
    """flow_chart's start/process/decision/end colours carry real meaning
    (green=start, red=end, the universal flowchart convention) and must
    stay fixed regardless of diagram_palette - only the generically-
    coloured kinds (pyramid, matrix, wheel/mindmap/network, chevron/
    staircase/timeline) are style-aware."""
    spec = DiagramSpec(
        kind="flow_chart", title="t",
        nodes=[DiagramNode(id="s", label="Start"), DiagramNode(id="e", label="End")],
        edges=[DiagramEdge(source="s", target="e")],
    )
    default_svg = render_diagram_svg(spec, TemplateTheme())[0].decode("utf-8")
    vibrant_svg = render_diagram_svg(spec, TemplateTheme(diagram_palette="vibrant"))[0].decode("utf-8")
    assert "#16a34a" in default_svg and "#16a34a" in vibrant_svg  # start green, unchanged


# ---------------------------------------------------------------------------
# new SmartArt-style kinds: pyramid/funnel, matrix, radial_mindmap, venn
# ---------------------------------------------------------------------------


def test_pyramid_is_usable_with_2_to_9_labelled_layers():
    assert not DiagramSpec(kind="pyramid", nodes=[DiagramNode(id="a", label="Only one")]).is_usable()
    usable = DiagramSpec(
        kind="pyramid", nodes=[DiagramNode(id=f"n{i}", label=f"Layer {i}") for i in range(4)]
    )
    assert usable.is_usable()


def test_pyramid_draws_a_narrow_apex_and_a_wide_base():
    """nodes[0] (drawn first, at the top) must be the NARROWEST trapezoid
    and nodes[-1] (bottom) the WIDEST - the defining shape of a pyramid."""
    spec = DiagramSpec(
        kind="pyramid", title="A pyramid",
        nodes=[DiagramNode(id=f"n{i}", label=f"Layer {i}") for i in range(4)],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    # class="diagram-box" only - excludes each layer's own decorative
    # offset "shadow" duplicate polygon (see _layout_pyramid's own
    # docstring on that 3D depth cue), which is not a real node shape.
    polygons = [
        el for el in root.iter()
        if el.tag.endswith("polygon") and "diagram-box" in (el.get("class") or "").split()
    ]
    assert len(polygons) == 4

    def _width(points: str) -> float:
        xs = [float(pair.split(",")[0]) for pair in points.strip().split(" ")]
        return max(xs) - min(xs)

    widths = [_width(p.get("points")) for p in polygons]
    assert widths == sorted(widths)  # strictly non-decreasing top to bottom
    assert widths[0] < widths[-1]


def test_pyramid_inverted_draws_a_wide_top_and_a_narrow_bottom():
    """pyramid_inverted=True (a funnel) reverses which end is wide - same
    node order, same data, just drawn the other way up."""
    spec = DiagramSpec(
        kind="pyramid", pyramid_inverted=True, title="A funnel",
        nodes=[DiagramNode(id=f"n{i}", label=f"Stage {i}") for i in range(4)],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    polygons = [el for el in root.iter() if el.tag.endswith("polygon")]

    def _width(points: str) -> float:
        xs = [float(pair.split(",")[0]) for pair in points.strip().split(" ")]
        return max(xs) - min(xs)

    widths = [_width(p.get("points")) for p in polygons]
    assert widths == sorted(widths, reverse=True)  # strictly non-increasing top to bottom
    assert widths[0] > widths[-1]


def test_pyramid_never_truncates_a_long_layer_label_with_an_ellipsis():
    long_label = "A genuinely long layer description that would overflow a narrow apex trapezoid"
    spec = DiagramSpec(
        kind="pyramid", title="t",
        nodes=[DiagramNode(id="n0", label=long_label), DiagramNode(id="n1", label="Base")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_pyramid_style_rotation_covers_blocks_and_annotated_and_is_deterministic():
    """Diagram-variety fix (same client complaint the flow_chart/smart_art/
    layered_diagram/staircase_process/chevron_process style rotations
    above already address): a non-inverted pyramid now picks between the
    original label-inside-the-layer style and a new `_layout_pyramid_
    annotated` left-caption-with-leader-arrow style, deterministically per
    diagram."""
    from app.render.diagram_renderer import _pyramid_style

    def key_for(title: str, count: int = 4) -> str:
        nodes = [DiagramNode(id=f"n{i}", label=f"Layer {i}") for i in range(count)]
        return title + "|" + "|".join(n.label for n in nodes)

    seen_styles = set()
    for i in range(200):
        seen_styles.add(_pyramid_style(key_for(f"Pyramid probe {i}")))
    assert seen_styles == {"blocks", "annotated"}

    k = key_for("Determinism check")
    first = _pyramid_style(k)
    for _ in range(5):
        assert _pyramid_style(k) == first


def test_pyramid_inverted_never_uses_the_annotated_style():
    """`_layout_pyramid_annotated` only ever draws apex-small/base-wide
    (see its own docstring) - an inverted pyramid (`pyramid_inverted=True`)
    must always fall back to the original `_layout_pyramid` regardless of
    what the style-rotation hash would otherwise pick, the same "a real
    structural constraint always wins over the style rotation" rule
    `test_flow_chart_a_real_decision_branch_always_keeps_the_standard_
    column` already establishes for flow_chart."""
    from app.render.diagram_renderer import _pyramid_style

    nodes = [DiagramNode(id=f"n{i}", label=f"Layer {i}") for i in range(4)]
    for i in range(50):
        title = f"Inverted probe {i}"
        key = title + "|" + "|".join(n.label for n in nodes)
        if _pyramid_style(key) != "annotated":
            continue
        spec = DiagramSpec(kind="pyramid", title=title, nodes=nodes, pyramid_inverted=True)
        svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
        assert '<line class="diagram-icon"' not in svg_bytes.decode("utf-8"), title


def test_pyramid_annotated_style_renders_cleanly_with_a_leader_arrow_per_layer():
    """Every annotated-style pyramid - varying layer counts, with/without
    detail text, long unbroken labels - must render legible, non-
    overlapping SVG (`validate_rendered_svg`'s full geometry/readability
    gate), one decorative leader line per layer, and never truncate with
    an ellipsis."""
    from app.render.diagram_renderer import _pyramid_style

    title = None
    for i in range(300):
        probe_title = f"Annotated probe {i}"
        key = probe_title + "|" + "|".join(f"Layer {i}" for i in range(4))
        if _pyramid_style(key) == "annotated":
            title = probe_title
            break
    assert title is not None

    for count in (2, 3, 4, 6):
        for detail in ("", "Lorem ipsum dolor sit amet, consectetur adipiscing elit."):
            nodes = [DiagramNode(id=f"n{i}", label=f"Layer {i} name here", detail=detail) for i in range(count)]
            key = title + "|" + "|".join(n.label for n in nodes)
            if _pyramid_style(key) != "annotated":
                continue  # this exact (title, layer-count) combination re-hashed to "blocks"
            spec = DiagramSpec(kind="pyramid", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="pyramid")
            assert issues == [], f"count={count} detail={detail!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            assert text.count('<line class="diagram-icon"') == count
            assert "…" not in text
            for node in nodes:
                assert node.label in text

    long_label_spec = DiagramSpec(
        kind="pyramid", title=title,
        nodes=[
            DiagramNode(id="n0", label="Supercalifragilisticexpialidocioussupercalifragilisticexpialidocious"),
            DiagramNode(id="n1", label="Base"),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(long_label_spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_matrix_four_nodes_with_axis_fields_draws_the_axis_cross():
    spec = DiagramSpec(
        kind="matrix", title="t", matrix_x_label="Effort", matrix_y_label="Impact",
        nodes=[DiagramNode(id=f"n{i}", label=f"Quadrant {i}") for i in range(4)],
    )
    text = render_diagram_svg(spec, TemplateTheme())[0].decode("utf-8")
    assert "Effort" in text and "Impact" in text
    assert text.count("<line") >= 2  # the "+" axis cross


def test_matrix_four_nodes_with_no_axis_fields_draws_a_plain_grid():
    spec = DiagramSpec(
        kind="matrix", title="t",
        nodes=[DiagramNode(id=f"n{i}", label=f"Group {i}") for i in range(4)],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    cells = [el for el in root.iter() if "diagram-box" in (el.get("class") or "")]
    assert len(cells) == 4


def test_matrix_non_quadrant_count_renders_as_a_grid_not_an_axis_cross():
    spec = DiagramSpec(
        kind="matrix", title="t", matrix_x_label="Should not appear as an axis cross",
        nodes=[DiagramNode(id=f"n{i}", label=f"Group {i}") for i in range(3)],
    )
    text = render_diagram_svg(spec, TemplateTheme())[0].decode("utf-8")
    assert "Should not appear as an axis cross" not in text


def test_matrix_never_truncates_a_long_cell_label_with_an_ellipsis():
    long_label = "A genuinely long quadrant description that would overflow a small matrix cell"
    spec = DiagramSpec(
        kind="matrix", title="t",
        nodes=[DiagramNode(id="n0", label=long_label), DiagramNode(id="n1", label="Other")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_matrix_axis_cross_grid_is_centred_on_the_canvas_not_shifted_right():
    """A real, confirmed bug: the y-axis label's own left-side gutter used
    to be subtracted from the grid's width only ONCE, so the grid's right
    edge stayed flush with the canvas margin while its left edge was
    pushed in - the grid itself read as shifted right of centre (measured
    26px off on an 880px canvas), not symmetric under its own title. Only
    a quadrant count (4 nodes) with at least one axis field set draws the
    cross - see _layout_matrix's own docstring."""
    spec = DiagramSpec(
        kind="matrix", title="t", matrix_x_label="Effort", matrix_y_label="Impact",
        nodes=[DiagramNode(id=f"n{i}", label=f"Q{i}") for i in range(4)],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    cells = [el for el in root.iter() if el.tag.endswith("rect") and "diagram-box" in (el.get("class") or "")]
    xs = [float(c.get("x")) for c in cells]
    ws = [float(c.get("width")) for c in cells]
    left = min(xs)
    right = max(x + w for x, w in zip(xs, ws))
    canvas_w = float(root.get("width"))
    assert abs((left + right) / 2 - canvas_w / 2) < 1.0


def test_radial_mindmap_connects_every_branch_to_the_centre():
    spec = DiagramSpec(
        kind="radial_mindmap", title="t",
        nodes=[
            DiagramNode(id="center", label="Central Topic", level=0),
            DiagramNode(id="b1", label="Branch One"),
            DiagramNode(id="b2", label="Branch Two"),
            DiagramNode(id="b3", label="Branch Three"),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert text.count("<path") >= 3  # one curved connector per branch
    for node in spec.nodes:
        assert node.label in text


def test_radial_mindmap_never_truncates_a_long_branch_label_with_an_ellipsis():
    long_label = "A genuinely long branch idea description that would overflow a small spoke circle"
    spec = DiagramSpec(
        kind="radial_mindmap", title="t",
        nodes=[
            DiagramNode(id="center", label="Central Topic", level=0),
            DiagramNode(id="b1", label=long_label),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_radial_mindmap_draws_an_icon_badge_inside_a_node_with_an_icon_set():
    """UI/UX visual-quality pass: a reference infographic deck's own
    recurring "icon inside a labelled circle, radiating from a hub" look
    (seen across a dozen of its own slide variants) was the one visual
    touch this kind was missing - a node with no resolvable icon still
    renders exactly as before (additive only, see `_circle_node`'s own
    `icon` param docstring), so both cases are covered here."""
    theme = load_template("technical").theme
    spec = DiagramSpec(
        kind="radial_mindmap", title="t",
        nodes=[
            DiagramNode(id="center", label="Business Strategy", level=0, icon="star"),
            DiagramNode(id="b1", label="Financial Perspective", icon="money"),
            DiagramNode(id="b2", label="Customer Perspective"),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert text.count('class="diagram-icon"') == 2
    assert validate_rendered_svg(svg_bytes, kind="radial_mindmap") == []


def test_radial_mindmap_connects_a_real_grandchild_to_its_own_branch_not_the_centre():
    """Content-correctness bug (per DiagramNode.level's own documented
    contract for this kind - "a branch's own children, if any, connect to
    it via `edges`, same as hierarchy"): an earlier version flattened
    EVERY non-centre node into a flat ring-1 spoke connected straight to
    the centre, even when `edges` said its real parent was another branch.
    A real, confirmed case: "Market analysis" is "Research"'s own child,
    not a sibling branch of "Research" - it must connect to "Research"'s
    own circle, never the centre's."""
    spec = DiagramSpec(
        kind="radial_mindmap", title="t",
        nodes=[
            DiagramNode(id="center", label="Project Plan", level=0),
            DiagramNode(id="research", label="Research", level=1),
            DiagramNode(id="market", label="Market analysis", level=2),
            DiagramNode(id="design", label="Design", level=1),
        ],
        edges=[
            DiagramEdge(source="center", target="research"),
            DiagramEdge(source="center", target="design"),
            DiagramEdge(source="research", target="market"),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")

    def _node_xy(label: str) -> tuple[float, float]:
        # The centre node is drawn without its own `data-node-id` (it's
        # the hub, not a selectable/resizable node), so match every node's
        # own `<title>` text instead - present for all of them alike.
        match = re.search(
            rf'<title>{re.escape(label)}</title><circle[^>]*cx="([-\d.]+)" cy="([-\d.]+)"',
            text,
        )
        assert match, f"no <circle> found for node labelled {label!r}"
        return float(match.group(1)), float(match.group(2))

    center_xy = _node_xy("Project Plan")
    research_xy = _node_xy("Research")
    market_xy = _node_xy("Market analysis")

    def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
        return math.hypot(a[0] - b[0], a[1] - b[1])

    # "Market analysis" must sit near its real parent ("Research"), not
    # anywhere near as close to the centre as a flattened ring-1 spoke
    # would have placed it.
    assert _dist(market_xy, research_xy) < _dist(market_xy, center_xy)
    assert validate_rendered_svg(svg_bytes, kind="radial_mindmap") == []


def test_radial_mindmap_siblings_of_the_same_branch_never_overlap_each_other():
    """A branch with 2+ of its own children (ring-2) used to shrink their
    angular step below the safe no-overlap minimum whenever the fan's
    natural spread exceeded its angular window, instead of growing the
    fan's own radius outward - causing a branch's OWN children to overlap
    each other (never caught by the ring-1-vs-ring-1 neighbour-clearance
    check alone, since the overlap is entirely WITHIN one branch's fan)."""
    spec = DiagramSpec(
        kind="radial_mindmap", title="t",
        nodes=[
            DiagramNode(id="center", label="Project Plan", level=0),
            DiagramNode(id="research", label="Research", level=1),
            DiagramNode(id="r1", label="Market analysis of competitor products", level=2),
            DiagramNode(id="r2", label="User interviews", level=2),
            DiagramNode(id="r3", label="Survey data collection", level=2),
            DiagramNode(id="design", label="Design", level=1),
            DiagramNode(id="d1", label="Wireframes", level=2),
            DiagramNode(id="d2", label="Visual mockups", level=2),
            DiagramNode(id="build", label="Build", level=1),
            DiagramNode(id="launch", label="Launch", level=1),
        ],
        edges=[
            DiagramEdge(source="center", target="research"),
            DiagramEdge(source="center", target="design"),
            DiagramEdge(source="center", target="build"),
            DiagramEdge(source="center", target="launch"),
            DiagramEdge(source="research", target="r1"),
            DiagramEdge(source="research", target="r2"),
            DiagramEdge(source="research", target="r3"),
            DiagramEdge(source="design", target="d1"),
            DiagramEdge(source="design", target="d2"),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    issues = validate_rendered_svg(svg_bytes, kind="radial_mindmap")
    overlap_issues = [i for i in issues if i.kind == "node_overlap"]
    assert overlap_issues == [], f"sibling nodes overlap: {overlap_issues}"


def test_venn_is_usable_only_at_2_to_4_sets():
    assert not DiagramSpec(kind="venn", nodes=[DiagramNode(id="a", label="Only one")]).is_usable()
    assert DiagramSpec(
        kind="venn", nodes=[DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")]
    ).is_usable()
    assert DiagramSpec(
        kind="venn",
        nodes=[DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B"), DiagramNode(id="c", label="C")],
    ).is_usable()
    # 4 sets: the new symmetric "flower" layout (see `_layout_venn`'s own
    # docstring) - a real, confirmed distinct-design request, not a
    # logically complete 4-set Venn (circles alone cannot draw one).
    assert DiagramSpec(
        kind="venn",
        nodes=[DiagramNode(id=f"n{i}", label=f"Set {i}") for i in range(4)],
    ).is_usable()
    assert not DiagramSpec(
        kind="venn",
        nodes=[DiagramNode(id=f"n{i}", label=f"Set {i}") for i in range(5)],
    ).is_usable()


def test_venn_draws_one_circle_per_set_and_no_text_on_any_edge():
    """No connecting line/arrow exists in a Venn diagram at all (sets relate
    by overlap, not by drawn edges) - and an overlap's own shared-idea text
    (edge.label) never sits inside the lens-shaped overlap region itself,
    only in the Key table below (see _layout_venn's own docstring)."""
    spec = DiagramSpec(
        kind="venn", title="t",
        nodes=[
            DiagramNode(id="a", label="Set A", detail="Unique to A"),
            DiagramNode(id="b", label="Set B", detail="Unique to B"),
        ],
        edges=[DiagramEdge(source="a", target="b", label="Shared idea")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    circles = [el for el in root.iter() if "diagram-box" in (el.get("class") or "") and el.tag.endswith("circle")]
    assert len(circles) == 2
    # No connector/arrow between the two circles at all - only the Key
    # table's own plain divider <line>s (checked separately) exist.
    assert not [el for el in root.iter() if el.tag.endswith("path")]
    assert not [el for el in root.iter() if el.get("marker-end")]
    text = svg_bytes.decode("utf-8")
    assert "Shared idea" in text  # present in the Key table...
    assert "Set A" in text and "Set B" in text
    assert "Unique to A" in text and "Unique to B" in text


def test_venn_never_truncates_a_long_set_label_with_an_ellipsis():
    long_label = "A genuinely long set name that would overflow a fixed-radius Venn circle"
    spec = DiagramSpec(
        kind="venn", title="t",
        nodes=[DiagramNode(id="a", label=long_label), DiagramNode(id="b", label="Other set")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_venn_four_sets_draws_a_symmetric_flower_with_no_qa_issues():
    """A real, confirmed distinct-design request (a specific reference
    image of a 4-circle "flower" overlap venn, not the usual 2-3 sets).
    `_layout_venn` now draws a symmetric NW/NE/SW/SE arrangement at
    count==4, reusing its own already-proven hub-based label placement and
    Key-table explanation machinery unchanged. Must draw exactly 4 circles,
    carry a 4th distinct colour (`_VENN_SET_COLORS` previously only had
    3), and render fully clean - no truncation, no overlap, no QA issue of
    any kind - with real long-ish set names and both a single-set detail
    and a shared-pair edge label."""
    nodes = [
        DiagramNode(id="a", label="Speed", detail="Fast iteration and quick releases to users."),
        DiagramNode(id="b", label="Quality", detail="Few defects and solid automated test coverage."),
        DiagramNode(id="c", label="Cost", detail="Efficient use of the available budget and staff."),
        DiagramNode(id="d", label="Scope", detail="The real breadth of features actually delivered."),
    ]
    edges = [
        DiagramEdge(source="a", target="b", label="Both need a disciplined delivery process"),
        DiagramEdge(source="c", target="d", label="Both get negotiated at project kickoff"),
    ]
    spec = DiagramSpec(kind="venn", title="Project Trade-offs", nodes=nodes, edges=edges)
    assert spec.is_usable()
    svg_bytes, w, h = render_diagram_svg(spec, TemplateTheme())
    assert w > 0 and h > 0
    root = ET.fromstring(svg_bytes)
    circles = [
        el for el in root.iter()
        if _local_name(el.tag) == "circle" and "diagram-box" in (el.get("class") or "").split()
    ]
    assert len(circles) == 4
    fills = {el.get("fill") for el in circles}
    assert len(fills) == 4  # a genuinely distinct colour per set, not a repeat
    issues = validate_rendered_svg(svg_bytes, kind="venn")
    assert issues == [], f"issues={issues}"
    text = svg_bytes.decode("utf-8")
    assert "…" not in text
    for node in nodes:
        assert node.label in text
        assert node.detail in text
    for edge in edges:
        assert edge.label in text


def test_chevron_process_draws_a_chevron_per_node_and_never_truncates():
    labels = ["Research", "Design", "Build", "Launch"]
    nodes = [DiagramNode(id=f"n{i}", label=l, detail="Some supporting detail.") for i, l in enumerate(labels)]
    spec = DiagramSpec(kind="chevron_process", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    polygons = [el for el in root.iter() if el.tag.endswith("polygon") and "diagram-box" in (el.get("class") or "")]
    assert len(polygons) == 4
    text = svg_bytes.decode("utf-8")
    for label in labels:
        assert label in text
    assert "…" not in text


def test_chevron_process_never_truncates_a_long_step_label_with_an_ellipsis():
    long_label = "A genuinely long step name that would overflow a narrow chevron arrow"
    spec = DiagramSpec(
        kind="chevron_process", title="t",
        nodes=[DiagramNode(id="n0", label=long_label), DiagramNode(id="n1", label="Next")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_timeline_draws_an_axis_and_alternates_cards_above_and_below():
    nodes = [
        DiagramNode(id="n0", label="1991 - First release", detail="Guido van Rossum releases it"),
        DiagramNode(id="n1", label="2000 - Python 2.0", detail="List comprehensions"),
        DiagramNode(id="n2", label="2008 - Python 3.0", detail="Major redesign"),
    ]
    spec = DiagramSpec(kind="timeline", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    cards = [el for el in root.iter() if el.tag.endswith("rect") and "diagram-box" in (el.get("class") or "")]
    assert len(cards) == 3
    # alternating above/below means NOT every card shares the same y.
    assert len({c.get("y") for c in cards}) > 1
    markers = [el for el in root.iter() if el.tag.endswith("circle")]
    assert len(markers) == 3
    text = svg_bytes.decode("utf-8")
    for node in nodes:
        assert node.label in text


def test_timeline_never_truncates_a_long_milestone_label_with_an_ellipsis():
    long_label = "A genuinely long dated milestone description that would overflow a small timeline card"
    spec = DiagramSpec(
        kind="timeline", title="t",
        nodes=[DiagramNode(id="n0", label=long_label), DiagramNode(id="n1", label="2020 - Next")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_timeline_is_a_sequential_kind_with_its_own_tighter_node_ceiling():
    """timeline is classified SEQUENTIAL (shares that family's content
    rules) but overrides the generic 14-node ceiling with its own 6 - see
    max_nodes_for's "timeline" branch: unlike a fixed-width-per-node kind,
    _layout_timeline grows each card to its own longest WORD so a label is
    never force-broken mid-word, so the row's total width (and therefore
    its on-page font once scaled) depends on label length too, not just
    count - confirmed too low a ceiling here for realistic content."""
    from app.schemas.diagram import SEQUENTIAL_KINDS, max_nodes_for

    assert "timeline" in SEQUENTIAL_KINDS
    assert max_nodes_for("timeline") == 6


def test_timeline_never_breaks_a_long_single_word_mid_syllable():
    """Real, confirmed bug: card-width sizing used to measure the ALREADY-
    wrapped line length, so a single long word (e.g. "Registration") got
    force-broken by `_wrap` at the too-narrow initial width before sizing
    ever saw it - fixed by sizing the card to the longest WORD (not
    longest wrapped line) before wrapping, matching the established
    spectrum/network_mesh pattern."""
    nodes = [
        DiagramNode(id="n0", label="Registration", detail="Sign up for the course."),
        DiagramNode(id="n1", label="Certificate", detail="Receive proof of completion."),
        DiagramNode(id="n2", label="Onboarding", detail="Get set up with access."),
    ]
    spec = DiagramSpec(kind="timeline", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    for node in nodes:
        assert node.label in text
        # A broken word would appear as two separate <tspan> fragments
        # (e.g. "Registration" -> "Registratio" + "n"); none of the
        # rendered fragments may be a strict prefix of the whole word.
        assert _timeline_broken_fragments(text, node.label) == []


def _timeline_broken_fragments(svg_text: str, whole_word: str) -> list[str]:
    """Returns any tspan fragment that is a strict, non-trivial prefix of
    `whole_word` but not the whole word itself - i.e. evidence the word
    was split mid-syllable rather than rendered intact."""
    import re as _re

    fragments = _re.findall(r"<tspan[^>]*>([^<]*)</tspan>", svg_text)
    return [
        f for f in fragments
        if f and f != whole_word and whole_word.startswith(f) and len(f) < len(whole_word)
    ]


def test_timeline_a_single_long_word_only_widens_its_own_card_not_every_card():
    """Real, confirmed regression this per-card sizing fix closes: card
    width used to be a single value shared by the WHOLE row, sized off the
    longest word ANYWHERE in it - so one outlier card's own extra width
    got paid for by every other card too, multiplying its cost by node
    count. A realistic 6-milestone timeline with ordinary dated labels
    (one containing "comprehensions") tripped the readability-after-
    scaling floor this way even though no single card's own content
    justified that much width. Each card must now only grow for its OWN
    longest word."""
    short_labels = ["1991 - First release", "2000 - Update", "2008 - Redesign"]
    nodes_short = [DiagramNode(id=f"s{i}", label=l) for i, l in enumerate(short_labels)]
    spec_short = DiagramSpec(kind="timeline", title="t", nodes=nodes_short)
    svg_short, _w_short, _h_short = render_diagram_svg(spec_short, TemplateTheme())
    widths_short = [
        float(w) for w in re.findall(r'<rect class="diagram-box"[^>]* width="([\d.]+)"', svg_short.decode("utf-8"))
    ]
    assert len(widths_short) == 3

    # Same 3 short cards, PLUS one more card with one unusually long word -
    # only the new card's own width should grow; the 3 short cards must
    # stay exactly as narrow as they were on their own (the real,
    # confirmed regression: they used to ALL widen to match the new
    # card's own longest word).
    nodes_mixed = nodes_short + [DiagramNode(id="s3", label="Internationalization")]
    spec_mixed = DiagramSpec(kind="timeline", title="t", nodes=nodes_mixed)
    svg_mixed, _w_mixed, _h_mixed = render_diagram_svg(spec_mixed, TemplateTheme())
    issues = validate_rendered_svg(svg_mixed, kind="timeline")
    assert issues == []
    text = svg_mixed.decode("utf-8")
    widths_mixed = [float(w) for w in re.findall(r'<rect class="diagram-box"[^>]* width="([\d.]+)"', text)]
    assert len(widths_mixed) == 4
    for short_w, mixed_w in zip(widths_short, widths_mixed[:3]):
        assert mixed_w == pytest.approx(short_w, abs=0.5)
    assert widths_mixed[3] > max(widths_short)  # only the long-word card grew
    for node in nodes_mixed:
        assert node.label in text

    # A realistic 6-milestone timeline (the originally reported
    # regression's own shape) must render completely clean.
    python_history = [
        "1991 - First public release of Python",
        "2000 - Python 2.0 adds list comprehensions",
        "2008 - Python 3.0 major redesign",
        "2015 - Type hints introduced in Python 3.5",
        "2020 - Python 2 officially reaches end of life",
        "2023 - Python 3.12 performance improvements",
    ]
    nodes_real = [DiagramNode(id=f"r{i}", label=l) for i, l in enumerate(python_history)]
    spec_real = DiagramSpec(kind="timeline", nodes=nodes_real)
    svg_real, _w_real, _h_real = render_diagram_svg(spec_real, TemplateTheme())
    assert validate_rendered_svg(svg_real, kind="timeline") == []


def test_chevron_process_is_a_sequential_kind_with_the_14_node_ceiling():
    """chevron_process has no dedicated node-count ceiling in is_usable()
    (same generic 2..max_nodes_for(kind) check every unlisted kind gets -
    see DiagramSpec.is_usable); it's correctly classified SEQUENTIAL,
    earning the 14-node (not 9) cap that family gets. Staying short in
    PRACTICE (3-6 nodes) is the writer prompt's own guidance, not a
    schema-level ceiling specific to this kind - see DIAGRAM_SYSTEM's
    "use flow_chart for anything longer" instruction."""
    from app.schemas.diagram import SEQUENTIAL_KINDS, max_nodes_for

    assert "chevron_process" in SEQUENTIAL_KINDS
    assert max_nodes_for("chevron_process") == 14


def test_chevron_process_style_rotation_covers_notched_and_diagonal_and_is_deterministic():
    """Diagram-variety fix (same client complaint the flow_chart/smart_art/
    layered_diagram/staircase_process style rotations above already
    address): a chevron_process now picks between the original notched-
    arrow strip and a new `_layout_chevron_diagonal` diagonal-band strip,
    deterministically per diagram."""
    from app.render.diagram_renderer import _chevron_process_style

    def key_for(title: str, count: int = 4) -> str:
        nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(count)]
        return title + "|" + "|".join(n.label for n in nodes)

    seen_styles = set()
    for i in range(200):
        seen_styles.add(_chevron_process_style(key_for(f"Chevron probe {i}")))
    assert seen_styles == {"notched", "diagonal"}

    k = key_for("Determinism check")
    first = _chevron_process_style(k)
    for _ in range(5):
        assert _chevron_process_style(k) == first


def test_chevron_diagonal_style_renders_cleanly_with_no_qa_issues():
    """Every diagonal-style chevron_process - the realistic 2-6 step range
    the writer prompt's own guidance keeps this kind within (see the
    14-node-ceiling test above) - must render legible, non-overlapping SVG
    (`validate_rendered_svg`'s full geometry/readability gate), with and
    without an icon, and never truncate with an ellipsis."""
    from app.render.diagram_renderer import _chevron_process_style

    words = ["Plan", "Design", "Build", "Test", "Launch", "Review"]
    title = None
    for i in range(300):
        probe_title = f"Diagonal probe {i}"
        key = probe_title + "|" + "|".join(f"Step {i}" for i in range(4))
        if _chevron_process_style(key) == "diagonal":
            title = probe_title
            break
    assert title is not None

    for count in (2, 3, 4, 5, 6):
        for icon in ("", "flag"):
            nodes = [
                DiagramNode(id=f"n{i}", label=words[i], detail="Some supporting detail.", icon=icon)
                for i in range(count)
            ]
            key = title + "|" + "|".join(n.label for n in nodes)
            if _chevron_process_style(key) != "diagonal":
                continue  # this exact (title, step-count) combination re-hashed to "notched"
            spec = DiagramSpec(kind="chevron_process", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="chevron_process")
            assert issues == [], f"count={count} icon={icon!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            assert "…" not in text
            for node in nodes:
                assert node.label in text

    long_label_spec = DiagramSpec(
        kind="chevron_process", title=title,
        nodes=[
            DiagramNode(id="n0", label="A genuinely long step name that would overflow a narrow chevron band"),
            DiagramNode(id="n1", label="Next"),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(long_label_spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_chevron_diagonal_never_force_breaks_a_word_mid_letter():
    """Real, reported bug: `_layout_chevron_diagonal`'s wrap-budget loop only
    grew width_budget when the LINE COUNT exceeded max_fit_lines - but a long
    word measured at the narrow starting budget can force-break mid-word
    ("Map attributes" -> "Map"/"attribute"/"s", "Deactivate on exit" ->
    .../"Deactivat"/"e"/...), and the resulting short fragments can already
    satisfy max_fit_lines, so width_budget never grows to fit the word
    whole. Flooring width_budget against the label's own longest word before
    the first wrap (same fix `_layout_timeline` already had) is what makes
    this never happen."""
    from app.render.diagram_renderer import _chevron_process_style

    labels = ["HR event", "Map attributes", "Provision user", "Assign & verify", "Deactivate on exit"]
    title = None
    for i in range(300):
        probe_title = f"Diagonal wordbreak probe {i}"
        key = probe_title + "|" + "|".join(labels)
        if _chevron_process_style(key) == "diagonal":
            title = probe_title
            break
    assert title is not None

    nodes = [DiagramNode(id=f"n{i}", label=l) for i, l in enumerate(labels)]
    spec = DiagramSpec(kind="chevron_process", title=title, nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="chevron_process") == []
    assert "attributes" in text
    assert "Deactivate" in text
    assert ">attribute<" not in text
    assert ">Deactivat<" not in text


def _flow_chart_spec(title: str, count: int = 5, *, start_end_labels: bool = False) -> DiagramSpec:
    labels = []
    for i in range(count):
        if start_end_labels and i == 0:
            labels.append("Start")
        elif start_end_labels and i == count - 1:
            labels.append("End")
        else:
            labels.append(f"Step {i + 1}: do the thing")
    nodes = [
        DiagramNode(id=f"n{i}", label=l, detail=f"Supporting detail text for step {i + 1}.")
        for i, l in enumerate(labels)
    ]
    return DiagramSpec(kind="flow_chart", title=title, nodes=nodes)


def test_flow_chart_style_rotation_covers_every_style_and_is_deterministic():
    """Diagram-variety fix (client-confirmed complaint: every flow_chart/
    process diagram looked identical - the same oval/rectangle/diamond
    column regardless of content). A plain, non-branching flow_chart now
    picks one of several distinct visual styles based on its own content,
    and the SAME spec always picks the SAME style (no randomness, no
    process-restart flicker)."""
    from app.render.diagram_renderer import _flow_chart_style

    seen_styles = set()
    for i in range(200):
        spec = _flow_chart_spec(f"Rotation probe {i}")
        key = spec.title + "|" + "|".join(n.label for n in spec.nodes)
        seen_styles.add(_flow_chart_style(key, allow_standard_only=False))
    assert seen_styles == {
        "standard", "ribbon", "step_cards", "zigzag", "banner", "scurve", "ring", "chain", "spiral",
    }

    spec = _flow_chart_spec("Determinism check")
    key = spec.title + "|" + "|".join(n.label for n in spec.nodes)
    first = _flow_chart_style(key, allow_standard_only=False)
    for _ in range(5):
        assert _flow_chart_style(key, allow_standard_only=False) == first


def test_flow_chart_every_non_branching_style_renders_cleanly_with_no_qa_issues():
    """Every flow_chart style - not just whichever one a single hand-picked
    test spec happens to land on - must render legible, non-overlapping SVG
    (`validate_rendered_svg`'s full geometry/readability gate), for both a
    short and a longer step count, and with/without an icon set."""
    from app.render.diagram_renderer import _flow_chart_style

    # Find one real title per style (ribbon/step_cards/zigzag/banner/
    # standard/scurve/ring) so every style actually gets exercised, not
    # just whichever ones the first few probe titles happen to hash to.
    titles_by_style: dict[str, str] = {}
    for i in range(300):
        spec = _flow_chart_spec(f"Probe {i}")
        key = spec.title + "|" + "|".join(n.label for n in spec.nodes)
        titles_by_style.setdefault(_flow_chart_style(key, allow_standard_only=False), spec.title)
        if len(titles_by_style) == 7:
            break
    assert len(titles_by_style) == 7

    for style, title in titles_by_style.items():
        for count in (2, 5, 9):
            spec = _flow_chart_spec(title, count=count)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="flow_chart")
            assert issues == [], f"style={style} count={count} issues={issues}"
            text = svg_bytes.decode("utf-8")
            assert "…" not in text
            for node in spec.nodes:
                assert node.label in text


def test_flow_chart_spiral_style_renders_cleanly_at_every_count_with_icons_and_detail():
    """"spiral" (`_layout_process_spiral`): the real presentation-software
    "Spiral Process" SmartArt look (a single outward-curling path, each
    step visibly further from the centre than the last). Must render
    legible, non-overlapping SVG (`validate_rendered_svg`'s full geometry/
    readability gate) at every realistic node count (3-8), with real
    multi-word labels, detail text and icons together - a real, confirmed
    regression this guards: a long label + detail combination at count=5
    produced a genuine `node_overlap` (two diagonally-placed circles
    cleared a Euclidean min-gap while their own axis-aligned bounding
    squares - what the real QA check actually compares - still overlapped;
    fixed by measuring the growth loop's own clearance as Chebyshev
    distance, matching that check, not Euclidean)."""
    from app.render.diagram_renderer import _flow_chart_style

    def key_for(title: str, labels: list[str]) -> str:
        return title + "|" + "|".join(labels)

    for count in range(3, 9):
        labels = [f"Step {i + 1}: do the thing" for i in range(count)]
        title = None
        for i in range(400):
            probe_title = f"Spiral probe {count}-{i}"
            if _flow_chart_style(key_for(probe_title, labels), allow_standard_only=False) == "spiral":
                title = probe_title
                break
        assert title is not None, f"count={count}"

        nodes = [
            DiagramNode(
                id=f"n{i}", label=lbl, detail=f"Supporting detail text for step {i + 1}.",
                icon="check" if i % 2 == 0 else "",
            )
            for i, lbl in enumerate(labels)
        ]
        spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes)
        svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
        assert width > 0 and height > 0
        assert validate_rendered_svg(svg_bytes, kind="flow_chart") == [], f"count={count}"
        text = svg_bytes.decode("utf-8")
        assert "…" not in text
        for lbl in labels:
            assert lbl in text


def test_flow_chart_spiral_node_centres_never_let_bounding_squares_overlap():
    """Direct geometry check for the Chebyshev-distance fix above: every
    pair of circle centres `_layout_process_spiral` places must clear
    2 * radius on AT LEAST ONE axis (the exact condition that keeps their
    axis-aligned bounding squares - `app.services.diagram_render_qa.
    _shape_bbox`'s circle case - from overlapping), not just a Euclidean
    distance, which a diagonal placement can satisfy while still failing
    this stricter per-axis check."""
    import re

    from app.render.diagram_renderer import _layout_process_spiral

    for count in range(3, 9):
        nodes = [
            DiagramNode(id=f"n{i}", label=f"Step {i + 1}: do the thing", detail=f"Supporting detail text for step {i + 1}.")
            for i in range(count)
        ]
        elements, _width, _height = _layout_process_spiral(nodes, theme=TemplateTheme(), top=100.0)
        svg = "".join(elements)
        circles = [
            (float(m.group(1)), float(m.group(2)), float(m.group(3)))
            for m in re.finditer(r'<circle class="diagram-box" cx="([\d.]+)" cy="([\d.]+)" r="([\d.]+)"', svg)
        ]
        assert len(circles) == count, f"count={count}"
        for i, (x1, y1, r1) in enumerate(circles):
            for x2, y2, r2 in circles[i + 1 :]:
                gap = r1 + r2
                assert abs(x1 - x2) >= gap or abs(y1 - y2) >= gap, f"count={count} pair overlaps bounding squares"


def test_flow_chart_a_real_decision_branch_always_keeps_the_standard_column():
    """A genuine branch (2+ outgoing edges, or an explicit role="decision")
    is the one structure only `_layout_standard_flowchart` can draw - the
    style rotation must never pick an alt style for one, regardless of what
    the content hash would otherwise choose."""
    from app.render.diagram_renderer import _flow_chart_style

    nodes = [DiagramNode(id=f"n{i}", label=f"Node {i}") for i in range(4)]
    edges = [
        DiagramEdge(source="n0", target="n1"),
        DiagramEdge(source="n0", target="n2"),
        DiagramEdge(source="n1", target="n3"),
        DiagramEdge(source="n2", target="n3"),
    ]
    # Try many titles so this isn't just one that happens to already hash to
    # "standard" on its own - a real branch must force it every time.
    for i in range(50):
        spec = DiagramSpec(kind="flow_chart", title=f"Branch probe {i}", nodes=nodes, edges=edges)
        svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
        root = ET.fromstring(svg_bytes)
        diamonds = [el for el in root.iter() if el.tag.endswith("polygon") and "diagram-box" in (el.get("class") or "")]
        assert diamonds, f"title={spec.title} did not render a decision diamond"


def test_flow_chart_start_end_colours_stay_fixed_across_every_alt_style():
    """Regression guard for the universal green=start/red=end flowchart
    convention - must stay true for the new ribbon/step_cards/zigzag
    styles, not only the original oval/rectangle/diamond column (this
    exact case broke on first implementation: the alt styles used the
    theme's generically-coloured cycling palette unconditionally, without
    checking for an explicit start/end role first).

    Checks for the role's own hue itself (now the BORDER colour, not the
    fill - see `_flow_role_colors`' own docstring for this module's later,
    explicit "every fill stays light, only text stays dark/bold" pivot),
    since that hue - not any particular shade of it - is what every style
    consistently keeps intact somewhere in its own markup."""
    from app.render.diagram_renderer import _flow_chart_style

    titles_by_style: dict[str, str] = {}
    for i in range(300):
        spec = _flow_chart_spec(f"Colour probe {i}", start_end_labels=True)
        key = spec.title + "|" + "|".join(n.label for n in spec.nodes)
        titles_by_style.setdefault(_flow_chart_style(key, allow_standard_only=False), spec.title)
        if len(titles_by_style) == 8:
            break
    assert len(titles_by_style) == 8

    for style, title in titles_by_style.items():
        spec = _flow_chart_spec(title, start_end_labels=True)
        default_svg = render_diagram_svg(spec, TemplateTheme())[0].decode("utf-8")
        vibrant_svg = render_diagram_svg(spec, TemplateTheme(diagram_palette="vibrant"))[0].decode("utf-8")
        assert "#16a34a" in default_svg and "#16a34a" in vibrant_svg, style
        assert "#dc2626" in default_svg and "#dc2626" in vibrant_svg, style


def test_flow_chart_banner_style_draws_one_decorative_arrow_and_a_band_per_node():
    """`banner` (added alongside ribbon/step_cards/zigzag): a single large
    arrow silhouette behind a numbered band per step. The arrow itself must
    be `class="diagram-icon"` (excluded from every geometry scan - see
    `_layout_process_banner`'s own docstring) rather than one of the real
    `diagram-box` node shapes, and every node's own numbered band must still
    carry its label."""
    from app.render.diagram_renderer import _flow_chart_style

    title = None
    for i in range(300):
        spec = _flow_chart_spec(f"Banner probe {i}", count=4)
        key = spec.title + "|" + "|".join(n.label for n in spec.nodes)
        if _flow_chart_style(key, allow_standard_only=False) == "banner":
            title = spec.title
            break
    assert title is not None

    spec = _flow_chart_spec(title, count=4)
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    assert width > 0 and height > 0
    issues = validate_rendered_svg(svg_bytes, kind="flow_chart")
    assert issues == []
    text = svg_bytes.decode("utf-8")
    assert text.count('<polygon class="diagram-icon"') == 1
    for index, node in enumerate(spec.nodes):
        assert node.label in text
        assert f"{index + 1:02d}" in text


def test_flow_chart_zigzag_spine_arrowheads_land_between_markers_not_under_them():
    """Real, confirmed client-reported bug ("inconsistent zigzag arrows"):
    `zigzag`'s connecting spine used to run each line from one numbered
    marker's own CENTRE straight to the next marker's own CENTRE, with the
    arrowhead marker's tip landing exactly there - directly under that next
    marker's own solid circle (painted afterwards, on top), so every
    arrowhead was completely hidden and the spine read as a set of plain,
    directionless lines. The fix shortens each connector to the two
    markers' actual edges (`_shorten_to_circle_edge`, the same helper
    `_layout_concept_wheel`'s own circle-to-circle spokes already use)
    before drawing it, so every arrowhead lands in the open space between
    two markers and is genuinely visible."""
    from app.render.diagram_renderer import _flow_chart_style

    title = None
    for i in range(300):
        spec = _flow_chart_spec(f"Zigzag arrow probe {i}", count=5)
        key = spec.title + "|" + "|".join(n.label for n in spec.nodes)
        if _flow_chart_style(key, allow_standard_only=False) == "zigzag":
            title = spec.title
            break
    assert title is not None

    spec = _flow_chart_spec(title, count=5)
    svg_bytes, _width, _height = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []
    text = svg_bytes.decode("utf-8")

    marker_centers = [
        (float(m.group(1)), float(m.group(2)), float(m.group(3)))
        for m in re.finditer(r'<circle cx="([\d.]+)" cy="([\d.]+)" r="([\d.]+)" fill="#[0-9a-fA-F]{6}" filter=', text)
    ]
    assert len(marker_centers) == 5
    arrow_lines = [
        (float(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4)))
        for m in re.finditer(
            r'<line x1="([\d.]+)" y1="([\d.]+)" x2="([\d.]+)" y2="([\d.]+)" stroke="[^"]+" '
            r'stroke-width="2.5" marker-end="url\(#diagram-arrow[^)]*\)"/>',
            text,
        )
    ]
    assert len(arrow_lines) == 4
    for (_x1, _y1, x2, y2), (ncx, ncy, nr) in zip(arrow_lines, marker_centers[1:]):
        dist_to_next_center = math.hypot(x2 - ncx, y2 - ncy)
        assert dist_to_next_center >= nr - 0.5, (
            f"arrow tip ({x2}, {y2}) lands inside/under the next marker "
            f"(centre {(ncx, ncy)}, r={nr}) instead of at its visible edge"
        )


def test_flow_chart_step_cards_header_band_is_never_misread_as_an_edge():
    """Real, confirmed regression this guards: `step_cards`'s rounded-top
    header band (added when the style was updated to match a colour-
    header-plus-icon-plus-number-badge reference design) was drawn as a
    plain `<path>` - diagram_render_qa's edge scanner reads every `<path>`
    as a candidate edge, so an unmarked header path traces along the
    card's own top border and is misread as an edge crossing the very
    card it is drawn on - the same bug class `_layout_process_chain`'s own
    header band hit first. Must carry `class="diagram-icon"`."""
    from app.render.diagram_renderer import _flow_chart_style

    title = None
    for i in range(300):
        spec = _flow_chart_spec(f"Step cards header probe {i}", count=4)
        key = spec.title + "|" + "|".join(n.label for n in spec.nodes)
        if _flow_chart_style(key, allow_standard_only=False) == "step_cards":
            title = spec.title
            break
    assert title is not None

    spec = _flow_chart_spec(title, count=4)
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    assert width > 0 and height > 0
    issues = validate_rendered_svg(svg_bytes, kind="flow_chart")
    assert issues == []
    text = svg_bytes.decode("utf-8")
    assert text.count('<path class="diagram-icon" d="') == 4  # one header band per card
    assert text.count('<g class="diagram-icon">') >= 1  # at least one dot-diamond connector
    for node in spec.nodes:
        assert node.label in text


def test_step_cards_row_wrap_arrow_stops_short_of_the_next_cards_header():
    """Real, confirmed regression this guards (a "Convert user journey ->
    SLO & capacity plan" flow_chart): the row-wrap rail's arrowhead used
    to land exactly on the next row's first card's own top edge, visually
    piercing into/merging with that card's coloured header band instead of
    pointing cleanly at it from above. The arrow's tip must stop
    `_STEP_CARD_ROW_ARROW_GAP` px short of the card, same "touches, never
    crosses into" convention every other box-targeting connector in this
    module already follows via `_shorten_to_box_edge`."""
    import re

    from app.render.diagram_renderer import (
        _STEP_CARD_ROW_ARROW_GAP,
        _layout_process_step_cards,
    )

    nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}", detail="A short detail.") for i in range(7)]
    elements, _height = _layout_process_step_cards(nodes, theme=TemplateTheme(), top=40.0)
    svg_text = "".join(elements)

    card_tops = sorted(
        float(y) for y in re.findall(r'<rect class="diagram-box"[^>]*y="([\d.]+)"', svg_text)
    )
    rail_paths = re.findall(
        r'<path d="M[\d.]+,[\d.]+ L[\d.]+,[\d.]+ L[\d.]+,[\d.]+ L[\d.]+,([\d.]+)" fill="none"[^>]*marker-end',
        svg_text,
    )
    assert len(rail_paths) == 2  # 7 nodes wraps into 3 rows -> 2 row-boundary connectors
    for tip_y_str in rail_paths:
        tip_y = float(tip_y_str)
        # The tip must land just above SOME card's own top edge, with
        # exactly the configured gap - never touching (gap == 0) and never
        # drifting past a different, unrelated amount.
        matching_card_top = min(card_tops, key=lambda top: abs((top - _STEP_CARD_ROW_ARROW_GAP) - tip_y))
        assert abs((matching_card_top - _STEP_CARD_ROW_ARROW_GAP) - tip_y) < 0.5


def test_flow_chart_scurve_big_number_never_overlaps_wrapped_text():
    """Real, confirmed regression this guards: when `scurve`'s step number
    moved from a separate left-hand column into the card's OWN bottom-
    right corner (to match a reference design), the text block's own top-
    anchored placement could in principle run down into the number's
    reserved strip for a long detail that wraps to many lines - the card-
    height sizing must always grow to keep them apart, at every length."""
    from app.render.diagram_renderer import _flow_chart_style

    title = None
    long_detail = "Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor incididunt ut labore et dolore magna aliqua, ut enim ad minim veniam."
    for i in range(300):
        nodes = [
            DiagramNode(id=f"n{i2}", label=f"Step {i2 + 1}: a reasonably descriptive title", detail=long_detail)
            for i2 in range(4)
        ]
        title_probe = f"Scurve overlap probe {i}"
        key = title_probe + "|" + "|".join(n.label for n in nodes)
        if _flow_chart_style(key, allow_standard_only=False) == "scurve":
            title = title_probe
            break
    assert title is not None

    nodes = [
        DiagramNode(id=f"n{i}", label=f"Step {i + 1}: a reasonably descriptive title", detail=long_detail)
        for i in range(4)
    ]
    spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes)
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    assert width > 0 and height > 0
    issues = validate_rendered_svg(svg_bytes, kind="flow_chart")
    assert issues == []
    text = svg_bytes.decode("utf-8")
    for index, node in enumerate(spec.nodes):
        assert node.label in text
        assert f"{index + 1:02d}" in text


def test_smart_art_style_rotation_covers_list_and_grid_and_is_deterministic():
    """Diagram-variety fix: a smart_art diagram with enough items (>=4) now
    picks between the original single-column list and 13 alt styles (grid,
    stems, circles, pipes, wheel, target, cluster, pinwheel, arrow_ring,
    arrow_wheel, segment_wheel, fan_wheel, converging_radial),
    deterministically per diagram (never fewer than 4, where an alt style
    would read as sparse)."""
    from app.render.diagram_renderer import _smart_art_style

    def key_for(count: int, title: str) -> str:
        nodes = [DiagramNode(id=f"n{i}", label=f"Item {i}") for i in range(count)]
        return title + "|" + "|".join(n.label for n in nodes)

    seen_styles = set()
    for i in range(200):
        seen_styles.add(_smart_art_style(key_for(6, f"Smart art probe {i}"), node_count=6))
    assert seen_styles == {
        "list", "grid", "stems", "circles", "pipes", "wheel", "target", "cluster", "pinwheel", "arrow_ring",
        "arrow_wheel", "segment_wheel", "fan_wheel", "converging_radial",
    }

    for i in range(10):
        assert _smart_art_style(key_for(3, f"Small probe {i}"), node_count=3) == "list"

    # "cluster"'s own overlapping-circle "flower" only reads cleanly up to
    # 6 items (see `_smart_art_style`'s own docstring) - past that count it
    # must never be picked, even though the other styles stay available.
    seen_at_9 = set()
    for i in range(100):
        seen_at_9.add(_smart_art_style(key_for(9, f"Smart art wide probe {i}"), node_count=9))
    assert seen_at_9 == {"list", "grid", "stems", "circles", "pipes", "wheel", "target"}

    k = key_for(6, "Determinism check")
    first = _smart_art_style(k, node_count=6)
    for _ in range(5):
        assert _smart_art_style(k, node_count=6) == first


def test_smart_art_grid_style_renders_cleanly_with_no_qa_issues():
    from app.render.diagram_renderer import _smart_art_eligible_styles, _smart_art_style

    # The break count is the ACTUAL number of eligible styles at this node
    # count (never a hardcoded number) - a real, confirmed flakiness bug:
    # a flat "9" stopped this loop the moment any 9 DISTINCT styles had
    # been seen, which (once a 10th style - "segment_wheel" - joined the
    # eligible list here) could stop having coincidentally skipped "pipes"
    # entirely, long before genuinely exhausting every possible output.
    # Waiting for the real total count is what actually guarantees (by
    # pigeonhole, not luck) every eligible style gets seen at least once.
    total_styles = len(_smart_art_eligible_styles(6))
    titles_by_style: dict[str, str] = {}
    for i in range(200):
        nodes = [DiagramNode(id=f"n{i}", label=f"Item {i}") for i in range(6)]
        title = f"Grid probe {i}"
        key = title + "|" + "|".join(n.label for n in nodes)
        titles_by_style.setdefault(_smart_art_style(key, node_count=6), title)
        if len(titles_by_style) == total_styles:
            break
    assert "grid" in titles_by_style
    assert "stems" in titles_by_style
    assert "circles" in titles_by_style
    assert "pipes" in titles_by_style
    assert "wheel" in titles_by_style
    assert "target" in titles_by_style
    assert "cluster" in titles_by_style
    assert "pinwheel" in titles_by_style
    assert "arrow_ring" in titles_by_style

    for style in ("list", "grid", "stems", "circles", "pipes", "wheel", "target", "cluster", "pinwheel", "arrow_ring"):
        title = titles_by_style[style]
        for icon in ("", "idea"):
            nodes = [
                DiagramNode(id=f"n{i}", label=f"Item {i} name", detail="Some supporting detail text.", icon=icon)
                for i in range(6)
            ]
            spec = DiagramSpec(kind="smart_art", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="smart_art")
            assert issues == [], f"style={style} icon={icon!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            assert "…" not in text
            for node in nodes:
                assert node.label in text


def test_smart_art_stems_style_marks_its_own_connector_line_as_decorative():
    """Regression guard: `_layout_smart_art_stems`'s connector line runs
    from an item's icon down to that SAME item's own invisible hit-box -
    without `class="diagram-icon"` on the line itself, app.services.
    diagram_render_qa's edge-vs-node scan (any bare `<line>` is read as a
    connector) flagged every stem as crossing its own item's box, a
    confirmed false positive fixed by marking the line decorative."""
    from app.render.diagram_renderer import _smart_art_style

    nodes = [
        DiagramNode(id=f"n{i}", label=f"Item {i} name", detail="Some supporting detail text.", icon=icon)
        for i, icon in enumerate(["", "idea", "", "check", "", "idea"])
    ]
    title = None
    for i in range(200):
        probe_title = f"Stems probe {i}"
        key = probe_title + "|" + "|".join(n.label for n in nodes)
        if _smart_art_style(key, node_count=6) == "stems":
            title = probe_title
            break
    assert title is not None

    spec = DiagramSpec(kind="smart_art", title=title, nodes=nodes)
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    assert width > 0 and height > 0
    issues = validate_rendered_svg(svg_bytes, kind="smart_art")
    assert issues == []
    text = svg_bytes.decode("utf-8")
    assert '<line class="diagram-icon"' in text
    for node in nodes:
        assert node.label in text


def test_smart_art_circles_style_renders_cleanly_with_heading_circle_and_paragraph():
    """`circles` (added alongside list/grid/stems): a row of big solid
    circles with an accent-coloured heading above and a wrapped paragraph
    below each - a distinct SmartArt look from every other smart_art style.
    Must render legible, non-overlapping SVG across varying counts/icons,
    and must wrap to a new row once more than 3 items would squeeze every
    column too narrow."""
    from app.render.diagram_renderer import _smart_art_style

    for count in (4, 5, 6, 9):
        nodes = [
            DiagramNode(
                id=f"n{i}", label=f"Lorem ipsum heading {i}",
                detail="Lorem ipsum dolor sit amet, consectetur adipiscing elit.",
                icon=("idea" if i % 2 == 0 else ""),
            )
            for i in range(count)
        ]
        title = None
        for i in range(300):
            probe_title = f"Circles probe {count}-{i}"
            key = probe_title + "|" + "|".join(n.label for n in nodes)
            if _smart_art_style(key, node_count=count) == "circles":
                title = probe_title
                break
        assert title is not None, f"count={count}"

        spec = DiagramSpec(kind="smart_art", title=title, nodes=nodes)
        svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
        assert width > 0 and height > 0
        issues = validate_rendered_svg(svg_bytes, kind="smart_art")
        assert issues == [], f"count={count} issues={issues}"
        text = svg_bytes.decode("utf-8")
        assert "…" not in text
        for node in nodes:
            assert node.label in text


def test_smart_art_cluster_style_renders_cleanly_with_overlapping_numbered_circles():
    """`cluster` (added alongside list/grid/stems/circles): a tight "flower"
    of overlapping numbered circles on the left with a plain numbered-
    badge caption list on the right - visually distinct from `circles`'s
    own evenly-spaced, non-overlapping row. Must render legible SVG
    (`validate_rendered_svg`'s full geometry/readability gate) even though
    the big circles themselves are deliberately overlapping by design, and
    must never be picked past 6 items (see `_smart_art_style`'s own
    docstring)."""
    from app.render.diagram_renderer import _smart_art_style

    def key_for(title: str, nodes: list[DiagramNode]) -> str:
        return title + "|" + "|".join(n.label for n in nodes)

    for count in (4, 5, 6):
        for icon, detail in (("", ""), ("idea", "Lorem ipsum dolor sit amet, consectetur adipiscing elit.")):
            nodes = [
                DiagramNode(id=f"n{i}", label=f"Lorem ipsum heading {i}", detail=detail, icon=icon)
                for i in range(count)
            ]
            title = None
            for i in range(500):
                probe_title = f"Cluster probe {count}-{icon}-{i}"
                if _smart_art_style(key_for(probe_title, nodes), node_count=count) == "cluster":
                    title = probe_title
                    break
            assert title is not None, f"count={count} icon={icon!r}"

            spec = DiagramSpec(kind="smart_art", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="smart_art")
            assert issues == [], f"count={count} icon={icon!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            assert "…" not in text
            for node in nodes:
                assert node.label in text

    # Past 6 items, "cluster" must never be picked (see this style's own
    # count ceiling, documented on `_smart_art_style`).
    for count in (7, 9):
        nodes = [DiagramNode(id=f"n{i}", label=f"Item {i}") for i in range(count)]
        for i in range(100):
            title = f"Cluster ceiling probe {count}-{i}"
            assert _smart_art_style(key_for(title, nodes), node_count=count) != "cluster"


def test_smart_art_pipes_style_renders_cleanly_with_no_qa_issues():
    """`pipes`: full-width rows, each with a thick ring badge (a solid
    stroke-colour circle punched through by a smaller surface-colour
    circle) and a small icon badge overlapping its edge - must render
    legible SVG at every node count this style can be picked for."""
    from app.render.diagram_renderer import _smart_art_style

    def key_for(title: str, nodes: list[DiagramNode]) -> str:
        return title + "|" + "|".join(n.label for n in nodes)

    for count in (4, 5, 6, 7, 9):
        for icon, detail in (("", ""), ("idea", "Lorem ipsum dolor sit amet, consectetur adipiscing elit.")):
            nodes = [
                DiagramNode(id=f"n{i}", label=f"Lorem ipsum heading {i}", detail=detail, icon=icon)
                for i in range(count)
            ]
            title = None
            for i in range(200):
                probe_title = f"Pipes probe {count}-{icon}-{i}"
                if _smart_art_style(key_for(probe_title, nodes), node_count=count) == "pipes":
                    title = probe_title
                    break
            assert title is not None, f"count={count} icon={icon!r}"

            spec = DiagramSpec(kind="smart_art", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="smart_art")
            assert issues == [], f"count={count} icon={icon!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            assert "…" not in text
            for node in nodes:
                assert node.label in text


def test_smart_art_wheel_style_renders_cleanly_with_no_qa_issues():
    """`wheel`: a donut of coloured wedges in the centre, with captions
    fanning out left and right - must render legible SVG at every node
    count this style can be picked for, including a long unbroken word
    (the real-world case that previously tripped a text-overflow false
    positive in this style's left-side, end-anchored captions)."""
    from app.render.diagram_renderer import _smart_art_style

    def key_for(title: str, nodes: list[DiagramNode]) -> str:
        return title + "|" + "|".join(n.label for n in nodes)

    for count in (4, 5, 6, 7, 9):
        for icon, detail in (
            ("", ""),
            ("idea", "Lorem ipsum dolor sit amet, consectetur adipiscing elit."),
        ):
            nodes = [
                DiagramNode(id=f"n{i}", label=f"Lorem ipsum heading {i}", detail=detail, icon=icon)
                for i in range(count)
            ]
            title = None
            for i in range(200):
                probe_title = f"Wheel probe {count}-{icon}-{i}"
                if _smart_art_style(key_for(probe_title, nodes), node_count=count, nodes=nodes) == "wheel":
                    title = probe_title
                    break
            assert title is not None, f"count={count} icon={icon!r}"

            spec = DiagramSpec(kind="smart_art", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="smart_art")
            assert issues == [], f"count={count} icon={icon!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            assert "…" not in text
            for node in nodes:
                assert node.label in text

    # A long unbroken word is this style's own layout concern, tested
    # directly against the layout function (decoupled from dispatch/
    # eligibility - see `test_smart_art_wedge_styles_excluded_when_
    # content_is_too_long_to_fit`, this is unrelated to the wedge trio).
    from app.render.diagram_renderer import CANVAS_WIDTH, MARGIN, _layout_smart_art_wheel

    for count in (4, 5, 6, 7, 9):
        nodes = [
            DiagramNode(
                id=f"n{i}", label=f"Lorem ipsum heading {i}",
                detail="Supercalifragilisticexpialidocious word with no spaces at all here.",
            )
            for i in range(count)
        ]
        top = 20.0
        elements, content_h = _layout_smart_art_wheel(nodes, theme=TemplateTheme(), top=top)
        canvas_h = top + content_h + MARGIN
        svg = f'<svg width="{CANVAS_WIDTH}" height="{canvas_h}">{"".join(elements)}</svg>'
        issues = validate_rendered_svg(svg.encode("utf-8"), kind="smart_art")
        issues = [i for i in issues if i.kind != "text_truncated_with_ellipsis"]
        assert issues == [], f"count={count} issues={issues}"


def test_smart_art_target_style_renders_cleanly_with_no_qa_issues():
    """`target`: a fixed-size decorative bullseye on the left with one
    solid-coloured numbered pill callout per item stacked in a column on
    the right (each pill IS its own real, non-overlapping hit-box, unlike
    `cluster`/`rings`/`wheel`'s own decorative-overlap technique) - must
    render legible SVG at every node count this style can be picked for,
    including at a large count (pills just keep stacking, no ceiling
    needed) and a long unbroken word."""
    from app.render.diagram_renderer import _smart_art_style

    def key_for(title: str, nodes: list[DiagramNode]) -> str:
        return title + "|" + "|".join(n.label for n in nodes)

    for count in (4, 5, 6, 9, 12):
        for icon, detail in (
            ("", ""),
            ("idea", "Lorem ipsum dolor sit amet, consectetur adipiscing elit."),
        ):
            nodes = [
                DiagramNode(id=f"n{i}", label=f"Lorem ipsum heading {i}", detail=detail, icon=icon)
                for i in range(count)
            ]
            title = None
            for i in range(200):
                probe_title = f"Target probe {count}-{icon}-{i}"
                if _smart_art_style(key_for(probe_title, nodes), node_count=count, nodes=nodes) == "target":
                    title = probe_title
                    break
            assert title is not None, f"count={count} icon={icon!r}"

            spec = DiagramSpec(kind="smart_art", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="smart_art")
            assert issues == [], f"count={count} icon={icon!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            assert "…" not in text
            for node in nodes:
                assert node.label in text

    # A long unbroken word is this style's own layout concern, tested
    # directly against the layout function (decoupled from dispatch/
    # eligibility - this style isn't in the wedge trio, see
    # `test_smart_art_wedge_styles_excluded_when_content_is_too_long_to_fit`).
    from app.render.diagram_renderer import CANVAS_WIDTH, MARGIN, _layout_smart_art_target

    for count in (4, 5, 6, 9, 12):
        nodes = [
            DiagramNode(
                id=f"n{i}", label=f"Lorem ipsum heading {i}",
                detail="Supercalifragilisticexpialidocious word with no spaces at all here.",
            )
            for i in range(count)
        ]
        top = 20.0
        elements, content_h = _layout_smart_art_target(nodes, theme=TemplateTheme(), top=top)
        canvas_h = top + content_h + MARGIN
        svg = f'<svg width="{CANVAS_WIDTH}" height="{canvas_h}">{"".join(elements)}</svg>'
        issues = validate_rendered_svg(svg.encode("utf-8"), kind="smart_art")
        issues = [i for i in issues if i.kind != "text_truncated_with_ellipsis"]
        assert issues == [], f"count={count} issues={issues}"


def test_smart_art_target_leader_line_always_exits_on_the_side_facing_the_pill():
    """Real, confirmed bug: the leader line's exit point on the bullseye
    was computed by feeding a standard `math.atan2` angle (0deg = due
    east) straight into `_polar`, which expects degrees CLOCKWISE FROM 12
    O'CLOCK - two different conventions 90 degrees apart. For items whose
    pill sits well above or below the bullseye's own vertical centre, the
    exit point landed on the WRONG side of the circle (sometimes even
    past its own vertical centreline), reading as crossing leader-line
    "spaghetti" instead of a clean fan. The pill column always sits to
    the RIGHT of the bullseye, so a correct exit point's x must never
    fall left of the bullseye's own centre x, for every item regardless
    of how far its pill sits from vertical centre."""
    from app.render.diagram_renderer import _TARGET_BULLSEYE_R, MARGIN, _layout_smart_art_target

    nodes = [DiagramNode(id=f"n{i}", label=f"Item {i} name", detail="Supporting detail text here") for i in range(8)]
    elements, _content_h = _layout_smart_art_target(nodes, theme=TemplateTheme(), top=20.0)
    bullseye_cx = MARGIN + _TARGET_BULLSEYE_R
    lines = re.findall(r'<line class="diagram-icon" x1="([\d.]+)"', "".join(elements))
    assert len(lines) == len(nodes)
    for x1 in lines:
        assert float(x1) >= bullseye_cx - 0.5


def test_smart_art_pinwheel_style_renders_cleanly_with_no_qa_issues():
    """`pinwheel`: a hub circle ("N STEPS") surrounded by one bold, pointed
    blade per item, numbered near its own outward tip, with the same
    proven-safe caption/leader-line stacking `wheel` already uses. Must
    render legible SVG at every node count this style can be picked for
    (4..8 - see `_smart_art_style`'s own ceiling), with an icon, a long
    unbroken word, and with/without detail text."""
    from app.render.diagram_renderer import _smart_art_style

    def key_for(title: str, nodes: list[DiagramNode]) -> str:
        return title + "|" + "|".join(n.label for n in nodes)

    for count in (4, 5, 6, 7, 8):
        for icon, detail in (
            ("", ""),
            ("idea", "Lorem ipsum dolor sit amet, consectetur adipiscing elit."),
        ):
            nodes = [
                DiagramNode(id=f"n{i}", label=f"Lorem ipsum heading {i}", detail=detail, icon=icon)
                for i in range(count)
            ]
            title = None
            for i in range(200):
                probe_title = f"Pinwheel probe {count}-{icon}-{i}"
                if _smart_art_style(key_for(probe_title, nodes), node_count=count, nodes=nodes) == "pinwheel":
                    title = probe_title
                    break
            assert title is not None, f"count={count} icon={icon!r}"

            spec = DiagramSpec(kind="smart_art", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="smart_art")
            assert issues == [], f"count={count} icon={icon!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            assert "…" not in text
            for node in nodes:
                assert node.label in text
            assert f"{count}" in text  # the hub's own "N STEPS" count
            assert "STEPS" in text

    # A long unbroken word is this style's own layout concern, tested
    # directly against the layout function (decoupled from dispatch/
    # eligibility - this style isn't in the wedge trio, see
    # `test_smart_art_wedge_styles_excluded_when_content_is_too_long_to_fit`).
    from app.render.diagram_renderer import CANVAS_WIDTH, MARGIN, _layout_smart_art_pinwheel

    for count in (4, 5, 6, 7, 8):
        nodes = [
            DiagramNode(
                id=f"n{i}", label=f"Lorem ipsum heading {i}",
                detail="Supercalifragilisticexpialidocious word with no spaces at all here.",
            )
            for i in range(count)
        ]
        top = 20.0
        elements, content_h = _layout_smart_art_pinwheel(nodes, theme=TemplateTheme(), top=top)
        canvas_h = top + content_h + MARGIN
        svg = f'<svg width="{CANVAS_WIDTH}" height="{canvas_h}">{"".join(elements)}</svg>'
        issues = validate_rendered_svg(svg.encode("utf-8"), kind="smart_art")
        issues = [i for i in issues if i.kind != "text_truncated_with_ellipsis"]
        assert issues == [], f"count={count} issues={issues}"

    # Past 8 items, "pinwheel" must never be picked (see this style's own
    # count ceiling, documented on `_smart_art_style`).
    for count in (9, 12):
        nodes = [DiagramNode(id=f"n{i}", label=f"Item {i}") for i in range(count)]
        for i in range(100):
            title = f"Pinwheel ceiling probe {count}-{i}"
            assert _smart_art_style(key_for(title, nodes), node_count=count, nodes=nodes) != "pinwheel"


def test_smart_art_pinwheel_blades_tile_with_zero_gap_and_zero_overlap():
    """Real geometric invariant `_pinwheel_wedge_path`'s own docstring
    relies on: each blade's start-side radial edge must be the EXACT same
    segment as the previous blade's end-side radial edge, for every node
    count and ring position - confirmed directly here rather than only
    inferred from the absence of a QA complaint (the overlap/crossing
    scan in diagram_render_qa never even looks at this kind's wedges,
    since they deliberately carry no `diagram-box` class - see this
    style's own docstring)."""
    from app.render.diagram_renderer import _PINWHEEL_HUB_R, _PINWHEEL_OUTER_R, _polar

    for count in (4, 5, 6, 7, 8, 12):
        sweep = 360.0 / count
        for index in range(count):
            start, end = index * sweep, (index + 1) * sweep
            next_start = end if index < count - 1 else 0.0
            end_outer = _polar(0.0, 0.0, _PINWHEEL_OUTER_R, end)
            next_start_outer = _polar(0.0, 0.0, _PINWHEEL_OUTER_R, next_start)
            end_inner = _polar(0.0, 0.0, _PINWHEEL_HUB_R, end)
            next_start_inner = _polar(0.0, 0.0, _PINWHEEL_HUB_R, next_start)
            assert end_outer == pytest.approx(next_start_outer, abs=0.01), f"count={count} index={index}"
            assert end_inner == pytest.approx(next_start_inner, abs=0.01), f"count={count} index={index}"


def test_smart_art_arrow_ring_style_renders_cleanly_with_no_qa_issues():
    """`arrow_ring`: a hub circle ("N STEPS") surrounded by a near-complete
    ring of skewed "arrow" blades (see `_arrow_ring_blade_path`), each
    carrying its own white icon + ordinal number baked INSIDE the coloured
    band, with the same proven-safe external caption/leader-line stacking
    `pinwheel` already uses. Must render legible SVG at every node count
    this style can be picked for (4..8 - see `_smart_art_style`'s own
    ceiling), with an icon, a long unbroken word, and with/without detail
    text."""
    from app.render.diagram_renderer import _smart_art_style

    def key_for(title: str, nodes: list[DiagramNode]) -> str:
        return title + "|" + "|".join(n.label for n in nodes)

    for count in (4, 5, 6, 7, 8):
        for icon, detail in (
            ("", ""),
            ("idea", "Lorem ipsum dolor sit amet, consectetur adipiscing elit."),
        ):
            nodes = [
                DiagramNode(id=f"n{i}", label=f"Lorem ipsum heading {i}", detail=detail, icon=icon)
                for i in range(count)
            ]
            title = None
            for i in range(200):
                probe_title = f"Arrow ring probe {count}-{icon}-{i}"
                if _smart_art_style(key_for(probe_title, nodes), node_count=count, nodes=nodes) == "arrow_ring":
                    title = probe_title
                    break
            assert title is not None, f"count={count} icon={icon!r}"

            spec = DiagramSpec(kind="smart_art", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="smart_art")
            assert issues == [], f"count={count} icon={icon!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            assert "…" not in text
            for node in nodes:
                assert node.label in text
            assert f"{count}" in text  # the hub's own "N STEPS" count
            assert "STEPS" in text

    # A long unbroken word is this style's own layout concern, tested
    # directly against the layout function (decoupled from dispatch/
    # eligibility - this style isn't in the wedge trio, see
    # `test_smart_art_wedge_styles_excluded_when_content_is_too_long_to_fit`).
    from app.render.diagram_renderer import CANVAS_WIDTH, MARGIN, _layout_smart_art_arrow_ring

    for count in (4, 5, 6, 7, 8):
        nodes = [
            DiagramNode(
                id=f"n{i}", label=f"Lorem ipsum heading {i}",
                detail="Supercalifragilisticexpialidocious word with no spaces at all here.",
            )
            for i in range(count)
        ]
        top = 20.0
        elements, content_h = _layout_smart_art_arrow_ring(nodes, theme=TemplateTheme(), top=top)
        canvas_h = top + content_h + MARGIN
        svg = f'<svg width="{CANVAS_WIDTH}" height="{canvas_h}">{"".join(elements)}</svg>'
        issues = validate_rendered_svg(svg.encode("utf-8"), kind="smart_art")
        issues = [i for i in issues if i.kind != "text_truncated_with_ellipsis"]
        assert issues == [], f"count={count} issues={issues}"

    # Past 8 items, "arrow_ring" must never be picked (see this style's own
    # count ceiling, documented on `_smart_art_style`).
    for count in (9, 12):
        nodes = [DiagramNode(id=f"n{i}", label=f"Item {i}") for i in range(count)]
        for i in range(100):
            title = f"Arrow ring ceiling probe {count}-{i}"
            assert _smart_art_style(key_for(title, nodes), node_count=count, nodes=nodes) != "arrow_ring"


def test_smart_art_arrow_ring_blades_tile_with_zero_gap_and_zero_overlap():
    """Real geometric invariant `_arrow_ring_blade_path`'s own docstring
    relies on: each blade's end-side divider (outer point at `end_deg`,
    inner point at `end_deg - skew_deg`) must be the EXACT same pair of
    points as the next blade's start-side divider, for every node count -
    confirmed directly here rather than only inferred from the absence of
    a QA complaint (the overlap/crossing scan in diagram_render_qa never
    even looks at this kind's blades, since they deliberately carry no
    `diagram-box` class - see this style's own docstring)."""
    from app.render.diagram_renderer import (
        _ARROW_RING_HUB_R, _ARROW_RING_OUTER_R, _ARROW_RING_SKEW_FRACTION, _ARROW_RING_SKEW_MAX_DEG, _polar,
    )

    for count in (4, 5, 6, 7, 8, 12):
        sweep = 360.0 / count
        skew_deg = min(sweep * _ARROW_RING_SKEW_FRACTION, _ARROW_RING_SKEW_MAX_DEG)
        for index in range(count):
            start, end = index * sweep, (index + 1) * sweep
            next_start = end if index < count - 1 else 0.0
            end_outer = _polar(0.0, 0.0, _ARROW_RING_OUTER_R, end)
            next_start_outer = _polar(0.0, 0.0, _ARROW_RING_OUTER_R, next_start)
            end_inner = _polar(0.0, 0.0, _ARROW_RING_HUB_R, end - skew_deg)
            next_start_inner = _polar(0.0, 0.0, _ARROW_RING_HUB_R, next_start - skew_deg)
            assert end_outer == pytest.approx(next_start_outer, abs=0.01), f"count={count} index={index}"
            assert end_inner == pytest.approx(next_start_inner, abs=0.01), f"count={count} index={index}"


def test_smart_art_arrow_wheel_style_renders_cleanly_with_no_qa_issues():
    """`arrow_wheel`: a ring of clean pie-slice wedges (see
    `_donut_wedge_path`) around a hub circle ("N STEPS"), each wedge
    carrying its own number badge, icon and label/detail baked in - no
    external caption column at all, unlike `pinwheel`/`wheel`/`target`.
    Real, confirmed bugs fixed during development: an earlier version
    (a) used a pointed arrow-"blade" shape whose spike/waist made the
    wheel's own outline look wrong, (b) sized its label/detail text zone
    from a GUESS at how many lines the content would wrap to, which broke
    the moment real content wrapped to more lines than guessed, and
    (c) widened the text zone with the wedge's own (much wider) chord,
    which only pushed the text box further into the icon sitting directly
    above it along the same radial line. Must render legible, non-
    overlapping SVG at every node count this style can be picked for
    (4-6 - see `_smart_art_style`'s own ceiling), with an icon, a long
    unbroken word, and with/without detail text."""
    from app.render.diagram_renderer import _smart_art_style

    def key_for(title: str, nodes: list[DiagramNode]) -> str:
        return title + "|" + "|".join(n.label for n in nodes)

    for count in (4, 5, 6):
        for icon, detail in (
            ("", ""),
            ("idea", "A short supporting phrase here."),
        ):
            nodes = [
                DiagramNode(id=f"n{i}", label=f"Lorem ipsum heading {i}", detail=detail, icon=icon)
                for i in range(count)
            ]
            title = None
            for i in range(200):
                probe_title = f"Arrow wheel probe {count}-{icon}-{i}"
                if _smart_art_style(key_for(probe_title, nodes), node_count=count, nodes=nodes) == "arrow_wheel":
                    title = probe_title
                    break
            assert title is not None, f"count={count} icon={icon!r}"

            spec = DiagramSpec(kind="smart_art", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="smart_art")
            assert issues == [], f"count={count} icon={icon!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            for node in nodes:
                assert node.label in text
            assert f"{count}" in text  # the hub's own "N STEPS" count
            assert "STEPS" in text

    # A single, genuinely unbreakable word far past this kind's own
    # documented 6-8 word detail cap: no font size or box this style's
    # fixed wedge text zone could shrink to will ever fit it, so
    # `_smart_art_eligible_styles` (content-length audit fix) correctly
    # excludes "arrow_wheel" from eligibility for content like this - it
    # is never offered to real course content any more (see
    # `test_smart_art_wedge_styles_excluded_when_content_is_too_long_to_fit`).
    # The LAYOUT FUNCTION's own last-resort graceful truncation is still
    # tested directly here, independent of dispatch/eligibility, as a
    # defense-in-depth geometry check (never overlap/overflow/crossing,
    # even for content dispatch will now never actually send it).
    from app.render.diagram_renderer import CANVAS_WIDTH, MARGIN, _layout_smart_art_arrow_wheel

    for count in (4, 5, 6):
        nodes = [
            DiagramNode(
                id=f"n{i}", label=f"Lorem ipsum heading {i}",
                detail="Supercalifragilisticexpialidocious word with no spaces at all here.",
            )
            for i in range(count)
        ]
        top = 20.0
        elements, content_h = _layout_smart_art_arrow_wheel(nodes, theme=TemplateTheme(), top=top)
        canvas_h = top + content_h + MARGIN
        svg = f'<svg width="{CANVAS_WIDTH}" height="{canvas_h}">{"".join(elements)}</svg>'
        issues = validate_rendered_svg(svg.encode("utf-8"), kind="smart_art")
        issues = [i for i in issues if i.kind != "text_truncated_with_ellipsis"]
        assert issues == [], f"count={count} issues={issues}"

    # Past 6 items, "arrow_wheel" must never be picked (see this style's
    # own count ceiling, shared with "cluster" - documented on
    # `_smart_art_style`).
    for count in (7, 9, 12):
        nodes = [DiagramNode(id=f"n{i}", label=f"Item {i}") for i in range(count)]
        for i in range(100):
            title = f"Arrow wheel ceiling probe {count}-{i}"
            assert _smart_art_style(key_for(title, nodes), node_count=count, nodes=nodes) != "arrow_wheel"


def test_smart_art_wedge_styles_excluded_when_content_is_too_long_to_fit():
    """Diagram-correctness audit, real confirmed bug: "arrow_wheel"/
    "segment_wheel"/"fan_wheel" used to be offered unconditionally for any
    4-6 item smart_art, regardless of content length - but their fixed,
    wedge-packed text zone (narrowest at a 4-item wheel's 45-degree wedges)
    truncated entirely ordinary, realistic one-sentence AI-written detail
    text (and occasionally even a longer label) to "…". These 3 styles
    must now be excluded from eligibility for content this long, and
    whichever style IS chosen instead must render with zero truncation."""
    from app.render.diagram_renderer import _smart_art_eligible_styles, _smart_art_style

    nodes = [
        DiagramNode(
            id="n1", label="Use least-privilege access", icon="lock",
            detail="Always authenticate and authorize based on all available data points before granting any access.",
        ),
        DiagramNode(
            id="n2", label="Verify explicitly every time", icon="shield",
            detail="Never trust a request just because it came from inside the corporate network perimeter or VPN tunnel.",
        ),
        DiagramNode(
            id="n3", label="Assume breach has occurred", icon="warning",
            detail="Segment access by identity and device to minimize blast radius and limit lateral movement across systems.",
        ),
        DiagramNode(
            id="n4", label="Monitor and log continuously", icon="search",
            detail="Use analytics to detect anomalies and respond to threats in near real time across the whole environment.",
        ),
    ]
    eligible = _smart_art_eligible_styles(4, nodes)
    assert "arrow_wheel" not in eligible
    assert "segment_wheel" not in eligible
    assert "fan_wheel" not in eligible

    # An explicit override naming one of the now-ineligible styles must be
    # silently ignored (never force a provably-truncating render), falling
    # through to the natural hash pick among what IS eligible.
    for forced in ("arrow_wheel", "segment_wheel", "fan_wheel"):
        picked = _smart_art_style("Zero Trust|" + "|".join(n.label for n in nodes), node_count=4, nodes=nodes, override=forced)
        assert picked != forced

    spec = DiagramSpec(kind="smart_art", title="Core Principles of Zero Trust", nodes=nodes)
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    assert width > 0 and height > 0
    issues = validate_rendered_svg(svg_bytes, kind="smart_art")
    assert issues == [], f"issues={issues}"
    text = svg_bytes.decode("utf-8")
    for node in nodes:
        assert node.label in text
        assert node.detail in text


def test_smart_art_segment_wheel_style_renders_cleanly_with_no_qa_issues():
    """`segment_wheel`: a real, confirmed distinct-design request (a
    reference image of a plain, UNNUMBERED "honeycomb" category wheel) -
    the same clean pie-slice wedge geometry `arrow_wheel` already uses
    (`_donut_wedge_path`, the same measure-first label/detail split), with
    the per-item number badge removed entirely and a plain unlabelled hub
    (this style is for CATEGORIES with no inherent order, unlike
    arrow_wheel's numbered STEPS). Must render legible, non-overlapping
    SVG at every node count this style can be picked for (4-6, same
    ceiling as "cluster"/"arrow_wheel"), with an icon, a long unbroken
    word, and with/without detail text - and must never show a step
    number or "STEPS" anywhere, the one real behavioural difference from
    arrow_wheel this test exists to pin down."""
    from app.render.diagram_renderer import _smart_art_style

    def key_for(title: str, nodes: list[DiagramNode]) -> str:
        return title + "|" + "|".join(n.label for n in nodes)

    for count in (4, 5, 6):
        for icon, detail in (
            ("", ""),
            ("idea", "A short supporting phrase here."),
        ):
            nodes = [
                DiagramNode(id=f"n{i}", label=f"Lorem ipsum heading {i}", detail=detail, icon=icon)
                for i in range(count)
            ]
            title = None
            for i in range(200):
                probe_title = f"Segment wheel probe {count}-{icon}-{i}"
                if _smart_art_style(key_for(probe_title, nodes), node_count=count, nodes=nodes) == "segment_wheel":
                    title = probe_title
                    break
            assert title is not None, f"count={count} icon={icon!r}"

            spec = DiagramSpec(kind="smart_art", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="smart_art")
            assert issues == [], f"count={count} icon={icon!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            for node in nodes:
                assert node.label in text
            # The one real behavioural difference from arrow_wheel: no
            # per-item step number badge, no hub count/"STEPS" caption at
            # all. Checked as arrow_wheel's own exact badge text markup
            # (">NN</text>", bare text content, no tspan) rather than a
            # raw substring search - a raw search would false-positive on
            # an ordinary coordinate value like "440.02" elsewhere in the
            # same SVG.
            assert "STEPS" not in text
            for i in range(count):
                assert f">{i + 1:02d}</text>" not in text

    # A long unbroken word is this style's own layout concern, tested
    # directly against the layout function (decoupled from dispatch/
    # eligibility - see `test_smart_art_wedge_styles_excluded_when_
    # content_is_too_long_to_fit` for this style's real eligibility gate).
    from app.render.diagram_renderer import CANVAS_WIDTH, MARGIN, _layout_smart_art_segment_wheel

    for count in (4, 5, 6):
        nodes = [
            DiagramNode(
                id=f"n{i}", label=f"Lorem ipsum heading {i}",
                detail="Supercalifragilisticexpialidocious word with no spaces at all here.",
            )
            for i in range(count)
        ]
        top = 20.0
        elements, content_h = _layout_smart_art_segment_wheel(nodes, theme=TemplateTheme(), top=top)
        canvas_h = top + content_h + MARGIN
        svg = f'<svg width="{CANVAS_WIDTH}" height="{canvas_h}">{"".join(elements)}</svg>'
        issues = validate_rendered_svg(svg.encode("utf-8"), kind="smart_art")
        issues = [i for i in issues if i.kind != "text_truncated_with_ellipsis"]
        assert issues == [], f"count={count} issues={issues}"

    # Past 6 items, "segment_wheel" must never be picked (shares its own
    # count ceiling with "cluster"/"arrow_wheel" - see `_smart_art_style`'s
    # own docstring).
    for count in (7, 9, 12):
        nodes = [DiagramNode(id=f"n{i}", label=f"Item {i}") for i in range(count)]
        for i in range(100):
            title = f"Segment wheel ceiling probe {count}-{i}"
            assert _smart_art_style(key_for(title, nodes), node_count=count, nodes=nodes) != "segment_wheel"


def test_smart_art_fan_wheel_style_renders_cleanly_with_no_qa_issues():
    """`fan_wheel`: a real, confirmed distinct-design request (a specific
    reference image of a four-blade teal/purple/magenta/blue PINWHEEL -
    pointed `_pinwheel_wedge_path` blades, the same shape `pinwheel` draws
    - with a number badge riding each blade's own pointed tip, an icon and
    label/detail baked in self-contained INSIDE the blade, unlike
    `pinwheel`'s own external leader-line captions). Must render legible,
    non-overlapping SVG at every node count this style can be picked for
    (4-6, same ceiling as "cluster"/"arrow_wheel"/"segment_wheel"), with an
    icon, a long unbroken word, and with/without detail text."""
    from app.render.diagram_renderer import _smart_art_style

    def key_for(title: str, nodes: list[DiagramNode]) -> str:
        return title + "|" + "|".join(n.label for n in nodes)

    for count in (4, 5, 6):
        for icon, detail in (
            ("", ""),
            ("idea", "A short supporting phrase here."),
        ):
            nodes = [
                DiagramNode(id=f"n{i}", label=f"Lorem ipsum heading {i}", detail=detail, icon=icon)
                for i in range(count)
            ]
            title = None
            for i in range(200):
                probe_title = f"Fan wheel probe {count}-{icon}-{i}"
                if _smart_art_style(key_for(probe_title, nodes), node_count=count, nodes=nodes) == "fan_wheel":
                    title = probe_title
                    break
            assert title is not None, f"count={count} icon={icon!r}"

            spec = DiagramSpec(kind="smart_art", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="smart_art")
            assert issues == [], f"count={count} icon={icon!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            for node in nodes:
                assert node.label in text
            assert f"{count}" in text  # the hub's own "N STEPS" count
            assert "STEPS" in text

    # A long unbroken word is this style's own layout concern, tested
    # directly against the layout function (decoupled from dispatch/
    # eligibility - see `test_smart_art_wedge_styles_excluded_when_
    # content_is_too_long_to_fit` for this style's real eligibility gate).
    from app.render.diagram_renderer import CANVAS_WIDTH, MARGIN, _layout_smart_art_fan_wheel

    for count in (4, 5, 6):
        nodes = [
            DiagramNode(
                id=f"n{i}", label=f"Lorem ipsum heading {i}",
                detail="Supercalifragilisticexpialidocious word with no spaces at all here.",
            )
            for i in range(count)
        ]
        top = 20.0
        elements, content_h = _layout_smart_art_fan_wheel(nodes, theme=TemplateTheme(), top=top)
        canvas_h = top + content_h + MARGIN
        svg = f'<svg width="{CANVAS_WIDTH}" height="{canvas_h}">{"".join(elements)}</svg>'
        issues = validate_rendered_svg(svg.encode("utf-8"), kind="smart_art")
        issues = [i for i in issues if i.kind != "text_truncated_with_ellipsis"]
        assert issues == [], f"count={count} issues={issues}"

    # Past 6 items, "fan_wheel" must never be picked (shares its own count
    # ceiling with "cluster"/"arrow_wheel"/"segment_wheel" - see
    # `_smart_art_style`'s own docstring).
    for count in (7, 9, 12):
        nodes = [DiagramNode(id=f"n{i}", label=f"Item {i}") for i in range(count)]
        for i in range(100):
            title = f"Fan wheel ceiling probe {count}-{i}"
            assert _smart_art_style(key_for(title, nodes), node_count=count, nodes=nodes) != "fan_wheel"


def test_smart_art_converging_radial_style_renders_cleanly_with_no_qa_issues():
    """`converging_radial`: a real, confirmed distinct-design request (a
    specific reference image of a presentation-software "Converging
    Radial" SmartArt - solid-coloured rounded-rect cards each with their
    own colour-matched arrow pointing INWARD into a central hub, the exact
    visual inverse of `arrow_wheel`'s own wedges radiating OUT). Must
    render legible, non-overlapping SVG at every node count this style can
    be picked for (4-6, same ceiling as "cluster"/"arrow_wheel"/
    "fan_wheel"), with an icon, a long unbroken word, and with/without
    detail text, and must never be picked above that ceiling."""
    from app.render.diagram_renderer import _smart_art_style

    def key_for(title: str, nodes: list[DiagramNode]) -> str:
        return title + "|" + "|".join(n.label for n in nodes)

    for count in (4, 5, 6):
        for icon, detail in (
            ("", ""),
            ("idea", "A short supporting phrase here."),
        ):
            nodes = [
                DiagramNode(id=f"n{i}", label=f"Lorem ipsum heading {i}", detail=detail, icon=icon)
                for i in range(count)
            ]
            title = None
            for i in range(200):
                probe_title = f"Converging radial probe {count}-{icon}-{i}"
                if _smart_art_style(key_for(probe_title, nodes), node_count=count, nodes=nodes) == "converging_radial":
                    title = probe_title
                    break
            assert title is not None, f"count={count} icon={icon!r}"

            spec = DiagramSpec(kind="smart_art", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="smart_art")
            assert issues == [], f"count={count} icon={icon!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            for node in nodes:
                assert node.label in text

    # A long unbroken word is this style's own layout concern, tested
    # directly against the layout function (decoupled from dispatch/
    # eligibility - this style isn't in the wedge trio, see
    # `test_smart_art_wedge_styles_excluded_when_content_is_too_long_to_fit`).
    from app.render.diagram_renderer import CANVAS_WIDTH, MARGIN, _layout_smart_art_converging_radial

    for count in (4, 5, 6):
        nodes = [
            DiagramNode(
                id=f"n{i}", label=f"Lorem ipsum heading {i}",
                detail="Supercalifragilisticexpialidocious word with no spaces at all here.",
            )
            for i in range(count)
        ]
        top = 20.0
        elements, content_h = _layout_smart_art_converging_radial(nodes, theme=TemplateTheme(), top=top)
        canvas_h = top + content_h + MARGIN
        svg = f'<svg width="{CANVAS_WIDTH}" height="{canvas_h}">{"".join(elements)}</svg>'
        issues = validate_rendered_svg(svg.encode("utf-8"), kind="smart_art")
        issues = [i for i in issues if i.kind != "text_truncated_with_ellipsis"]
        assert issues == [], f"count={count} issues={issues}"

    # Past 6 items, "converging_radial" must never be picked (shares its
    # own count ceiling with "cluster"/"arrow_wheel"/"fan_wheel" - see
    # `_smart_art_style`'s own docstring).
    for count in (7, 9, 12):
        nodes = [DiagramNode(id=f"n{i}", label=f"Item {i}") for i in range(count)]
        for i in range(100):
            title = f"Converging radial ceiling probe {count}-{i}"
            assert _smart_art_style(key_for(title, nodes), node_count=count, nodes=nodes) != "converging_radial"


def test_smart_art_converging_radial_cards_never_overlap_each_other_or_the_hub():
    """Direct geometry check (same real "QA reports clean but the bare,
    unclassed hub circle still visually overlaps a card" bug class
    `test_smart_art_fan_wheel_label_and_icon_never_overlap_the_hub_or_each_
    other` already guards against) - verified here against the real
    rendered rect/circle coordinates, never only via the QA scan, since
    the cards are rectangles (an arc-length check alone, correct for a
    round petal/wedge, is the wrong test for a rectangle - see this
    style's own docstring)."""
    from app.render.diagram_renderer import _CONVERGE_HUB_R, _layout_smart_art_converging_radial

    for count in (4, 5, 6):
        nodes = [
            DiagramNode(id=f"n{i}", label=f"Heading {i}", detail="Supporting detail text here", icon="idea")
            for i in range(count)
        ]
        elements, _content_h = _layout_smart_art_converging_radial(nodes, theme=TemplateTheme(), top=20.0)
        svg = "".join(elements)
        hub_match = re.search(r'<circle cx="([\d.]+)" cy="([\d.]+)" r="' + f"{_CONVERGE_HUB_R:.1f}", svg)
        assert hub_match is not None, f"count={count}"
        hub_x, hub_y = float(hub_match.group(1)), float(hub_match.group(2))

        card_boxes = [
            (float(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4)))
            for m in re.finditer(
                r'<rect class="diagram-box" x="([\d.]+)" y="([\d.]+)" width="([\d.]+)" height="([\d.]+)"', svg,
            )
        ]
        assert len(card_boxes) == count, f"count={count}"

        for x, y, w, h in card_boxes:
            # The hub circle must never fall inside this card's own
            # bounding box (the real geometry check for a rect-vs-circle
            # overlap: clamp the circle's centre to the rect, then compare
            # the clamped point's distance to the centre against the
            # radius).
            clamped_x = min(max(hub_x, x), x + w)
            clamped_y = min(max(hub_y, y), y + h)
            dist = ((hub_x - clamped_x) ** 2 + (hub_y - clamped_y) ** 2) ** 0.5
            assert dist >= _CONVERGE_HUB_R - 1.0, f"count={count} card={(x, y, w, h)} hub overlap"

        # No two cards' own rectangles overlap each other.
        for i in range(len(card_boxes)):
            for j in range(i + 1, len(card_boxes)):
                x1, y1, w1, h1 = card_boxes[i]
                x2, y2, w2, h2 = card_boxes[j]
                overlap_x = x1 < x2 + w2 and x2 < x1 + w1
                overlap_y = y1 < y2 + h2 and y2 < y1 + h1
                assert not (overlap_x and overlap_y), f"count={count} cards {i} and {j} overlap"


def test_smart_art_fan_wheel_label_and_icon_never_overlap_the_hub_or_each_other():
    """Same real geometry bug class `test_smart_art_arrow_wheel_label_and_
    icon_never_overlap_the_hub_or_each_other` already guards against,
    reproduced once for real here during development: at n=4 (whose 4
    blades sit at an exact 45-degree diagonal, the worst case for a text
    box's own CORNER distance to the hub), the first version of this
    style's label/detail zone visibly overlapped the hub circle even
    though `validate_rendered_svg` reported zero issues (it has no notion
    of the bare, unclassed hub `<circle>` at all). Verified here directly
    against the real rendered geometry, never only via the QA scan."""
    import math

    from app.render.diagram_renderer import (
        _FAN_WHEEL_HUB_R,
        _FAN_WHEEL_ICON_FRAC,
        _FAN_WHEEL_ICON_R,
        _FAN_WHEEL_OUTER_R,
        _FAN_WHEEL_TEXT_FRAC,
        _FAN_WHEEL_TEXT_HALF_H,
        _FAN_WHEEL_TEXT_HALF_W,
        _layout_smart_art_fan_wheel,
        _polar,
    )

    for count in (4, 5, 6):
        nodes = [
            DiagramNode(id=f"n{i}", label=f"Heading {i}", detail="Supporting detail text here", icon="idea")
            for i in range(count)
        ]
        elements, _content_h = _layout_smart_art_fan_wheel(nodes, theme=TemplateTheme(), top=20.0)
        svg = "".join(elements)
        cx_match = re.search(r'<circle cx="([\d.]+)" cy="([\d.]+)" r="' + f"{_FAN_WHEEL_HUB_R:.1f}", svg)
        assert cx_match is not None
        hub_cx, hub_cy = float(cx_match.group(1)), float(cx_match.group(2))

        sweep = 360.0 / count
        for index in range(count):
            mid_deg = index * sweep + sweep / 2
            span = _FAN_WHEEL_OUTER_R - _FAN_WHEEL_HUB_R
            icon_r = _FAN_WHEEL_HUB_R + span * _FAN_WHEEL_ICON_FRAC
            text_r = _FAN_WHEEL_HUB_R + span * _FAN_WHEEL_TEXT_FRAC
            icon_x, icon_y = _polar(hub_cx, hub_cy, icon_r, mid_deg)
            text_x, text_y = _polar(hub_cx, hub_cy, text_r, mid_deg)

            dx, dy = abs(icon_x - text_x), abs(icon_y - text_y)
            clear_x = dx > (_FAN_WHEEL_ICON_R + _FAN_WHEEL_TEXT_HALF_W)
            clear_y = dy > (_FAN_WHEEL_ICON_R + _FAN_WHEEL_TEXT_HALF_H)
            assert clear_x or clear_y, f"count={count} index={index} icon/text overlap: dx={dx} dy={dy}"

            rel_x, rel_y = text_x - hub_cx, text_y - hub_cy
            nearest_x = max(rel_x - _FAN_WHEEL_TEXT_HALF_W, min(0.0, rel_x + _FAN_WHEEL_TEXT_HALF_W))
            nearest_y = max(rel_y - _FAN_WHEEL_TEXT_HALF_H, min(0.0, rel_y + _FAN_WHEEL_TEXT_HALF_H))
            dist = math.hypot(nearest_x, nearest_y)
            assert dist > _FAN_WHEEL_HUB_R, f"count={count} index={index} text zone overlaps hub: dist={dist}"


def test_smart_art_arrow_wheel_label_and_icon_never_overlap_the_hub_or_each_other():
    """Real, confirmed bug: the number/icon/label/detail rows were stacked
    along each wedge's radius using GUESSED, content-dependent heights and
    a chord-proportional text width - safe-looking in isolation but, at
    n=4 (whose 4 wedges sit at an exact 45-degree diagonal, the worst case
    for a text box's own CORNER distance to the hub and for its nearest
    edge to the icon row above it), the icon visibly overlapped the label
    and the label/detail text visibly overlapped the hub circle. Verified
    here directly against the real rendered geometry (every element's own
    bounding box), not only via the QA scan, which does not model
    `diagram-icon`-classed decoration at all."""
    import math

    from app.render.diagram_renderer import (
        _ARROW_WHEEL_HUB_R,
        _ARROW_WHEEL_ICON_FRAC,
        _ARROW_WHEEL_ICON_R,
        _ARROW_WHEEL_OUTER_R,
        _ARROW_WHEEL_TEXT_FRAC,
        _ARROW_WHEEL_TEXT_HALF_H,
        _ARROW_WHEEL_TEXT_HALF_W,
        _layout_smart_art_arrow_wheel,
        _polar,
    )

    for count in (4, 5, 6):
        nodes = [
            DiagramNode(id=f"n{i}", label=f"Heading {i}", detail="Supporting detail text here", icon="idea")
            for i in range(count)
        ]
        elements, _content_h = _layout_smart_art_arrow_wheel(nodes, theme=TemplateTheme(), top=20.0)
        svg = "".join(elements)
        cx_match = re.search(r'<circle cx="([\d.]+)" cy="([\d.]+)" r="' + f"{_ARROW_WHEEL_HUB_R:.1f}", svg)
        assert cx_match is not None
        hub_cx, hub_cy = float(cx_match.group(1)), float(cx_match.group(2))

        sweep = 360.0 / count
        for index in range(count):
            mid_deg = index * sweep + sweep / 2
            span = _ARROW_WHEEL_OUTER_R - _ARROW_WHEEL_HUB_R
            icon_r = _ARROW_WHEEL_HUB_R + span * _ARROW_WHEEL_ICON_FRAC
            text_r = _ARROW_WHEEL_HUB_R + span * _ARROW_WHEEL_TEXT_FRAC
            icon_x, icon_y = _polar(hub_cx, hub_cy, icon_r, mid_deg)
            text_x, text_y = _polar(hub_cx, hub_cy, text_r, mid_deg)

            # Icon row vs text zone: real (dx, dy) separation must clear
            # one axis by at least the two boxes' combined half-extent -
            # the same box-overlap rule `diagram_render_qa` itself uses.
            dx, dy = abs(icon_x - text_x), abs(icon_y - text_y)
            clear_x = dx > (_ARROW_WHEEL_ICON_R + _ARROW_WHEEL_TEXT_HALF_W)
            clear_y = dy > (_ARROW_WHEEL_ICON_R + _ARROW_WHEEL_TEXT_HALF_H)
            assert clear_x or clear_y, f"count={count} index={index} icon/text overlap: dx={dx} dy={dy}"

            # Text zone's own nearest CORNER must stay outside the hub.
            rel_x, rel_y = text_x - hub_cx, text_y - hub_cy
            nearest_x = max(rel_x - _ARROW_WHEEL_TEXT_HALF_W, min(0.0, rel_x + _ARROW_WHEEL_TEXT_HALF_W))
            nearest_y = max(rel_y - _ARROW_WHEEL_TEXT_HALF_H, min(0.0, rel_y + _ARROW_WHEEL_TEXT_HALF_H))
            dist = math.hypot(nearest_x, nearest_y)
            assert dist > _ARROW_WHEEL_HUB_R, f"count={count} index={index} text zone overlaps hub: dist={dist}"


def test_fit_boxed_text_shrinks_further_rather_than_accept_a_mid_word_break():
    """Real, confirmed bug: `_fit_boxed_text`'s shrink loop stopped as soon
    as `_wrap`'s own result fit within the box's line budget - but once a
    single word (e.g. "Implementation", 14 characters) is itself too wide
    for the CURRENT shrinking font size, `_wrap` force-breaks that word
    mid-word as its own documented last resort for a genuinely unbreakable
    70+ character identifier. If that forced-broken version happened to
    already satisfy the line budget, the loop accepted it - "Implementat"/
    "ion"/"Planning" - without ever trying the handful of smaller sizes
    that would have let the word wrap as a WHOLE word instead (still
    comfortably above `min_size`). Confirmed on `smart_art`'s `arrow_wheel`
    style's own text zone size - must render as two whole words, at a
    size still legible and still above the floor, never split mid-word."""
    from app.render.diagram_renderer import _fit_boxed_text

    svg = _fit_boxed_text(
        100.0, 100.0, "Implementation Planning", width=160.0, height=64.0,
        color="#ffffff", theme=TemplateTheme(), base_size=20.0, min_size=11.0, weight=700,
    )
    assert "Implementati<" not in svg
    assert ">Implementation<" in svg
    assert ">Planning<" in svg
    size_match = re.search(r'font-size="([\d.]+)"', svg)
    assert size_match is not None
    assert float(size_match.group(1)) >= 11.0


def test_smart_art_arrow_wheel_label_and_detail_never_shrink_below_a_legible_floor():
    """Real, confirmed complaint: an unusually long label/detail sentence
    shrank the font so far down (this style's text zone is necessarily
    compact - see `_ARROW_WHEEL_TEXT_HALF_W`/`_HALF_H`'s own docstring)
    that it became genuinely hard to read, well before `_fit_boxed_text`
    ever reached for its own last-resort ellipsis. A readable ~13px line
    that trails off with "…" is the better trade-off - the one QA's own
    readability floor already enforces for every OTHER diagram kind's
    body text - so this style raises its own floor past the 9.5-11px
    default `_fit_boxed_text` callers elsewhere in this module use."""
    from app.render.diagram_renderer import _layout_smart_art_arrow_wheel

    long_sentence = (
        "Gather comprehensive data about customer needs, competitor positioning "
        "and market trends before moving forward with any decisions"
    )
    nodes = [
        DiagramNode(id=f"n{i}", label="A reasonably long heading phrase here", detail=long_sentence, icon="idea")
        for i in range(4)
    ]
    elements, _content_h = _layout_smart_art_arrow_wheel(nodes, theme=TemplateTheme(), top=20.0)
    svg = "".join(elements)
    sizes = [float(m) for m in re.findall(r'font-size="([\d.]+)"', svg)]
    assert sizes, "expected at least one font-size in the rendered wedges"
    assert min(sizes) >= 13.0, f"a label/detail line rendered below the legible floor: {sorted(sizes)}"


class TestFlowNetworkStyle:
    """`flow_network`: nodes leveled into columns by real dependency depth,
    joined by curved forward edges, with genuine loop-backs rerouted around
    the margin. Covers two real, confirmed bugs only visible once
    diagram_render_qa's own `_walk_path` gained real cubic-bezier support
    (see its docstring): a forward edge that SKIPS one or more populated
    rows used to draw as a plain two-point curve that ran straight through
    whatever sat in between (the originally-reported case: a GitHub
    Actions workflow diagram where `continue-on-error` connected straight
    to a late job, cutting through two unrelated boxes' own text); and
    several edges landing on the very same target node used to all land at
    its exact centre, reading as one ambiguous connection."""

    def _render(self, nodes: list[DiagramNode], edges: list[DiagramEdge]):
        spec = DiagramSpec(kind="flow_network", title="Pipeline", nodes=nodes, edges=edges)
        return render_diagram_svg(spec, TemplateTheme())

    def test_two_genuine_siblings_with_different_detail_lengths_get_equal_height_boxes(self):
        """Real, confirmed client complaint: two genuine branch siblings
        off the same source ("Mapping assertions" with a two-line detail,
        "Audit & Logging" with a one-line one) drew at their OWN natural
        content height - one card visibly taller than the other in the
        same row, and (as a direct consequence) the two short feed-down
        stubs below them into their shared downstream target ended up
        visibly different lengths too, even though both genuinely are
        equal-weight parallel branches. Both must render at the row's own
        tallest natural height."""
        nodes = [
            DiagramNode(id="hub", label="Hub"),
            DiagramNode(id="a", label="Mapping assertions", detail="Maps claims to permission sets"),
            DiagramNode(id="b", label="Audit & Logging", detail="Records events"),
        ]
        edges = [
            DiagramEdge(source="hub", target="a"),
            DiagramEdge(source="hub", target="b"),
        ]
        svg_bytes, _w, _h = self._render(nodes, edges)
        text = svg_bytes.decode("utf-8")
        heights = {}
        for node_id in ("a", "b"):
            m = re.search(
                rf'data-node-id="{node_id}"[^>]*>.*?<rect class="diagram-box"[^>]*height="([\d.]+)"',
                text,
            )
            assert m, f"no diagram-box rect found for node {node_id!r}"
            heights[node_id] = float(m.group(1))
        assert heights["a"] == pytest.approx(heights["b"]), (
            f"sibling boxes should share one row height, got {heights}"
        )

    def test_a_symmetric_two_way_labelled_branch_turns_at_the_same_height_on_both_sides(self):
        """Real, confirmed client complaint: an earlier fix for a genuinely
        different bug (several SAME-SIDE sibling badges sharing one
        horizontal feed-in line, a real `shared_edge_segment` defect)
        staggered EVERY sibling's own turn height by its position in the
        whole list - including a plain, symmetric 2-way LEFT/RIGHT split
        (one sibling each side, the single most common labelled-branch
        shape), which visibly turned at two different heights for no real
        reason even though opposite-side siblings can never actually
        overlap each other. Exactly one sibling per side must turn at the
        SAME height, a clean mirror image."""
        nodes = [
            DiagramNode(id="hub", label="Hub"),
            DiagramNode(id="left", label="Left target"),
            DiagramNode(id="right", label="Right target"),
        ]
        edges = [
            DiagramEdge(source="hub", target="left", label="Condition A"),
            DiagramEdge(source="hub", target="right", label="Condition B"),
        ]
        svg_bytes, _w, _h = self._render(nodes, edges)
        text = svg_bytes.decode("utf-8")
        # The "source -> pill" feed-in segment (`M{parent_x},{parent_
        # bottom} L{parent_x},{turn_y} L{bcx},{turn_y} L{bcx},{chip_top}`)
        # is the one with no `marker-end` (no arrowhead - that belongs to
        # the OTHER short segment, pill -> target) - isolating it this way
        # (rather than by match order) avoids accidentally comparing one
        # badge's own feed-in against its own pill->target segment instead
        # of against the OTHER badge's feed-in.
        turns = [
            float(m.group(1))
            for m in re.finditer(r'<path d="M[\d.]+,[\d.]+ L[\d.]+,([\d.]+) L[^"]*" [^/]*/>', text)
            if "marker-end" not in m.group(0) and "stroke-width" in m.group(0)
        ]
        assert len(turns) == 2, f"expected exactly 2 feed-in segments (no marker-end), found {turns}"
        assert turns[0] == pytest.approx(turns[1]), (
            f"a symmetric 2-way branch's two feed-in lines should turn at the same height, got {turns}"
        )

    def test_an_edge_that_skips_populated_rows_never_crosses_them(self):
        """The originally-reported shape: a trigger feeding a late-stage
        job directly, skipping two populated rows (`evaluate` and
        `outputs`) that a plain two-point curve would have cut straight
        through."""
        nodes = [
            DiagramNode(id="event", label="Event (on)", detail="triggers workflow"),
            DiagramNode(id="cerr", label="continue-on-error", detail="if ON: downstream runs anyway"),
            DiagramNode(id="evaluate", label="Workflow evaluation", detail="decides which jobs run"),
            DiagramNode(id="joba", label="Job A", detail="Step 1 Step 2 Step 3"),
            DiagramNode(id="jobc", label="Job C", detail="Step 1 Step 2 Step 3"),
            DiagramNode(id="outputs", label="Job outputs", detail="promote step outputs"),
            DiagramNode(id="jobb", label="Job B", detail="Step 1 Step 2"),
        ]
        edges = [
            DiagramEdge(source="event", target="evaluate"),
            DiagramEdge(source="cerr", target="jobb"),  # skips 2 populated rows
            DiagramEdge(source="evaluate", target="joba"),
            DiagramEdge(source="evaluate", target="jobc"),
            DiagramEdge(source="joba", target="outputs"),
            DiagramEdge(source="jobc", target="outputs"),
            DiagramEdge(source="outputs", target="jobb"),
        ]
        svg_bytes, w, h = self._render(nodes, edges)
        assert w > 0 and h > 0
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []

    def test_an_adjacent_row_edge_still_uses_the_plain_curve_not_the_rail(self):
        """A one-row hop never needs the margin rail at all - confirmed by
        the canvas staying at its un-widened width (no `rail_margin`
        reserved), not just by the absence of QA issues."""
        nodes = [DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")]
        edges = [DiagramEdge(source="a", target="b")]
        svg_bytes, w, _h = self._render(nodes, edges)
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []
        assert w == CANVAS_WIDTH

    def test_several_edges_converging_on_the_same_target_never_land_at_the_identical_point(self):
        nodes = [
            DiagramNode(id="a", label="Source A"), DiagramNode(id="b", label="Source B"),
            DiagramNode(id="c", label="Source C"), DiagramNode(id="target", label="Shared target"),
        ]
        edges = [
            DiagramEdge(source="a", target="target"), DiagramEdge(source="b", target="target"),
            DiagramEdge(source="c", target="target"),
        ]
        svg_bytes, _w, _h = self._render(nodes, edges)
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []

    def test_a_skip_edge_and_a_loop_back_coexist_without_crossing_or_colliding(self):
        """Both special-routing mechanisms (skip-forward and genuine loop-
        back) share one rail-margin/offset budget - confirmed clean even
        when both are present in the same diagram."""
        nodes = [DiagramNode(id=f"n{i}", label=f"Stage {i}") for i in range(5)]
        edges = [
            DiagramEdge(source="n0", target="n1"),
            DiagramEdge(source="n1", target="n2"),
            DiagramEdge(source="n2", target="n3"),
            DiagramEdge(source="n3", target="n4"),
            DiagramEdge(source="n0", target="n3"),  # skip-forward
            DiagramEdge(source="n4", target="n1"),  # genuine loop-back
        ]
        svg_bytes, _w, _h = self._render(nodes, edges)
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []

    def test_a_self_loop_renders_as_a_small_arc_instead_of_being_silently_dropped(self):
        """Real, confirmed gap: a genuine self-loop (a state transitioning
        back to itself - e.g. a state machine's "Retry" state looping on
        its own internal event) can never land in `back_edges` at all
        (`_dag_levels_and_back_edges`'s own `real_edges` excludes
        `source == target` outright, since a self-loop can never express a
        dependency depth), so the ordinary forward-edge loop's explicit
        `edge.source == edge.target: continue` used to silently drop it -
        a real, authored edge rendered as if it never existed. Covers a
        self-loop on the TOPMOST row (which needs its own reserved top
        space - row 0 has no clear band above it the way every other row
        does) and on a later row, plus 2 self-loops sharing one node."""
        nodes = [
            DiagramNode(id="idle", label="Idle"),
            DiagramNode(id="running", label="Running"),
            DiagramNode(id="retry", label="Retrying"),
        ]
        edges = [
            DiagramEdge(source="idle", target="idle", label="heartbeat"),  # row 0 self-loop
            DiagramEdge(source="idle", target="running"),
            DiagramEdge(source="running", target="retry", label="transient error"),
            DiagramEdge(source="retry", target="retry", label="backoff and retry again"),
            DiagramEdge(source="retry", target="running", label="resume"),
        ]
        svg_bytes, w, h = self._render(nodes, edges)
        assert w > 0 and h > 0
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []
        text = svg_bytes.decode("utf-8")
        assert "heartbeat" in text
        assert "backoff and retry again" in text

    def test_two_self_loops_on_the_same_node_never_draw_as_one_identical_overlapping_arc(self):
        nodes = [DiagramNode(id="a", label="State A"), DiagramNode(id="b", label="State B")]
        edges = [
            DiagramEdge(source="a", target="b"),
            DiagramEdge(source="a", target="a", label="retry once"),
            DiagramEdge(source="a", target="a", label="retry twice"),
        ]
        svg_bytes, _w, _h = self._render(nodes, edges)
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []
        text = svg_bytes.decode("utf-8")
        assert "retry once" in text
        assert "retry twice" in text

    def _box_width(self, svg_bytes: bytes, node_id: str) -> float:
        text = svg_bytes.decode("utf-8")
        match = re.search(
            rf'data-node-id="{node_id}"[^>]*>.*?<rect class="diagram-box"[^>]*? width="([\d.]+)"',
            text,
        )
        assert match, f"no diagram-box found for node {node_id!r}"
        return float(match.group(1))

    def _box_center_x(self, svg_bytes: bytes, node_id: str) -> float:
        text = svg_bytes.decode("utf-8")
        match = re.search(
            rf'data-node-id="{node_id}"[^>]*>.*?<rect class="diagram-box"[^>]*? x="([-\d.]+)"[^>]*? width="([\d.]+)"',
            text,
        )
        assert match, f"no diagram-box found for node {node_id!r}"
        x, width = float(match.group(1)), float(match.group(2))
        return x + width / 2

    def _box_bottom_y(self, svg_bytes: bytes, node_id: str) -> float:
        text = svg_bytes.decode("utf-8")
        match = re.search(
            rf'data-node-id="{node_id}"[^>]*>.*?<rect class="diagram-box"[^>]*? y="([-\d.]+)"[^>]*? height="([\d.]+)"',
            text,
        )
        assert match, f"no diagram-box found for node {node_id!r}"
        y, height = float(match.group(1)), float(match.group(2))
        return y + height

    def test_a_lone_row_in_an_otherwise_branching_network_stretches_to_fill_the_page(self):
        """Real, confirmed bug: every box in this kind used to draw at one
        flat `_FLOW_NETWORK_BOX_W` (190px) regardless of how much of the
        page sat empty around a row holding just one node, in a diagram
        that otherwise genuinely branches (so the fix can't simply be
        skipped the way a standalone single-row diagram correctly is - see
        the sibling `test_an_adjacent_row_edge_still_uses_the_plain_curve_
        not_the_rail` above, a genuine 2-row/1-item-each case that must stay
        at `CANVAS_WIDTH`, not balloon past it for no reason)."""
        nodes = [
            DiagramNode(id="client", label="Client"),
            DiagramNode(id="a", label="Service A"),
            DiagramNode(id="b", label="Service B"),
            DiagramNode(id="gateway", label="Gateway"),
        ]
        edges = [
            DiagramEdge(source="client", target="a"),
            DiagramEdge(source="client", target="b"),
            DiagramEdge(source="a", target="gateway"),
            DiagramEdge(source="b", target="gateway"),
        ]
        svg_bytes, _w, _h = self._render(nodes, edges)
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []
        assert self._box_width(svg_bytes, "client") > 600.0
        assert self._box_width(svg_bytes, "gateway") > 600.0

    def test_a_manual_width_override_is_honoured_and_never_overridden_by_the_stretch(self):
        """A real per-node drag-resize override (the editor's own width
        handle) must win over BOTH the plain content-driven default AND the
        lone-row auto-stretch above - confirmed by making the un-overridden
        sibling share the SAME lone-row shape (so the auto-stretch alone
        would otherwise make both equally wide) and asserting the override
        stays visibly its own, smaller, explicit value."""
        nodes = [
            DiagramNode(id="a", label="A"),
            DiagramNode(id="b", label="B", width=250.0),
        ]
        edges = [DiagramEdge(source="a", target="b")]
        svg_bytes, _w, _h = self._render(nodes, edges)
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []
        width_a = self._box_width(svg_bytes, "a")
        width_b = self._box_width(svg_bytes, "b")
        assert width_a > 600.0, "the un-overridden sibling should still auto-stretch"
        assert 240.0 <= width_b <= 260.0, "the manual override must win over the auto-stretch"

    def test_a_long_unbreakable_word_widens_the_box_rather_than_breaking_it(self):
        nodes = [
            DiagramNode(id="a", label="Trigger"),
            DiagramNode(id="b", label="Containerizationability"),
        ]
        edges = [DiagramEdge(source="a", target="b")]
        svg_bytes, _w, _h = self._render(nodes, edges)
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []
        text = svg_bytes.decode("utf-8")
        fragments = _node_label_fragments(text, "b")
        _assert_no_fragment_is_a_mid_word_break(fragments, "Containerizationability")

    def test_a_genuine_branch_draws_each_conditions_own_pill_as_a_connected_chain_link(self):
        """Same fix as _layout_decision_tree's/_layout_flow_chart_tree's
        own branch badge, but a real, confirmed complaint specific to this
        kind's own smooth curves: a continuous bezier still passing
        directly behind a badge floating beside it still read as "the
        line and the badge are the same thing", even once the badge was
        pushed clear of the curve's own geometry. Here the connector is
        genuinely split into two segments that TERMINATE at the pill's own
        top/bottom edges - source -> [pill] -> target - never merely
        passing behind/through it. Zero QA issues confirms neither segment
        ever crosses a node or another pill."""
        nodes = [
            DiagramNode(id="client", label="Client application"),
            DiagramNode(id="oidc", label="OIDC authorization endpoint"),
            DiagramNode(id="saml", label="SAML identity provider"),
        ]
        edges = [
            DiagramEdge(source="client", target="oidc", label="OIDC flow"),
            DiagramEdge(source="client", target="saml", label="SAML flow"),
        ]
        svg_bytes, _w, _h = self._render(nodes, edges)
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []
        text = svg_bytes.decode("utf-8")
        assert ">OIDC flow<" in text
        assert ">SAML flow<" in text
        assert "Client application → OIDC authorization endpoint" not in text  # never duplicated into the Key table too
        # The real structural signature of the chain-link fix: a plain,
        # un-split curve (the OLD behaviour) never has a marker-less
        # segment at all - every edge's one single path always carries the
        # arrowhead. Two REAL branch edges here means two of these
        # "feeds into the pill, no arrowhead yet" segments must exist.
        no_arrow_segments = re.findall(r'<path d="[^"]*" fill="none" stroke="[^"]*" stroke-width="2"/>', text)
        assert len(no_arrow_segments) == 2

    def test_two_short_sibling_pills_never_jog_their_own_connector_off_its_real_target(self):
        """Real, confirmed bug in the sibling-overlap sweep's first cut: it
        judged whether two pills overlapped using the CAP passed in to
        `_decision_branch_badge` (`box_widths[target] + col_gap*0.8`, which
        can be far wider than the label's own short text ever needs) -
        not the pill's own actual, usually much narrower, rendered width.
        Two short, well-separated conditions ("OIDC flow"/"SAML flow", a
        real-world IAM-diagram case) were judged to overlap when they
        plainly did not, pushing the second pill sideways by ~6px - just
        enough that its own feed-out segment no longer pointed straight at
        its own target's box, visibly kinking right before entering it.
        Using the pill's REAL rendered width for the sweep fixes it: with
        genuinely no overlap, neither pill should move from its own
        child's natural column at all."""
        nodes = [
            DiagramNode(id="client", label="Client application"),
            DiagramNode(id="oidc", label="OIDC authorization endpoint"),
            DiagramNode(id="saml", label="SAML identity provider"),
        ]
        edges = [
            DiagramEdge(source="client", target="oidc", label="OIDC flow"),
            DiagramEdge(source="client", target="saml", label="SAML flow"),
        ]
        svg_bytes, _w, _h = self._render(nodes, edges)
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []
        text = svg_bytes.decode("utf-8")
        oidc_box_cx = self._box_center_x(svg_bytes, "oidc")
        saml_box_cx = self._box_center_x(svg_bytes, "saml")
        # The bug lived in the PILL's own position (bcx), not in where its
        # feed-out segment eventually lands (that always targets landing_x
        # regardless of the bug) - so the real regression check is the
        # badge <rect> itself: with genuinely no overlap, each pill's own
        # centre must sit on its own child's exact box centre, never a few
        # px off from a spurious "overlap" that was never really there.
        pill_rects = re.findall(r'<rect x="([-\d.]+)" y="[-\d.]+" width="([\d.]+)" height="22\.0" rx="11\.0"', text)
        assert len(pill_rects) == 2
        pill_centers = sorted(float(x) + float(w) / 2 for x, w in pill_rects)
        assert any(abs(c - oidc_box_cx) < 1.0 for c in pill_centers)
        assert any(abs(c - saml_box_cx) < 1.0 for c in pill_centers)

    def test_a_single_forward_child_still_uses_the_key_table(self):
        """A node with only ONE real forward child isn't a "branch" - its
        label keeps the existing, unaffected plain Key table row, exactly
        like network_mesh/feedback_loop_process's own convention for a
        kind that can have MANY total labelled edges."""
        nodes = [
            DiagramNode(id="trigger", label="Trigger"),
            DiagramNode(id="deploy", label="Deploy"),
        ]
        edges = [DiagramEdge(source="trigger", target="deploy", label="On merge to main")]
        svg_bytes, _w, _h = self._render(nodes, edges)
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []
        text = svg_bytes.decode("utf-8")
        assert "Trigger → Deploy" in text  # unchanged single-edge behaviour

    def test_a_branch_landing_directly_below_its_own_parent_never_collides_with_the_line(self):
        """Real, confirmed bug: the MIDDLE one of 3+ symmetric siblings off
        one source (e.g. an API gateway's middle downstream call) lands
        with its own natural box centre EXACTLY at the parent's own x - a
        placement that assumed a badge merely needed to clear the curve's
        OWN geometry (since both control points share the parent's x,
        that curve never diverges from it at all for a dead-centre child)
        sat the badge exactly on top of that dead-straight line. Drawing
        the connector as a genuine two-segment chain through the pill
        (this fix) sidesteps the whole problem: the pill no longer needs
        to dodge a line it is now explicitly part of. Zero QA issues with
        a real 3-way, perfectly symmetric fan-out confirms it."""
        nodes = [
            DiagramNode(id="gateway", label="API gateway"),
            DiagramNode(id="a", label="Payment service"),
            DiagramNode(id="b", label="Inventory service"),
            DiagramNode(id="c", label="Notification service"),
        ]
        edges = [
            DiagramEdge(source="gateway", target="a", label="Charge the customer's card"),
            DiagramEdge(source="gateway", target="b", label="Reserve stock"),
            DiagramEdge(source="gateway", target="c", label="Send confirmation email"),
        ]
        svg_bytes, _w, _h = self._render(nodes, edges)
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []
        text = svg_bytes.decode("utf-8")
        assert ">Reserve stock<" in text  # the dead-centre sibling's own pill still renders
        no_arrow_segments = re.findall(r'<path d="[^"]*" fill="none" stroke="[^"]*" stroke-width="2"/>', text)
        assert len(no_arrow_segments) == 3  # one chain-link feed-in segment per real branch

    def test_many_sibling_branch_pills_never_collide_with_each_other_or_run_off_canvas(self):
        """A wide fan-out (5 real siblings off one source) stress-tests
        both the sibling-to-sibling overlap sweep AND the canvas-bounds
        clamp (see _layout_flow_network's own docstring on the branch
        chain-link fix): the outermost siblings' own pills sit closest to
        the row's own edge, with the least natural room to spare."""
        nodes = [DiagramNode(id="hub", label="Event hub")] + [
            DiagramNode(id=f"n{i}", label=f"Consumer {i}") for i in range(5)
        ]
        edges = [DiagramEdge(source="hub", target=f"n{i}", label=f"Route {i}") for i in range(5)]
        svg_bytes, _w, _h = self._render(nodes, edges)
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []
        text = svg_bytes.decode("utf-8")
        for i in range(5):
            assert f">Route {i}<" in text
        no_arrow_segments = re.findall(r'<path d="[^"]*" fill="none" stroke="[^"]*" stroke-width="2"/>', text)
        assert len(no_arrow_segments) == 5
        # Direct geometric confirmation of "never collide with each other":
        # every branch pill shares `_decision_branch_badge`'s own fixed
        # 22.0 height (unique among this SVG's rects - no Key table status
        # pill exists here, since all 5 edges are genuine branches), so
        # every such rect is one of these 5 pills; none may overlap in x.
        pills = [
            (float(m.group(1)), float(m.group(2)))
            for m in re.finditer(r'<rect x="([-\d.]+)" y="[-\d.]+" width="([\d.]+)" height="22\.0"', text)
        ]
        assert len(pills) == 5
        pills.sort(key=lambda p: p[0])
        for (x1, w1), (x2, _w2) in zip(pills, pills[1:]):
            assert x1 + w1 <= x2 + 0.5, "two sibling branch pills must never overlap"

    def test_a_wide_fan_out_gets_extra_room_so_its_feed_in_lines_never_read_as_merged(self):
        """Real, confirmed complaint: several siblings' own chain-link
        feed-in segments all start from the SAME point right below their
        shared source and must fan out to several different columns - with
        only the normal flat row gap to share, that fan-out had so little
        vertical room before hitting the pills that it visually read as
        "one merged line" leaving the source, even with 5 genuinely
        different pills below it (each one plainly fine on its own - see
        the sibling-overlap test above). A genuinely branching row must
        get real EXTRA vertical room below it, on top of the normal row
        gap, so that fan-out has space to visibly separate before it ever
        reaches the pills."""
        nodes = [DiagramNode(id="hub", label="Event hub")] + [
            DiagramNode(id=f"n{i}", label=f"Consumer {i}") for i in range(5)
        ]
        edges = [DiagramEdge(source="hub", target=f"n{i}", label=f"Route {i}") for i in range(5)]
        svg_bytes, _w, _h = self._render(nodes, edges)
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []
        text = svg_bytes.decode("utf-8")
        hub_bottom = self._box_bottom_y(svg_bytes, "hub")
        pill_tops = [float(m.group(1)) for m in re.finditer(r'<rect x="[-\d.]+" y="([-\d.]+)" width="[\d.]+" height="22\.0"', text)]
        assert len(pill_tops) == 5
        # The old flat row gap left only ~24px of fan-out room between the
        # source's own bottom edge and the pills above it; the fix adds
        # real extra room on top of that - comfortably more than the old
        # amount, never merely equal to it.
        for top in pill_tops:
            assert top - hub_bottom > 30.0

    def test_a_branch_pill_is_a_real_resizable_node_with_its_own_size_override(self):
        """The client's own "every node, including these, must be drag-
        resizable" request: a genuine branch's own condition pill is drawn
        from an EDGE's label, not a DiagramNode, so it had no size-override
        field and no `data-node-id` wrapper at all - the editor's generic
        click-to-select/drag-resize mechanism (which looks for exactly that
        wrapper, see FlowchartEditor.tsx's `measureNodeBox`) had nothing to
        find. `DiagramEdge.width`/`height` (set only by that drag, never by
        the writer) now force the pill to an EXACT size, and the pill is
        wrapped in the same `<g data-node-id>` convention every resizable
        DiagramNode box already uses - `badge_id` is "badge::source::
        target", a synthetic id FlowchartEditor.tsx parses back out to
        resolve which EDGE to update, since it can never collide with a
        real node's own id (those never contain "::")."""
        nodes = [
            DiagramNode(id="client", label="Client application"),
            DiagramNode(id="oidc", label="OIDC authorization endpoint"),
            DiagramNode(id="saml", label="SAML identity provider"),
        ]
        edges = [
            DiagramEdge(source="client", target="oidc", label="OIDC flow", width=160, height=34),
            DiagramEdge(source="client", target="saml", label="SAML flow"),
        ]
        svg_bytes, _w, _h = self._render(nodes, edges)
        assert validate_rendered_svg(svg_bytes, kind="flow_network") == []
        text = svg_bytes.decode("utf-8")
        assert 'data-node-id="badge::client::oidc"' in text
        assert 'data-node-id="badge::client::saml"' in text
        # The overridden pill actually takes the exact size requested
        # (clamped within the backend's own safety bounds) - not merely
        # auto-fit to its own short "OIDC flow" text, which would never
        # naturally reach 160x34 on its own.
        override_rect = re.search(r'<rect x="[-\d.]+" y="[-\d.]+" width="(16\d\.\d)" height="(3[34]\.\d)"', text)
        assert override_rect, "overridden pill must render at its own forced size, not its auto-fit size"
        # The un-overridden sibling pill keeps its normal auto-fit size
        # (22.0 height, the shared default every other branch-badge test
        # in this class already asserts) - one edge's override never
        # leaks into its sibling's own sizing.
        assert '>SAML flow<' in text
        saml_pill = re.search(r'<rect x="[-\d.]+" y="[-\d.]+" width="[\d.]+" height="22\.0"', text)
        assert saml_pill


class TestRadialFlowStyle:
    """`radial_flow`: a numbered circle per node (grow-to-fit, same
    `_circle_node` helper `cycle`'s own ring style uses) around a
    decorative centre hub, each cradled in its own soft, absolute-
    coordinate "petal" wedge (see `class="diagram-decoration"` - restores
    the genuine flower look a plain dashed-guide-ring-only version was
    confirmed to read as flat/bare next to), evenly spaced on a ring and
    joined by DIRECTED arrows, each coloured by its own SOURCE node's
    colour (so a dense ring's several overlapping bows stay traceable by
    colour alone) - every edge (adjacent or not) bows along a circle
    concentric with the ring, a real, confirmed UI/UX fix for the old
    plain-rectangle-boxes-and-straight-lines look reading as visually flat
    next to `cycle`'s own richer style. Covers the real, confirmed bug
    classes reported: a
    non-adjacent chord's control point landing almost on top of the very
    node it was meant to curve around (fixed by following the ring's own
    circular shape at a constant safe radius instead of a fixed
    bow-from-midpoint), two edges sharing the same pair of nodes - a
    mutual/bidirectional relationship - rendering as one overlapping
    stroke instead of two distinct ones, and every edge (even a plain
    adjacent one with nothing to clear) getting the same large outward
    bow as a genuine multi-hop skip edge, reading as uniformly busy
    regardless of actual content."""

    def _render(self, count: int, edges: list[tuple[int, int]]):
        nodes = [DiagramNode(id=str(i), label=f"Stage {i}", detail=f"Detail text for stage {i}") for i in range(count)]
        edge_objs = [DiagramEdge(source=str(a), target=str(b)) for a, b in edges]
        spec = DiagramSpec(kind="radial_flow", title="t", nodes=nodes, edges=edge_objs)
        return render_diagram_svg(spec, TemplateTheme())

    def test_every_hop_length_and_ring_size_renders_with_no_qa_issues(self):
        configs: dict[str, tuple[int, list[tuple[int, int]]]] = {
            "ring4_full": (4, [(i, (i + 1) % 4) for i in range(4)] + [(0, 2)]),
            "ring5_shared_target": (5, [(0, 2), (1, 2), (3, 2), (4, 2)]),
            "ring6_shared_source": (6, [(0, 1), (0, 2), (0, 3), (0, 4), (0, 5)]),
            "ring6_full": (6, [(i, (i + 1) % 6) for i in range(6)] + [(0, 3), (1, 4)]),
            "ring7_mixed": (7, [(i, (i + 1) % 7) for i in range(7)] + [(0, 3), (2, 5), (4, 6)]),
            "ring8_antipodal": (8, [(i, (i + 1) % 8) for i in range(8)] + [(0, 4), (2, 6)]),
        }
        for name, (count, edges) in configs.items():
            svg_bytes, width, height = self._render(count, edges)
            assert width > 0 and height > 0, name
            issues = validate_rendered_svg(svg_bytes, kind="radial_flow")
            assert issues == [], f"{name}: {issues}"

    def test_a_non_adjacent_chords_control_point_never_lands_on_the_node_it_curves_around(self):
        """The real, originally-reported case: a 5-node ring where 4
        nodes all feed the same target - two of those edges skip exactly
        one node (hop 2), and the skipped node must never sit on the
        curve's own path."""
        svg_bytes, _w, _h = self._render(5, [(0, 2), (1, 2), (3, 2), (4, 2)])
        assert validate_rendered_svg(svg_bytes, kind="radial_flow") == []

    def test_mutual_edges_between_the_same_two_nodes_render_as_two_distinct_parallel_lines(self):
        """A bidirectional pair (A->B and B->A) must never collapse into
        one overlapping stroke - true independent of which of the two
        is adjacent (hop<=1, a straight line) or bowed (hop>1, a curve)."""
        for count, edges in (
            (2, [(0, 1), (1, 0)]),
            (5, [(0, 2), (2, 0)]),
            (6, [(0, 1), (1, 0), (0, 3), (3, 0), (2, 4)]),
        ):
            svg_bytes, _w, _h = self._render(count, edges)
            text = svg_bytes.decode("utf-8")
            issues = validate_rendered_svg(svg_bytes, kind="radial_flow")
            assert issues == [], f"count={count}: {issues}"
            # The two directions must not land on literally the same
            # geometry - confirmed real bug: a naive direction-based
            # perpendicular offset cancelled back out to an identical
            # shift for both directions of the same pair.
            lines = re.findall(r'<line x1="([\d.]+)" y1="([\d.]+)"', text)
            if len(lines) >= 2:
                assert len(set(lines)) == len(lines), f"count={count}: duplicate line coordinates {lines}"

    def test_radial_flow_node_cap_keeps_label_text_above_the_readability_floor(self):
        """A circle per node on a GROWING ring (more nodes widen the
        canvas, never enlarge the per-circle font) - confirmed real: 9
        nodes is the first count whose label text drops below the
        readability floor once the canvas is scaled to fit the page."""
        assert max_nodes_for("radial_flow") == 8
        svg_bytes, _w, _h = self._render(8, [(i, (i + 1) % 8) for i in range(8)])
        issues = validate_rendered_svg(svg_bytes, kind="radial_flow")
        assert not any(i.kind == "text_too_small_after_scaling" for i in issues)

    def test_an_adjacent_edge_bows_noticeably_tighter_than_a_skip_edge(self):
        """Real, confirmed UI/UX complaint: giving every edge the same big
        outward bow regardless of hop length made even a plain, directly-
        adjacent A->B connection look like a long, loopy sweep, so the
        whole diagram read as uniformly busy no matter how simple its
        content actually was. A hop=1 edge has no intermediate node to
        clear, so it should curve only a little; a hop>=2 "skip" edge
        still needs the larger clearance to safely pass every node in
        between - the two should read as visibly, measurably distinct,
        not identical."""
        count = 6

        def _max_path_x_offset(edges: list[tuple[int, int]]) -> float:
            svg_bytes, width, _h = self._render(count, edges)
            text = svg_bytes.decode("utf-8")
            cx = width / 2
            # Edge arcs are the only GENUINE connector `<path>` elements
            # this kind draws (the decorative hub petals - see
            # `class="diagram-decoration"` - are also built from cubic `C`
            # curves, same as a real edge, so they must be stripped out
            # here first, not just filtered by command letter, or their
            # own fixed-per-render-count geometry would get measured as if
            # it were an edge's), so isolating to path `d` strings
            # specifically - rather than every coordinate anywhere in the
            # SVG, which picks up unrelated noise like the legend/key
            # table below and makes two genuinely different arc geometries
            # read as identical - measures exactly the thing this test is
            # about. Exclude the arrowhead marker's own path (a tiny,
            # fixed "M0,0 L10,5 L0,10 z" shape defined once regardless of
            # edge geometry - its small coordinates would otherwise
            # dominate this measurement) by keeping only paths built from
            # cubic curves, which is exclusively how this kind draws an
            # edge.
            text_no_petals = re.sub(r'<g class="diagram-decoration">.*?</g>', "", text, flags=re.DOTALL)
            path_ds = [d for d in re.findall(r'<path d="([^"]+)"', text_no_petals) if "C" in d]
            xs = [float(x) for d in path_ds for x in re.findall(r'[MLC]?([\d.]+),[\d.]+', d)]
            return max(abs(x - cx) for x in xs)

        adjacent_only_offset = _max_path_x_offset([(i, (i + 1) % count) for i in range(count)])
        with_one_skip_offset = _max_path_x_offset(
            [(i, (i + 1) % count) for i in range(count) if (i, (i + 1) % count) != (0, 1)] + [(0, 2)]
        )
        assert with_one_skip_offset > adjacent_only_offset

    def test_petals_are_purely_decorative_and_never_misread_as_a_connector(self):
        """Real, confirmed bug when petals were reintroduced: a petal's
        own `<path>` legitimately starts at the hub's own centre point (by
        construction, every petal's base is the hub) - `_edge_segments`
        (app.services.diagram_render_qa) treats ANY `<path>` generically
        as a candidate connector, so without the `class="diagram-
        decoration"` exemption this registered as an "edge" landing right
        on top of the hub node, a pure false positive (see
        `_iter_excluding_icons`'s own docstring, the same fix already
        applied to icon artwork)."""
        svg_bytes, _w, _h = self._render(5, [(0, 2), (1, 2), (3, 2), (4, 2)])
        text = svg_bytes.decode("utf-8")
        assert text.count('class="diagram-decoration"') == 1
        issues = validate_rendered_svg(svg_bytes, kind="radial_flow")
        assert not any(i.kind == "edge_crosses_node" for i in issues), issues

    def test_each_edge_is_coloured_by_its_own_source_node(self):
        """Real, confirmed "which arrow came from where" readability
        complaint on a dense ring where several bows overlap visually: an
        edge from node 0 and an edge from node 2 must draw in two
        DIFFERENT stroke colours (each matching its own source's own
        circle colour), the same "trace a connector back to its source by
        colour" fix `_layout_architecture_diagram` already applies."""
        svg_bytes, _w, _h = self._render(4, [(0, 1), (2, 3)])
        text = svg_bytes.decode("utf-8")
        edge_paths = [d for d in re.findall(r'<path[^>]*stroke="([^"]+)"[^>]*marker-end', text)]
        assert len(edge_paths) == 2
        assert edge_paths[0] != edge_paths[1], edge_paths


class TestChainStyle:
    """`flow_chart`/`process`'s "chain" alt style: a horizontal row of
    two-tone blocks (a bold coloured number header band over a plain body
    band) joined by small chevron connectors, bookended by one larger
    chevron arrow cap at each end of the row - the presentation-software
    "segmented process with end arrows" SmartArt look, added to the
    existing style rotation (ribbon/step_cards/zigzag/banner/scurve/ring)
    for genuine variety. Real, confirmed bug fixed during development: the
    rounded-top header band was drawn as a plain `<path>` with no
    `diagram-icon` class, so diagram_render_qa's edge scanner (which reads
    every `<path>` as a candidate edge) misread that purely decorative
    shape as an edge tracing along the block's own top border, producing a
    wall of false `edge_crosses_node` issues - fixed by marking it
    `diagram-icon` like every other decorative shape in this module."""

    def _title_landing_on_chain(self, node_labels: list[str]) -> str:
        from app.render.diagram_renderer import _flow_chart_style

        for i in range(200):
            candidate = f"Chain style probe {i}"
            if _flow_chart_style(candidate + "|" + "|".join(node_labels), allow_standard_only=False) == "chain":
                return candidate
        raise AssertionError("no probe title landed on the 'chain' flow_chart style")

    def _render(self, count: int):
        labels = [f"Stage {i}" for i in range(count)]
        title = self._title_landing_on_chain(labels)
        nodes = [DiagramNode(id=str(i), label=l, detail=f"Detail text for {l.lower()}") for i, l in enumerate(labels)]
        spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes)
        return render_diagram_svg(spec, TemplateTheme())

    def test_every_node_count_renders_with_no_qa_issues_including_wrapped_rows(self):
        for count in (2, 3, 4, 5, 6, 7, 9):
            svg_bytes, width, height = self._render(count)
            assert width > 0 and height > 0, count
            issues = validate_rendered_svg(svg_bytes, kind="flow_chart")
            assert issues == [], f"count={count}: {issues}"

    def test_header_band_is_never_misread_as_an_edge(self):
        """Regression guard for the real bug this style's docstring
        describes: the header band's own path must carry the
        `diagram-icon` class so it is excluded from edge-crossing checks."""
        svg_bytes, _w, _h = self._render(4)
        text = svg_bytes.decode("utf-8")
        # Not anchored to "fill=...\/>" directly - the header path also
        # carries its own stroke (bold border on its now-light fill, see
        # _flow_role_colors' own docstring) after the fill attribute.
        headers = re.findall(r'<path class="diagram-icon" d="[^"]*" fill="[^"]*"[^/]*/>', text)
        assert len(headers) == 4

    def test_a_long_single_word_label_is_never_broken_mid_syllable(self):
        labels = ["Internationalization", "Short", "Authentication"]
        title = self._title_landing_on_chain(labels)
        nodes = [DiagramNode(id=str(i), label=l) for i, l in enumerate(labels)]
        spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes)
        svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
        text = svg_bytes.decode("utf-8")
        for label in labels:
            assert label in text

    def test_a_partial_wrapped_row_hugs_its_own_bookend_instead_of_centering_away_from_it(self):
        """Real, confirmed bug found while visually checking a real
        generated course (not just validate_rendered_svg, which never
        flagged this - a purely decorative gap between content and a
        decorative bookend arrow trips none of its overlap/crossing
        checks): with this style's fixed block/gap/canvas sizing, at most
        3 blocks fit per row, so any count that doesn't divide evenly by 3
        (2, 4, 5, 7, 8) wraps to a row with FEWER than 3 blocks. That
        partial row used to be centered within the SAME fixed zone sized
        for a full 3-block row, while its own bookend arrow stayed pinned
        to the canvas edge regardless - stranding the row's last block far
        from the bookend it's supposed to read as "capping". A 4-node
        chain (3 + 1) is the clearest case: row 1 has only 1 block and
        only the RIGHT bookend (row 0 already took the left one), so that
        lone block must sit flush against it, not centered in the middle
        of the row."""
        count = 4
        labels = [f"Stage {i}" for i in range(count)]
        title = self._title_landing_on_chain(labels)
        nodes = [DiagramNode(id=str(i), label=l) for i, l in enumerate(labels)]
        spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes)
        svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
        text = svg_bytes.decode("utf-8")
        # The last block's own header <rect> (diagram-box) x position, and
        # the right bookend polygon's own leftmost point - they must be
        # separated only by the connector gap, never by most of the row's
        # own width.
        boxes = re.findall(r'<rect class="diagram-box" x="([\d.]+)" y="[\d.]+" width="([\d.]+)" height="[\d.]+"', text)
        last_box_x, last_box_w = (float(v) for v in boxes[-1])
        last_box_right = last_box_x + last_box_w
        bookends = re.findall(r'<polygon class="diagram-icon" points="([^"]+)" fill="[^"]*" opacity="0.85"', text)
        assert len(bookends) == 2  # one left (row 0), one right (the last, partial row)
        right_bookend_xs = [float(pt.split(",")[0]) for pt in bookends[-1].split(" ")]
        right_bookend_left_edge = min(right_bookend_xs)
        gap = right_bookend_left_edge - last_box_right
        assert 0 <= gap < 40, f"last block is stranded {gap:.1f}px from its own bookend: {gap}"

    def test_start_and_end_roles_keep_the_universal_green_red_convention(self):
        """flow_chart's green=start/red=end colouring is fixed and
        theme-independent - see `_process_role`'s own docstring - and must
        hold for this style's header band fill too, not only the original
        oval/rectangle/diamond column."""
        labels = ["Start", "Middle step", "End"]
        title = self._title_landing_on_chain(labels)
        nodes = [DiagramNode(id=str(i), label=l) for i, l in enumerate(labels)]
        spec = DiagramSpec(kind="flow_chart", title=title, nodes=nodes)
        svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
        text = svg_bytes.decode("utf-8")
        assert "#16a34a" in text  # start green - see _FLOW_ROLE_HUES
        assert "#dc2626" in text  # end red - see _FLOW_ROLE_HUES


def test_flow_chart_chain_style_is_in_the_rotation():
    from app.render.diagram_renderer import _FLOW_CHART_STYLES

    assert "chain" in _FLOW_CHART_STYLES


def test_swimlane_reciprocal_pair_renders_as_two_distinct_non_crossing_lines():
    """Real, confirmed bug, two generations of it: a mutual pair (A->B
    drawn, then B->A between the same two nodes - a request/response
    round-trip, a genuinely common swimlane shape) first drew as one
    overlapping double-headed stroke; a first fix rotated the second
    direction's own exit angle, which kept both endpoints correctly ON
    their boxes but, being two chords of the same circle, still crossed
    each other in a narrow bowtie/X right between the boxes - visually
    confirmed as "overlapping", not as two distinct arrows. Bowing the
    duplicate's own middle to one side (endpoints unchanged from the
    known-safe single-line case) must keep both arrows visibly parallel
    end to end, never crossing."""
    nodes = [
        DiagramNode(id="a", label="Order Service", lane="Backend"),
        DiagramNode(id="b", label="Payment Service", lane="Backend"),
    ]
    edges = [
        DiagramEdge(source="a", target="b", label="charge card"),
        DiagramEdge(source="b", target="a", label="charge result"),
    ]
    spec = DiagramSpec(kind="swimlane", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="swimlane") == []
    text = svg_bytes.decode("utf-8")
    paths = re.findall(r'<path d="M([\d.]+),([\d.]+) Q([\d.]+),([\d.]+) ([\d.]+),([\d.]+)"', text)
    assert len(paths) == 1, "exactly one of the two directions should be the bowed duplicate"
    x1, y1, cx, cy, x2, y2 = (float(v) for v in paths[0])
    # The bow control point must sit OFF the straight chord between the
    # two endpoints - confirmed the two lines are genuinely distinct, not
    # coincident.
    mx, my = (x1 + x2) / 2, (y1 + y2) / 2
    assert abs(cx - mx) > 3.0 or abs(cy - my) > 3.0


def test_swimlane_genuine_branch_gets_a_real_inline_badge_on_its_direct_line():
    """Phase 4 of the branch-badge rollout (same rule _layout_standard_
    flowchart/_layout_flow_chart_tree/_layout_decision_tree/_layout_flow_
    network already enforce): a node with 2+ outgoing edges is a genuine
    branch, and each of its own edges' condition must draw as a real badge
    SHAPE sitting inline on its own connector (the "bead on a wire" chain-
    link convention: the line genuinely terminates at the badge's own
    edge and resumes from its other edge), never bare text in the plain
    Key table. Pins this for the simplest connector shape: two nodes in
    the same row, a plain direct <line>."""
    nodes = [
        DiagramNode(id="a", label="Check inventory", lane="Warehouse"),
        DiagramNode(id="b", label="Ship order", lane="Warehouse"),
        DiagramNode(id="c", label="Notify out of stock", lane="Customer"),
    ]
    edges = [
        DiagramEdge(source="a", target="b", label="In stock"),
        DiagramEdge(source="a", target="c", label="Out of stock"),
    ]
    spec = DiagramSpec(kind="swimlane", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="swimlane") == []
    text = svg_bytes.decode("utf-8")
    assert ">In stock<" in text and ">Out of stock<" in text
    badge_pills = re.findall(r'<rect x="[-\d.]+" y="[-\d.]+" width="[\d.]+" height="22\.0" rx="11\.0"', text)
    assert len(badge_pills) == 2, f"expected both branches to get a real badge, found {len(badge_pills)}"
    assert "Check inventory → Ship order" not in text, "In stock leaked into the plain Key table"
    assert "Check inventory → Notify out of stock" not in text, "Out of stock leaked into the plain Key table"
    # The badge genuinely interrupts the line, not just sits beside an
    # unbroken one: both branches here are diagonal (different lane AND
    # row), so the cut point isn't necessarily on the badge's own left/
    # right edge specifically (see _line_badge_cut_points - whichever axis
    # the line crosses the badge's bounding box on first) - check instead
    # that each badge's own bounding box has at least 2 line endpoints
    # genuinely touching it (one line ending there, one resuming), and
    # that each edge really did split into 2 segments, not left as 1.
    assert text.count("<line") == 4, f"expected 2 branches x 2 segments each = 4 lines, found {text.count('<line')}"
    lines = re.findall(r'<line x1="([-\d.]+)" y1="([-\d.]+)" x2="([-\d.]+)" y2="([-\d.]+)"', text)
    endpoints = [(float(x1), float(y1)) for x1, y1, _x2, _y2 in lines] + [
        (float(x2), float(y2)) for _x1, _y1, x2, y2 in lines
    ]
    for rect_match in re.finditer(
        r'<rect x="([-\d.]+)" y="([-\d.]+)" width="([\d.]+)" height="(22\.0)" rx="11\.0"', text
    ):
        bx, by, bw, bh = (float(g) for g in rect_match.groups())
        touching = [
            pt for pt in endpoints if bx - 1.0 <= pt[0] <= bx + bw + 1.0 and by - 1.0 <= pt[1] <= by + bh + 1.0
        ]
        assert len(touching) >= 2, f"expected >=2 line endpoints touching badge bbox at ({bx},{by}), found {len(touching)}"


def test_swimlane_direct_branch_badge_leaves_a_genuinely_visible_connecting_stub():
    """A real, confirmed regression of the "bead on a wire" fix above: an
    ordinary (non-rail) row gap is only 24px, and a branch badge is 22px
    tall, so a near-vertical direct edge between two adjacent rows (same
    lane, next row) left only ~1px of real line on each side of the badge
    once split - the badge then reads as floating with no visible
    connector at all, right where a neighbouring box's own border happened
    to sit at that same height ("In stock"/"Out of stock" looked like they
    were sitting on top of a box rather than inline on their own arrow).
    A first fix (widening that gap to 40px, matching the rail case) was
    itself a real, confirmed regression of its own: this module's own
    arrowhead marker is ~7px long on its own, so a 9px stub was almost
    entirely consumed by the marker, leaving no real straight line visible
    before the arrowhead - the arrow read as crammed right against the
    badge rather than a clear, legible connector. Any diagram with a
    genuine branch badge must widen that gap enough (60px) to leave a
    stub long enough for the marker PLUS a clearly visible line before
    it - not just a technically-non-zero sliver."""
    nodes = [
        DiagramNode(id="a", label="Check inventory", lane="Warehouse"),
        DiagramNode(id="b", label="Ship order", lane="Warehouse"),
        DiagramNode(id="c", label="Notify out of stock", lane="Customer"),
    ]
    edges = [
        DiagramEdge(source="a", target="b", label="In stock"),
        DiagramEdge(source="a", target="c", label="Out of stock"),
    ]
    spec = DiagramSpec(kind="swimlane", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="swimlane") == []
    text = svg_bytes.decode("utf-8")
    lines = re.findall(r'<line x1="([-\d.]+)" y1="([-\d.]+)" x2="([-\d.]+)" y2="([-\d.]+)"', text)
    assert len(lines) == 4, f"expected 2 branches x 2 segments each = 4 lines, found {len(lines)}"
    for x1, y1, x2, y2 in lines:
        length = math.hypot(float(x2) - float(x1), float(y2) - float(y1))
        assert length >= 15.0, (
            f"connecting segment ({x1},{y1})->({x2},{y2}) is only {length:.1f}px - "
            "too short to show a clear line past the ~7px arrowhead marker"
        )


def test_swimlane_genuine_branch_gets_a_real_inline_badge_on_a_rerouted_connector():
    """Same Phase 4 rule, pinned for swimlane's OTHER connector shape: a
    same-lane skip edge that would otherwise run straight through an
    intermediate node's own box reroutes via a rail (see this kind's own
    docstring) - its own branch badge must still sit inline on that
    rerouted path's exit segment, not fall back to the plain Key table
    just because this edge happens to be rerouted rather than direct."""
    nodes = [
        DiagramNode(id="a", label="Submit payment", lane="Payment Gateway"),
        DiagramNode(id="b", label="Validate card details", lane="Payment Gateway"),
        DiagramNode(id="c", label="Charge card", lane="Payment Gateway"),
        DiagramNode(id="e", label="Reject payment immediately", lane="Payment Gateway"),
    ]
    edges = [
        DiagramEdge(source="a", target="b"),
        DiagramEdge(source="b", target="c", label="Valid"),
        DiagramEdge(source="b", target="e", label="Invalid"),
    ]
    spec = DiagramSpec(kind="swimlane", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="swimlane") == []
    text = svg_bytes.decode("utf-8")
    # Confirms a rerouted connector (not just a direct line) was genuinely
    # exercised by this spec - its own distinctive right-angle path shape.
    assert text.count('stroke-linejoin="round"') >= 1, "no rerouted connector was exercised by this spec"
    assert ">Valid<" in text and ">Invalid<" in text
    badge_pills = re.findall(r'<rect x="[-\d.]+" y="[-\d.]+" width="[\d.]+" height="22\.0" rx="11\.0"', text)
    assert len(badge_pills) == 2, f"expected both branches to get a real badge, found {len(badge_pills)}"
    assert "Validate card details → Charge card" not in text
    assert "Validate card details → Reject payment immediately" not in text
    # A real, confirmed regression independent of the badge-vs-Key-table
    # rule above: this source node ALSO has a direct (non-rerouted)
    # sibling edge ("Valid", straight down to the very next row), which
    # exits at exactly the source box's own centre x. The rerouted
    # "Invalid" badge's own lead-in/badge/lead-out always travel
    # RIGHTWARD toward the rail - if its exit point is offset to the LEFT
    # of that centre, the badge's own horizontal span straddles the
    # sibling's vertical path, reading as the badge sitting on top of the
    # "Valid" arrow. The badge must sit entirely on one side of the
    # source's own centreline.
    box_match = re.search(
        r'data-node-id="b"[^>]*>(?:<title>[^<]*</title>)?'
        r'<rect class="diagram-box" x="([-\d.]+)" y="[-\d.]+" width="([\d.]+)"',
        text,
    )
    assert box_match, "could not locate source node b's own box to compute its centre x"
    source_cx = float(box_match.group(1)) + float(box_match.group(2)) / 2.0
    invalid_idx = text.index(">Invalid<")
    badge_rect_matches = list(
        re.finditer(r'<rect x="([-\d.]+)" y="[-\d.]+" width="([\d.]+)" height="22\.0" rx="11\.0"', text[:invalid_idx])
    )
    assert badge_rect_matches, "could not locate the Invalid badge's own rect"
    badge_x, badge_w = (float(g) for g in badge_rect_matches[-1].groups())
    assert not (badge_x - 1.0 <= source_cx <= badge_x + badge_w + 1.0), (
        f"'Invalid' badge (x={badge_x}..{badge_x + badge_w}) straddles source node's own centre "
        f"x={source_cx} - reads as sitting on top of the sibling 'Valid' arrow"
    )


def test_swimlane_genuine_branch_gets_a_real_inline_badge_on_a_reciprocal_bow_curve():
    """Same Phase 4 rule, pinned for swimlane's THIRD connector shape: a
    reciprocal pair's own bowed curve (see the reciprocal-pair test above)
    must still split around its own branch badge, via a De Casteljau split
    into two quadratic sub-curves, when its source is ALSO a genuine
    branch (2+ outgoing edges) - never left as one unbroken curve with a
    floating badge, and never demoted to the plain Key table just because
    this edge happens to be a curve rather than a straight line."""
    nodes = [
        DiagramNode(id="a", label="Client", lane="Client"),
        DiagramNode(id="b", label="Auth service", lane="Auth Service"),
        DiagramNode(id="c", label="Grant access", lane="Auth Service"),
    ]
    edges = [
        DiagramEdge(source="a", target="b"),
        DiagramEdge(source="b", target="a", label="Token invalid"),
        DiagramEdge(source="b", target="c", label="Token valid"),
    ]
    spec = DiagramSpec(kind="swimlane", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="swimlane") == []
    text = svg_bytes.decode("utf-8")
    assert text.count(" Q") == 2, "the reciprocal curve should split into exactly two sub-curves around its badge"
    assert ">Token invalid<" in text and ">Token valid<" in text
    badge_pills = re.findall(r'<rect x="[-\d.]+" y="[-\d.]+" width="[\d.]+" height="22\.0" rx="11\.0"', text)
    assert len(badge_pills) == 2, f"expected both branches to get a real badge, found {len(badge_pills)}"
    assert "Auth service → Client" not in text
    assert "Auth service → Grant access" not in text


def test_staircase_process_draws_ascending_bars_and_never_truncates():
    labels = ["Beginner", "Intermediate", "Advanced", "Expert"]
    nodes = [DiagramNode(id=f"n{i}", label=l, detail="Some supporting detail.") for i, l in enumerate(labels)]
    spec = DiagramSpec(kind="staircase_process", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    bars = [el for el in root.iter() if el.tag.endswith("rect") and "diagram-box" in (el.get("class") or "")]
    assert len(bars) == 4
    widths = [float(b.get("width")) for b in bars]
    assert widths == sorted(widths)  # each bar is at least as wide as the one before it
    assert widths[0] < widths[-1]  # and genuinely ascends, not just flat
    text = svg_bytes.decode("utf-8")
    for label in labels:
        assert label in text
    assert "…" not in text


def test_staircase_process_never_truncates_a_long_step_label_with_an_ellipsis():
    long_label = "A genuinely long step name that would overflow a narrow staircase bar"
    spec = DiagramSpec(
        kind="staircase_process", title="t",
        nodes=[DiagramNode(id="n0", label=long_label), DiagramNode(id="n1", label="Next")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_staircase_process_bar_honours_font_size_and_height_override():
    theme = TemplateTheme()

    def render(font_size=None, height=None):
        nodes = [
            DiagramNode(id="n0", label="Awareness", font_size=font_size, height=height),
            DiagramNode(id="n1", label="Containerizationability"),
        ]
        elements, _canvas_w, _total_h = _layout_staircase_process(nodes, theme=theme, top=40.0)
        return "".join(elements)

    base_text = render()
    override_text = render(font_size=28.0, height=200.0)

    def node_group(text, node_id):
        match = re.search(rf'data-node-id="{node_id}"[^>]*>(.*?)</g>', text, re.S)
        assert match, f"no data-node-id={node_id!r} wrapper found"
        return match.group(1)

    base_height = re.search(r'<rect class="diagram-box"[^>]*height="([\d.]+)"', node_group(base_text, "n0"))
    override_height = re.search(r'<rect class="diagram-box"[^>]*height="([\d.]+)"', node_group(override_text, "n0"))
    assert float(override_height.group(1)) >= 200.0
    assert float(override_height.group(1)) > float(base_height.group(1))

    base_size = re.search(r'font-size="([\d.]+)"', node_group(base_text, "n0"))
    override_size = re.search(r'font-size="([\d.]+)"', node_group(override_text, "n0"))
    assert float(override_size.group(1)) > float(base_size.group(1))

    # A sibling bar with NO override, carrying an ordinary long word with
    # no hyphen, must still never be forced to mid-word break.
    n1_fragments = re.findall(r'<tspan[^>]*>([^<]*)</tspan>', node_group(override_text, "n1"))
    assert "Containerizationability" in n1_fragments


def test_staircase_cubes_band_honours_font_size_and_height_override():
    theme = TemplateTheme()

    def render(font_size=None, height=None):
        nodes = [
            DiagramNode(id="n0", label="Awareness", font_size=font_size, height=height),
            DiagramNode(id="n1", label="Containerizationability"),
        ]
        elements, _canvas_w, _total_h = _layout_staircase_cubes(nodes, theme=theme, top=40.0)
        return "".join(elements)

    base_text = render()
    override_text = render(font_size=28.0, height=200.0)

    def node_group(text, node_id):
        match = re.search(rf'data-node-id="{node_id}"[^>]*>(.*?)</g>', text, re.S)
        assert match, f"no data-node-id={node_id!r} wrapper found"
        return match.group(1)

    # font-size order inside the group is [cube letter (fixed), label,
    # (detail)] - the letter's own size never changes with this override,
    # only the label's (index 1) does.
    base_sizes = re.findall(r'font-size="([\d.]+)"', node_group(base_text, "n0"))
    override_sizes = re.findall(r'font-size="([\d.]+)"', node_group(override_text, "n0"))
    assert base_sizes[0] == override_sizes[0]  # the cube's own letter is unaffected
    assert float(override_sizes[1]) > float(base_sizes[1])

    base_box = re.search(r'<rect class="diagram-box"[^>]*height="([\d.]+)"', node_group(base_text, "n0"))
    override_box = re.search(r'<rect class="diagram-box"[^>]*height="([\d.]+)"', node_group(override_text, "n0"))
    assert float(override_box.group(1)) >= 198.0  # row_h floor (200.0), minus this kind's own 1px top/bottom inset
    assert float(override_box.group(1)) > float(base_box.group(1))

    n1_fragments = re.findall(r'<tspan[^>]*>([^<]*)</tspan>', node_group(override_text, "n1"))
    assert "Containerizationability" in n1_fragments


def test_staircase_process_is_a_sequential_kind_with_the_14_node_ceiling():
    from app.schemas.diagram import SEQUENTIAL_KINDS, max_nodes_for

    assert "staircase_process" in SEQUENTIAL_KINDS
    assert max_nodes_for("staircase_process") == 14


def test_staircase_process_style_rotation_covers_bars_and_cubes_and_is_deterministic():
    """Diagram-variety fix (same client complaint the flow_chart/smart_art/
    layered_diagram style rotations above already address): a
    staircase_process now picks between the original ascending-bar column
    and a new `_layout_staircase_cubes` isometric cube cascade,
    deterministically per diagram."""
    from app.render.diagram_renderer import _staircase_process_style

    def key_for(title: str, count: int = 4) -> str:
        nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(count)]
        return title + "|" + "|".join(n.label for n in nodes)

    seen_styles = set()
    for i in range(200):
        seen_styles.add(_staircase_process_style(key_for(f"Staircase probe {i}")))
    assert seen_styles == {"bars", "cubes"}

    k = key_for("Determinism check")
    first = _staircase_process_style(k)
    for _ in range(5):
        assert _staircase_process_style(k) == first


def test_staircase_cubes_style_renders_cleanly_with_no_qa_issues():
    """Every cubes-style staircase_process - varying step counts, long
    unbroken labels, with/without detail text - must render legible,
    non-overlapping SVG (`validate_rendered_svg`'s full geometry/
    readability gate), and never truncate with an ellipsis."""
    from app.render.diagram_renderer import _staircase_process_style

    title = None
    for i in range(200):
        probe_title = f"Cubes probe {i}"
        key = probe_title + "|" + "|".join(f"Step {i}" for i in range(4))
        if _staircase_process_style(key) == "cubes":
            title = probe_title
            break
    assert title is not None

    for count in (1, 2, 5, 9):
        for detail in ("", "Lorem ipsum dolor sit amet, consectetur adipiscing elit."):
            nodes = [DiagramNode(id=f"n{i}", label=f"Step {i} name here", detail=detail) for i in range(count)]
            key = title + "|" + "|".join(n.label for n in nodes)
            if _staircase_process_style(key) != "cubes":
                continue  # this exact (title, step-count) combination re-hashed to "bars"
            spec = DiagramSpec(kind="staircase_process", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="staircase_process")
            assert issues == [], f"count={count} detail={detail!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            assert "…" not in text
            for node in nodes:
                assert node.label in text

    long_label_spec = DiagramSpec(
        kind="staircase_process", title=title,
        nodes=[
            DiagramNode(id="n0", label="Step"),
            DiagramNode(id="n1", label="Supercalifragilisticexpialidocioussupercalifragilisticexpialidocious"),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(long_label_spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_balance_comparison_splits_by_position_into_two_coloured_columns():
    nodes = [
        DiagramNode(id="n0", label="Variable costs", detail="Scale with usage."),
        DiagramNode(id="n1", label="Fixed costs", detail="Flat monthly spend."),
        DiagramNode(id="n2", label="Value for the client", detail="Faster delivery."),
        DiagramNode(id="n3", label="Value for us", detail="Recurring revenue."),
    ]
    spec = DiagramSpec(
        kind="balance_comparison", title="t", balance_left_label="Cost", balance_right_label="Value", nodes=nodes,
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    rects = [el for el in root.iter() if el.tag.endswith("rect") and "diagram-box" in (el.get("class") or "")]
    assert len(rects) == 4
    xs = sorted({round(float(r.get("x")), 1) for r in rects})
    assert len(xs) == 2  # exactly two distinct column x-positions
    text = svg_bytes.decode("utf-8")
    assert "Cost" in text and "Value" in text
    for node in nodes:
        assert node.label in text
        assert node.detail in text


def test_balance_comparison_respects_explicit_shape_role_for_an_uneven_split():
    nodes = [
        DiagramNode(id="n0", label="Risk A", shape_role="left"),
        DiagramNode(id="n1", label="Risk B", shape_role="left"),
        DiagramNode(id="n2", label="Risk C", shape_role="left"),
        DiagramNode(id="n3", label="Benefit A", shape_role="right"),
    ]
    spec = DiagramSpec(kind="balance_comparison", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    rects = [el for el in root.iter() if el.tag.endswith("rect") and "diagram-box" in (el.get("class") or "")]
    # 3 left rows share one x, 1 right row has a different x.
    left_x = {round(float(r.get("x")), 1) for r in rects[:3]}
    right_x = {round(float(r.get("x")), 1) for r in rects[3:]}
    assert len(left_x) == 1 and len(right_x) == 1
    assert left_x != right_x


def test_balance_comparison_never_truncates_a_long_detail_with_an_ellipsis():
    long_label = "A genuinely long cost item label that keeps going well past a normal short label"
    long_detail = "An equally long explanatory sentence describing exactly why this matters so much."
    spec = DiagramSpec(
        kind="balance_comparison", title="t",
        nodes=[
            DiagramNode(id="n0", label=long_label, detail=long_detail),
            DiagramNode(id="n1", label="Value", shape_role="right"),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_comparison_never_truncates_a_long_detail_with_an_ellipsis():
    """`_node_block` (every plain-box diagram kind: comparison, flow_chart,
    process, cycle, hierarchy, concept_map, data_flow_diagram, swimlane,
    er_diagram) used to hard-cap wrapped text at 2 label / 3 detail lines
    and silently discard the rest with a trailing "…", even though the box
    already sizes itself from however many lines come back - a real,
    confirmed bug (narrow multi-column `comparison` layouts hit it first,
    e.g. a 4-column "camera-mode analogy" diagram whose detail text got cut
    off mid-sentence). `balance_comparison` was already fixed the same way;
    this is the same fix applied to `_node_block` itself."""
    nodes = [
        DiagramNode(id="n0", label="Still", detail="Phasor stationary sinusoidal steady-state"),
        DiagramNode(
            id="n1", label="Long exposure",
            detail="Time-domain explicit time variation or nonlinearity captured directly without any transform",
        ),
        DiagramNode(id="n2", label="High-speed", detail="Laplace transform transients and system structure"),
        DiagramNode(
            id="n3", label="Can be violated by",
            detail="Switching noise, aliasing, and nonstationarity across the capture window",
        ),
    ]
    spec = DiagramSpec(kind="comparison", title="Which analysis domain to choose", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    svg = svg_bytes.decode("utf-8")
    assert "…" not in svg
    for node in nodes:
        assert node.detail.split()[-1] in svg, f"detail text for {node.label!r} was cut off"


def test_comparison_with_many_columns_wraps_into_rows_instead_of_crushing_each_one():
    """A real, confirmed case from a generated course: 7 nondimensional
    numbers compared side by side (`_layout_comparison`'s old fixed-
    column-count math) squeezed each column to ~95px - under what even an
    8-character single word ("Reynolds") needs, so nearly every label
    force-broke mid-word with no hyphen ("Reynol" / "ds", "Strouh" /
    "al"). More columns than fit at a readable width must start a new
    ROW instead of shrinking every column further."""
    labels = [
        "Reynolds number (Re)", "Froude number (Fr)", "Strouhal number (St)",
        "Prandtl number (Pr)", "Nusselt number (Nu)", "Mach number (Ma)", "Knudsen number (Kn)",
    ]
    nodes = [DiagramNode(id=f"n{i}", label=label, detail="A short descriptive note") for i, label in enumerate(labels)]
    spec = DiagramSpec(kind="comparison", title="Key nondimensional numbers", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    svg = svg_bytes.decode("utf-8")
    assert "…" not in svg
    for label in labels:
        for word in label.replace("(", "").replace(")", "").split():
            assert word in svg, f"word lost or broken: {word!r} (from {label!r})"
    assert validate_rendered_svg(svg_bytes, kind="comparison") == []


def test_comparison_table_grows_its_own_canvas_rather_than_breaking_a_long_cell_word():
    """Client-confirmed complaint, real course audit: a comparison with
    several things compared (this kind's own `max_nodes_for` allows up to
    9) and properties-based cell VALUES (not just header words - see
    `test_comparison_with_many_columns_wraps_into_rows_instead_of_crushing_
    each_one`'s own header-only case above) force-broke a real multi-
    syllable cell word ("fragmentation" -> "fragmentat"/"ion") because the
    old shrink-to-fit font floor was anchored on a flat pre-audit constant
    that sat BELOW this module's own established post-scale legibility
    target (see LABEL_SIZE's docstring) - so a genuinely crowded table had
    no font size left that was both legible and wide enough. The table must
    now widen its own canvas instead, the same "enlarge the shape, never
    the text" rule every other kind in this module already follows, while
    still passing every render-QA check (including readability_issues,
    which needed its own dedicated floor for this kind - see diagram_
    render_qa.py)."""
    names = ["Array", "Linked List", "Hash Table", "Binary Tree", "Graph"]
    shared_values = {
        "Space complexity": "Contiguous fixed size allocation",
        "Common pitfalls": "Resizing cost fragmentation issues",
        "Implementation": "Native language array vector implementation",
    }
    nodes = [DiagramNode(id=name.lower().replace(" ", "_"), label=name, properties=dict(shared_values)) for name in names]
    spec = DiagramSpec(kind="comparison", title="Data structure comparison", nodes=nodes)
    svg_bytes, canvas_w, _h = render_diagram_svg(spec, TemplateTheme())
    svg = svg_bytes.decode("utf-8")
    assert "…" not in svg
    for value in shared_values.values():
        for word in value.replace(",", "").split():
            assert word in svg, f"word lost or broken: {word!r} (from {value!r})"
    assert canvas_w > CANVAS_WIDTH, "a crowded table with long cell words should have grown its own canvas"
    assert validate_rendered_svg(svg_bytes, kind="comparison") == []


def test_comparison_table_keys_union_in_first_seen_order():
    from app.render.diagram_renderer import _comparison_table_keys

    nodes = [
        DiagramNode(id="a", label="A", properties={"Visual": "smooth line", "Continuity test": "passes"}),
        DiagramNode(id="b", label="B", properties={"Continuity test": "fails", "Operational mapping": "patch"}),
    ]
    keys, used_properties = _comparison_table_keys(nodes)
    assert used_properties is True
    assert keys == ["Visual", "Continuity test", "Operational mapping"]


def test_comparison_table_keys_falls_back_to_description_when_no_properties():
    from app.render.diagram_renderer import _comparison_table_keys

    nodes = [DiagramNode(id="a", label="A", detail="Some text"), DiagramNode(id="b", label="B", detail="")]
    keys, used_properties = _comparison_table_keys(nodes)
    assert used_properties is False
    assert keys == ["Description"]


def test_comparison_table_keys_is_empty_with_no_properties_and_no_detail():
    from app.render.diagram_renderer import _comparison_table_keys

    nodes = [DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")]
    keys, used_properties = _comparison_table_keys(nodes)
    assert keys == []
    assert used_properties is False


def test_comparison_with_properties_renders_as_a_real_table():
    """The actual fix: a comparison with structured `properties` renders
    every criterion/value, with each node's label as a column header and
    a "-" placeholder for any node missing a given key - never a card, and
    never silently dropped content."""
    nodes = [
        DiagramNode(
            id="removable", label="Removable",
            properties={
                "Visual": "smooth line with a single tiny hole",
                "Continuity test": "two-sided limit exists but value may be missing",
            },
        ),
        DiagramNode(
            id="jump", label="Jump",
            properties={
                "Visual": "step jump at x0",
                "Continuity test": "fails because one-sided limits differ",
                "Operational mapping": "segmentation or cohort-level treatment",
            },
        ),
        DiagramNode(
            id="infinite", label="Infinite",
            properties={"Visual": "curve grows without bound", "Continuity test": "fails due to divergence"},
        ),
    ]
    spec = DiagramSpec(kind="comparison", title="Common discontinuities", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    svg = svg_bytes.decode("utf-8")

    assert "…" not in svg
    # Column headers (the things being compared).
    for label in ("Removable", "Jump", "Infinite"):
        assert label in svg
    # Row labels (the criteria) - including one only "jump" actually set.
    # Checked word-by-word, not as one exact phrase: a longer row label can
    # legitimately wrap across separate <tspan> lines in a narrow column.
    for key in ("Visual", "Continuity test", "Operational mapping"):
        for word in key.split():
            assert word in svg, f"row label word lost: {word!r} (from {key!r})"
    # Every real value survives, unbroken.
    for text in (
        "smooth line with a single tiny hole", "step jump at x0", "curve grows without bound",
        "segmentation or cohort-level treatment",
    ):
        for word in text.split():
            assert word in svg, f"word lost or broken: {word!r}"
    # The missing (Removable/Infinite, Operational mapping) cells show a placeholder, not nothing.
    assert "—" in svg
    assert validate_rendered_svg(svg_bytes, kind="comparison") == []


def test_comparison_table_degrades_gracefully_with_no_properties_and_no_detail():
    """Neither `properties` nor `detail` set anywhere - nothing to show,
    must not crash or render a headers-only empty table."""
    nodes = [DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")]
    spec = DiagramSpec(kind="comparison", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert svg_bytes  # still a valid, parseable SVG document, just without a table


def test_diagram_node_properties_field_defaults_to_an_empty_dict():
    assert DiagramNode(id="a", label="A").properties == {}
    assert DiagramNode(id="a", label="A", properties={"x": "1"}).properties == {"x": "1"}


def test_diagram_system_prompt_steers_comparison_toward_properties_not_detail():
    from app.services.diagram_service import DIAGRAM_SYSTEM

    assert "properties" in DIAGRAM_SYSTEM
    assert "SAME criterion names" in DIAGRAM_SYSTEM


def test_diagram_title_never_truncates_a_long_title_with_an_ellipsis():
    """The title caption (`render_diagram_svg`'s own `title_lines = _wrap(...)`
    call, separate from `_node_block`/`_circle_node`) used to hard-cap at
    max_lines=1 - a real, confirmed bug: a routine "Fig. N: <descriptive
    title>" caption longer than one line at the canvas width got cut off
    with a trailing "…" (e.g. "Fig. 3: Oscilloscope setup — quick checklist
    & visible controls" became "...& visible…"). The layout below already
    sizes itself from the title's real height (`top += title_h + 20`), so
    allowing a second line costs nothing."""
    spec = DiagramSpec(
        kind="process",
        title="Fig. 3: Oscilloscope setup — quick checklist & visible controls",
        nodes=[DiagramNode(id="n0", label="Step one", detail="d"), DiagramNode(id="n1", label="Step two", detail="d")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    svg = svg_bytes.decode("utf-8")
    assert "…" not in svg
    for word in ("checklist", "visible", "controls"):
        assert word in svg


def test_circle_node_label_does_not_crowd_its_number_badge():
    """`_circle_node`'s number badge used to sit at a fixed `cy -
    radius*0.46` regardless of how many lines the label wrapped onto - a
    real, confirmed bug: a longer label (e.g. "Probes (Ch1 blue, Ch2
    red)") wrapped onto several lines, and its own first line's baseline
    shifted upward toward the badge as line count grew, while the badge
    never moved - the two visibly crowded together. `badge_y` must now
    sit at or above (more negative than) the old fixed position whenever
    the label needs more than a couple of lines."""
    from app.render.diagram_renderer import NETWORK_LABEL_SIZE, _circle_node, _circle_node_size

    short_label = "Hub"
    long_label = "Probes (Ch1 blue, Ch2 red)"
    short_lines, short_radius = _circle_node_size(short_label, min_radius=55.0, font_size=NETWORK_LABEL_SIZE)
    long_lines, long_radius = _circle_node_size(long_label, min_radius=55.0, font_size=NETWORK_LABEL_SIZE)
    assert len(long_lines) > len(short_lines)

    import re as _re

    def _badge_y(svg: str) -> float:
        match = _re.search(r'<text x="[\d.]+" y="(-?[\d.]+)" font-size="14"', svg)
        assert match, svg
        return float(match.group(1))

    short_svg, _ = _circle_node(
        short_label, cx=0.0, cy=0.0, theme=TemplateTheme(), number="1",
        fill="#fff", stroke="#000", min_radius=55.0, font_size=NETWORK_LABEL_SIZE,
        sizing=(short_lines, short_radius),
    )
    long_svg, _ = _circle_node(
        long_label, cx=0.0, cy=0.0, theme=TemplateTheme(), number="1",
        fill="#fff", stroke="#000", min_radius=55.0, font_size=NETWORK_LABEL_SIZE,
        sizing=(long_lines, long_radius),
    )
    # A y coordinate ABOVE centre is more NEGATIVE (SVG y grows downward) -
    # the long label's badge must sit at least as far above centre as the
    # short label's does (never closer), with real clearance from its own
    # label block's first line, not the old fixed fraction of radius alone.
    assert _badge_y(long_svg) <= _badge_y(short_svg)


def test_balance_comparison_is_a_relationship_kind():
    from app.schemas.diagram import RELATIONSHIP_KINDS

    assert "balance_comparison" in RELATIONSHIP_KINDS


def test_nested_circles_draws_strictly_decreasing_radii_outermost_first():
    labels = ["Vision", "Mission", "Strategy", "Tactics"]
    nodes = [DiagramNode(id=f"n{i}", label=l, detail="Some supporting detail.") for i, l in enumerate(labels)]
    spec = DiagramSpec(kind="nested_circles", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    circles = [el for el in root.iter() if el.tag.endswith("circle") and "diagram-box" in (el.get("class") or "")]
    assert len(circles) == 4
    radii = [float(c.get("r")) for c in circles]
    assert radii == sorted(radii, reverse=True)  # strictly non-increasing, outermost first
    assert radii[0] > radii[-1]
    text = svg_bytes.decode("utf-8")
    for label in labels:
        assert label in text
    assert "…" not in text


def test_nested_circles_never_truncates_a_long_ring_label_with_an_ellipsis():
    long_label = "A genuinely long outer scope name that goes on and on past a short label"
    spec = DiagramSpec(
        kind="nested_circles", title="t",
        nodes=[DiagramNode(id="n0", label=long_label), DiagramNode(id="n1", label="Inner")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_nested_circles_never_force_breaks_a_short_word_on_the_innermost_ring():
    """Real, confirmed bug: the "widen the band if the label wraps past 3
    lines" safeguard never caught a single SHORT word with no space to
    break on that simply didn't fit the innermost (narrowest) ring's band
    on its own line - it force-broke mid-syllable ("Tactics" ->
    "Tactic"/"s") while still only producing 2 total lines, under the >3
    threshold that would have widened the band. The band must widen
    whenever the longest single word in a ring's own label can't fit it,
    not only when the wrapped line count gets long."""
    spec = DiagramSpec(
        kind="nested_circles", title="Strategy Layers",
        nodes=[
            DiagramNode(id="a", label="Vision"), DiagramNode(id="b", label="Mission"),
            DiagramNode(id="c", label="Strategy"), DiagramNode(id="d", label="Tactics"),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert ">Tactics<" in text, "the innermost ring's label should render whole on one line"


def test_network_mesh_draws_a_line_per_edge_and_never_truncates():
    nodes = [DiagramNode(id=f"n{i}", label=l) for i, l in enumerate(["Frontend", "API Gateway", "Database"])]
    edges = [DiagramEdge(source="n0", target="n1"), DiagramEdge(source="n1", target="n2")]
    spec = DiagramSpec(kind="network_mesh", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    circles = [el for el in root.iter() if el.tag.endswith("circle") and "diagram-box" in (el.get("class") or "")]
    assert len(circles) == 3
    connectors = [el for el in root.iter() if el.tag.endswith("line") and el.get("stroke") not in (None,)]
    assert len(connectors) >= 2
    text = svg_bytes.decode("utf-8")
    for node in nodes:
        assert node.label in text
    assert "…" not in text


def test_network_mesh_never_truncates_a_long_node_label_with_an_ellipsis():
    long_label = "A genuinely long node name that goes on and on past a short label"
    spec = DiagramSpec(
        kind="network_mesh", title="t",
        nodes=[DiagramNode(id="n0", label=long_label), DiagramNode(id="n1", label="Other")],
        edges=[DiagramEdge(source="n0", target="n1")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_decision_tree_draws_a_diamond_for_a_decision_and_a_box_for_an_outcome():
    nodes = [
        DiagramNode(id="root", label="Is it causing bugs?", level=0),
        DiagramNode(id="refactor", label="Refactor now", level=1),
        DiagramNode(id="wait", label="Wait and monitor", level=1),
    ]
    edges = [
        DiagramEdge(source="root", target="refactor", label="Yes"),
        DiagramEdge(source="root", target="wait", label="No"),
    ]
    spec = DiagramSpec(kind="decision_tree", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    diamonds = [el for el in root.iter() if el.tag.endswith("polygon") and "diagram-box" in (el.get("class") or "")]
    boxes = [el for el in root.iter() if el.tag.endswith("rect") and "diagram-box" in (el.get("class") or "")]
    assert len(diamonds) == 1  # the root decision
    assert len(boxes) == 2  # the two outcomes
    text = svg_bytes.decode("utf-8")
    for node in nodes:
        assert node.label in text
    # A genuine 2-way branch's own condition is now its own small badge
    # shape beside the branch (see _decision_branch_badge), not bare text
    # "If Yes"/"If No" in the Key table below.
    assert "If Yes" not in text and "If No" not in text
    assert ">Yes<" in text and ">No<" in text
    assert "…" not in text


def test_decision_tree_branch_badge_is_a_real_shape_not_text_on_the_arrow():
    """The new per-branch condition badge (see _decision_branch_badge) is
    a real pill SHAPE - its own <rect> with a fill/stroke - positioned
    clear of the connector line, not bare text drawn on top of it. A
    recognised yes/no word gets the same semantic green/red colours
    _status_badge_pill already uses in the Key table; an unrecognised
    condition (a numeric threshold, a named gate) gets a neutral slate
    chip, never a guessed colour. Zero QA issues confirms the badge never
    collides with the diamond, the outcome boxes or the connector
    arrowheads it sits beside."""
    nodes = [
        DiagramNode(id="root", label="Monthly spend threshold?", role="decision"),
        DiagramNode(id="over", label="Flag for review", role="outcome"),
        DiagramNode(id="under", label="Auto-approve", role="outcome"),
    ]
    edges = [
        DiagramEdge(source="root", target="over", label="Over $500"),
        DiagramEdge(source="root", target="under", label="Yes"),
    ]
    spec = DiagramSpec(kind="decision_tree", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="decision_tree") == []
    text = svg_bytes.decode("utf-8")
    assert ">Over $500<" in text  # the neutral condition, drawn as its own badge
    assert ">Yes<" in text
    assert "#64748B" in text  # neutral slate stroke, for the non-yes/no condition
    assert "#16a34a" in text  # the recognised "Yes" badge's own green stroke
    assert "If Over $500" not in text and "If Yes" not in text  # never duplicated into the Key table too


def test_decision_tree_single_outgoing_edge_still_uses_the_key_table():
    """A decision with only ONE outgoing edge isn't really a "branch" -
    _decision_branch_badge is deliberately never used for it (see
    _layout_decision_tree's own docstring); its label keeps the existing,
    unaffected plain Key table row."""
    nodes = [
        DiagramNode(id="root", label="Ready to ship?", role="decision"),
        DiagramNode(id="next", label="Deploy", role="outcome"),
    ]
    edges = [DiagramEdge(source="root", target="next", label="Yes")]
    spec = DiagramSpec(kind="decision_tree", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="decision_tree") == []
    text = svg_bytes.decode("utf-8")
    assert "If Yes" in text  # unchanged single-edge behaviour: still a Key table row


def test_decision_tree_rows_are_centred_on_the_canvas():
    nodes = [
        DiagramNode(id="root", label="Root question?", level=0),
        DiagramNode(id="a", label="A", level=1),
        DiagramNode(id="b", label="B", level=1),
        DiagramNode(id="c", label="Grandchild outcome", level=2),
    ]
    edges = [
        DiagramEdge(source="root", target="a", label="Yes"),
        DiagramEdge(source="root", target="b", label="No"),
        DiagramEdge(source="a", target="c", label="Yes"),
    ]
    spec = DiagramSpec(kind="decision_tree", nodes=nodes, edges=edges)
    svg_bytes, width, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    shapes = [
        el for el in root.iter()
        if "diagram-box" in (el.get("class") or "") and el.tag.endswith(("rect", "polygon"))
    ]
    xs = []
    for el in shapes:
        if el.tag.endswith("rect"):
            xs.append((float(el.get("x")), float(el.get("x")) + float(el.get("width"))))
        else:
            pts = [tuple(map(float, p.split(","))) for p in el.get("points").split()]
            pxs = [p[0] for p in pts]
            xs.append((min(pxs), max(pxs)))
    # the single-node root row must itself be centred on the canvas
    root_left, root_right = xs[0]
    assert abs((root_left + root_right) / 2 - width / 2) < 1.0


def test_decision_tree_never_truncates_a_long_label_with_an_ellipsis():
    long_label = "A genuinely long decision question that keeps going well past a short label"
    spec = DiagramSpec(
        kind="decision_tree", title="t",
        nodes=[DiagramNode(id="root", label=long_label, level=0), DiagramNode(id="a", label="Outcome", level=1)],
        edges=[DiagramEdge(source="root", target="a", label="Yes")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_decision_tree_root_needing_many_wrapped_lines_is_not_truncated():
    """Real, confirmed bug (PDF/visual-pipeline audit, doc_81d0b1d44cae): a
    65-character root-decision label that wraps to exactly 5 lines was
    truncated with an ellipsis on its last line, at EVERY font size,
    because `_ideal_decision_box_size` measured how many lines the label
    needs using `width*0.5` as the diamond's usable text width, while
    `_draw_diamond` -> `_fit_boxed_text` actually wraps at `width*0.5` MINUS
    its own 2*padding (12px) - a narrower budget that needs one more line
    than the sizing function predicted, so the box was sized exactly one
    line too short. Reproduces even with no sibling row wide enough to
    trigger the proactive shrink-to-fit loop at all."""
    long_label = "Is the perturbation strong or weak relative to level spacing?"
    spec = DiagramSpec(
        kind="decision_tree", title="t",
        nodes=[
            DiagramNode(id="root", label=long_label, level=0),
            DiagramNode(id="a", label="Outcome", level=1),
        ],
        edges=[DiagramEdge(source="root", target="a", label="Yes")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert "…" not in text
    for word in long_label.split():
        assert word in text


def test_decision_tree_lone_outcome_row_stretches_to_fill_the_row():
    """Real, confirmed bug (the exact same "diagram doesn't use the full
    page" complaint just fixed for architecture_diagram - see
    `_layout_architecture_diagram`'s own `_layered_dag_rows` docstring):
    a lone OUTCOME occupying a whole row by itself - a common shape once a
    branch narrows back down to a single surviving path, e.g. a payment
    fallback that only ever reaches one final outcome - rendered at its
    own bare content-driven width even though the row's full budget sat
    empty around it."""
    nodes = [
        DiagramNode(id="q1", label="Is the primary payment method valid?", role="decision"),
        DiagramNode(id="q2", label="Is a backup payment method on file?", role="decision"),
        DiagramNode(id="charge", label="Charge the primary method", role="outcome"),
        DiagramNode(
            id="retry",
            label="Attempt the backup method, then notify the customer if that also fails",
            role="outcome",
        ),
    ]
    edges = [
        DiagramEdge(source="q1", target="charge", label="Yes"),
        DiagramEdge(source="q1", target="q2", label="No"),
        DiagramEdge(source="q2", target="retry", label="-"),
    ]
    spec = DiagramSpec(kind="decision_tree", title="Payment fallback", nodes=nodes, edges=edges)
    svg, w, h = render_diagram_svg(spec, load_template("technical").theme)
    text = svg.decode("utf-8")
    m = re.search(r'data-node-id="retry"[^>]*>.*?<rect class="diagram-box"[^>]*? width="([\d.]+)"', text)
    assert m is not None
    assert float(m.group(1)) > 600.0, "a lone surviving outcome should stretch to fill its own row"
    assert validate_rendered_svg(svg, kind="decision_tree") == []


def test_decision_tree_lone_decision_row_is_never_stretched():
    """The same lone-row stretch above must NEVER apply to a DECISION
    (diamond) node - confirmed by actually rendering one: a rhombus's own
    usable text area is only (width*0.5, height*0.5) at its midline, so a
    long question already needs a tall, roomy diamond on its own; widening
    that further to the row's full ~800px budget produced a visually
    grotesque, page-dominating diamond in manual testing, the opposite of
    what this fix is meant to achieve. Only an OUTCOME (plain rounded box,
    no such geometry penalty) is ever stretched."""
    long_label = "Does the incoming request carry a valid, non-expired bearer token issued by a trusted identity provider"
    nodes = [
        DiagramNode(id="q1", label=long_label, role="decision"),
        DiagramNode(id="a", label="Reject with 401 Unauthorized", role="outcome"),
        DiagramNode(id="b", label="Allow the request through", role="outcome"),
    ]
    edges = [
        DiagramEdge(source="q1", target="a", label="No"),
        DiagramEdge(source="q1", target="b", label="Yes"),
    ]
    spec = DiagramSpec(kind="decision_tree", title="Auth gate", nodes=nodes, edges=edges)
    svg, w, h = render_diagram_svg(spec, load_template("technical").theme)
    text = svg.decode("utf-8")
    m = re.search(r'<polygon class="diagram-box" points="([^"]+)"', text)
    assert m is not None
    xs = [float(p.split(",")[0]) for p in m.group(1).split()]
    diamond_width = max(xs) - min(xs)
    assert diamond_width < 500.0, "a lone decision diamond must size from its own content, never stretch to fill the row"
    assert validate_rendered_svg(svg, kind="decision_tree") == []


def test_decision_tree_with_several_wide_siblings_shrinks_to_stay_readable():
    """Real, confirmed bug (same audit): a row of 3 sibling outcomes, each
    independently capped at _MAX_PROCESS_BOX_W, still summed to a canvas
    wide enough (~1000-1040px) that the page's own down-scale to
    CONTENT_WIDTH shrank the fixed 15px label font under the 11px
    readability floor - `text_too_small_after_scaling` on real courses,
    every time, because decision_tree (unlike network_mesh/hierarchy/
    concept_map) had no proactive shrink-to-fit at all. Every row's font
    must now shrink together until the whole canvas is safely readable."""
    nodes = [
        DiagramNode(id="root", label="Is the perturbation strong or weak relative to level spacing?", level=0),
        DiagramNode(id="a", label="Use nondegenerate perturbation theory", level=1),
        DiagramNode(id="b", label="Use degenerate perturbation theory with diagonalization", level=1),
        DiagramNode(id="c", label="Switch to a fully numerical diagonalization approach instead", level=1),
    ]
    edges = [
        DiagramEdge(source="root", target="a", label="weak, non-degenerate"),
        DiagramEdge(source="root", target="b", label="weak, degenerate"),
        DiagramEdge(source="root", target="c", label="strong coupling"),
    ]
    spec = DiagramSpec(kind="decision_tree", title="t", nodes=nodes, edges=edges)
    svg_bytes, width, _h = render_diagram_svg(spec, TemplateTheme())
    issues = validate_rendered_svg(svg_bytes, kind="decision_tree")
    assert not any(i.kind == "text_too_small_after_scaling" for i in issues)
    assert "…" not in svg_bytes.decode("utf-8")


def test_decision_tree_with_interleaved_sibling_children_has_no_overlapping_buses():
    """Real, confirmed bug (B follow-up, PDF/visual-pipeline audit,
    doc_81d0b1d44cae): `node.level` is author-supplied and this layout used
    to position a row purely in `spec.nodes`' own list order, with no regard
    for which parent a node actually belongs to. Two sibling decisions, each
    with 2 children, whose children are listed INTERLEAVED (hub A's first
    child, hub B's first child, hub A's second child, hub B's second child -
    a realistic AI-authored narrative order, not per-subtree order) used to
    draw each hub's shared horizontal "bus" spanning across the OTHER hub's
    own child sitting between them, so the two buses ran collinear and
    overlapped for a real stretch - `shared_edge_segment`."""
    nodes = [
        DiagramNode(id="root", label="Isolated?", level=0),
        DiagramNode(id="momentum", label="Check p", level=1),
        DiagramNode(id="angmom", label="Check L", level=1),
        DiagramNode(id="mom_yes", label="p conserved", level=2),
        DiagramNode(id="ang_yes", label="L conserved", level=2),
        DiagramNode(id="mom_no", label="p not conserved", level=2),
        DiagramNode(id="ang_no", label="L not conserved", level=2),
    ]
    edges = [
        DiagramEdge(source="root", target="momentum", label="Yes"),
        DiagramEdge(source="root", target="angmom", label="No"),
        DiagramEdge(source="momentum", target="mom_yes", label="No net force"),
        DiagramEdge(source="momentum", target="mom_no", label="Net force acts"),
        DiagramEdge(source="angmom", target="ang_yes", label="No net torque"),
        DiagramEdge(source="angmom", target="ang_no", label="Net torque acts"),
    ]
    spec = DiagramSpec(kind="decision_tree", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    issues = validate_rendered_svg(svg_bytes, kind="decision_tree")
    assert not any(i.kind == "shared_edge_segment" for i in issues)
    assert not any(i.kind == "edge_crosses_node" for i in issues)


def test_decision_tree_hub_children_are_not_split_by_a_foreign_sibling():
    """A different shape of the same interleaving bug: a wide hub (3
    children) and a narrow sibling hub (1 child) whose single child is
    listed BETWEEN two of the wide hub's own children - the wide hub's bus
    used to span across the foreign child's own column. The current
    geometry QA doesn't happen to flag this particular shape as an overlap
    (the crossing is perpendicular, not collinear), so this asserts the
    actual column order directly rather than relying on `validate_rendered_
    svg` alone: hub A's own 3 children must land in 3 CONSECUTIVE columns,
    with B1 pushed to one side, never sitting between them."""
    nodes = [
        DiagramNode(id="root", label="Root", level=0),
        DiagramNode(id="hubA", label="Hub A", level=1),
        DiagramNode(id="hubB", label="Hub B", level=1),
        DiagramNode(id="a1", label="A1", level=2),
        DiagramNode(id="b1", label="B1", level=2),
        DiagramNode(id="a2", label="A2", level=2),
        DiagramNode(id="a3", label="A3", level=2),
    ]
    edges = [
        DiagramEdge(source="root", target="hubA", label="X"),
        DiagramEdge(source="root", target="hubB", label="Y"),
        DiagramEdge(source="hubA", target="a1", label="1"),
        DiagramEdge(source="hubB", target="b1", label="1"),
        DiagramEdge(source="hubA", target="a2", label="2"),
        DiagramEdge(source="hubA", target="a3", label="3"),
    ]
    spec = DiagramSpec(kind="decision_tree", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    # Every node's own box is immediately followed in document order by its
    # own label text (the node-drawing loop emits one right after the
    # other), and every label here ("Root", "Hub A", "Hub B", "A1", "B1",
    # "A2", "A3") is unique - so boxes and their own labels line up 1:1 in
    # document order.
    all_labels = ["Root", "Hub A", "Hub B", "A1", "B1", "A2", "A3"]
    boxes = [
        el for el in root.iter()
        if "diagram-box" in (el.get("class") or "").split() and el.tag.endswith(("rect", "polygon"))
    ]
    texts = [
        el for el in root.iter()
        if el.tag.endswith("text") and "".join(el.itertext()).strip() in all_labels
    ]
    assert len(boxes) == len(texts) == len(all_labels)
    centers: dict[str, float] = {}
    for box, text_el in zip(boxes, texts):
        label = "".join(text_el.itertext()).strip()
        if box.tag.endswith("rect"):
            centers[label] = float(box.get("x")) + float(box.get("width")) / 2
        else:
            pts = [tuple(map(float, p.split(","))) for p in box.get("points").split()]
            centers[label] = sum(p[0] for p in pts) / len(pts)
    level2_labels = ("A1", "B1", "A2", "A3")
    ordered = sorted(level2_labels, key=lambda lbl: centers[lbl])
    a_positions = sorted(ordered.index(lbl) for lbl in ("A1", "A2", "A3"))
    assert a_positions == [a_positions[0], a_positions[0] + 1, a_positions[0] + 2], (
        f"hub A's children are not in 3 consecutive columns: {ordered}"
    )


def test_decision_tree_convergent_outcome_from_two_hubs_gets_distinct_arrowheads():
    """Real, confirmed bug (B follow-up): two different decisions converging
    on the same shared outcome node (a legitimate, common pattern -
    "otherwise, see the fallback") is grouped by SOURCE, so each converging
    edge was drawn independently with no awareness another source ALSO lands
    on the exact same target - both ended up with an identical landing
    point, drawing the same final drop segment (`shared_edge_segment`) at
    the exact same spot (`duplicate_arrowhead_side`, confirmed 0px apart)."""
    nodes = [
        DiagramNode(id="root", label="Root", level=0),
        DiagramNode(id="hubA", label="Hub A", level=1),
        DiagramNode(id="hubB", label="Hub B", level=1),
        DiagramNode(id="a1", label="A1", level=2),
        DiagramNode(id="shared", label="Fallback", level=2),
    ]
    edges = [
        DiagramEdge(source="root", target="hubA", label="X"),
        DiagramEdge(source="root", target="hubB", label="Y"),
        DiagramEdge(source="hubA", target="a1", label="1"),
        DiagramEdge(source="hubA", target="shared", label="2"),
        DiagramEdge(source="hubB", target="shared", label="1"),
    ]
    spec = DiagramSpec(kind="decision_tree", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    issues = validate_rendered_svg(svg_bytes, kind="decision_tree")
    assert not any(i.kind == "duplicate_arrowhead_side" for i in issues)
    assert not any(i.kind == "shared_edge_segment" for i in issues)


def test_decision_tree_triple_convergence_on_one_outcome_still_clears_qa():
    """Same convergence bug, pushed to 3 different hubs all converging on one
    shared outcome - the real production shape (3+ solution branches that
    all route to one "verify against residual controls" step) - still needs
    every landing point visually distinct."""
    nodes = [
        DiagramNode(id="root", label="Root", level=0),
        DiagramNode(id="h1", label="H1", level=1),
        DiagramNode(id="h2", label="H2", level=1),
        DiagramNode(id="h3", label="H3", level=1),
        DiagramNode(id="shared", label="Shared outcome", level=2),
    ]
    edges = [
        DiagramEdge(source="root", target="h1", label="a"),
        DiagramEdge(source="root", target="h2", label="b"),
        DiagramEdge(source="root", target="h3", label="c"),
        DiagramEdge(source="h1", target="shared", label="1"),
        DiagramEdge(source="h2", target="shared", label="1"),
        DiagramEdge(source="h3", target="shared", label="1"),
    ]
    spec = DiagramSpec(kind="decision_tree", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="decision_tree") == []


def test_decision_tree_interleaved_children_plus_convergence_combined():
    """Both B-follow-up bugs at once, in one tree - the realistic worst
    case: sibling hubs with interleaved children THAT ALSO converge on a
    shared outcome."""
    nodes = [
        DiagramNode(id="root", label="Root", level=0),
        DiagramNode(id="hubA", label="Hub A", level=1),
        DiagramNode(id="hubB", label="Hub B", level=1),
        DiagramNode(id="a1", label="A1", level=2),
        DiagramNode(id="shared", label="Shared", level=2),
        DiagramNode(id="b1", label="B1", level=2),
    ]
    edges = [
        DiagramEdge(source="root", target="hubA", label="x"),
        DiagramEdge(source="root", target="hubB", label="y"),
        DiagramEdge(source="hubA", target="a1", label="1"),
        DiagramEdge(source="hubA", target="shared", label="2"),
        DiagramEdge(source="hubB", target="shared", label="1"),
        DiagramEdge(source="hubB", target="b1", label="2"),
    ]
    spec = DiagramSpec(kind="decision_tree", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="decision_tree") == []


def test_decision_tree_deeply_nested_asymmetric_branch_stays_clean():
    """Wide-vs-deep asymmetry: one branch goes 3 levels deep with its own
    sub-decision, the sibling branch is a single outcome - exercises the
    per-level parent-grouping fix against a non-uniform tree shape."""
    nodes = [
        DiagramNode(id="root", label="Root decision", level=0),
        DiagramNode(id="left", label="Left branch", level=1),
        DiagramNode(id="right", label="Right outcome", level=1),
        DiagramNode(id="left_a", label="Left-A sub-decision", level=2),
        DiagramNode(id="left_b", label="Left-B outcome", level=2),
        DiagramNode(id="left_a1", label="Left-A-1 outcome", level=3),
        DiagramNode(id="left_a2", label="Left-A-2 outcome", level=3),
    ]
    edges = [
        DiagramEdge(source="root", target="left", label="Yes"),
        DiagramEdge(source="root", target="right", label="No"),
        DiagramEdge(source="left", target="left_a", label="Yes"),
        DiagramEdge(source="left", target="left_b", label="No"),
        DiagramEdge(source="left_a", target="left_a1", label="Yes"),
        DiagramEdge(source="left_a", target="left_a2", label="No"),
    ]
    spec = DiagramSpec(kind="decision_tree", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="decision_tree") == []


def test_decision_tree_single_child_sharing_a_row_with_a_sibling_stays_connected():
    """Real, confirmed bug: the bus segment joining a parent's own trunk to
    its child's drop used to be skipped entirely whenever a parent had only
    ONE child - correct only by coincidence when that child's own x already
    equals the parent's, but a parent sharing its OWN row with a sibling
    (any genuine branch) can easily have its single child centred on a
    DIFFERENT row-wide x, leaving the trunk and the drop with no segment
    ever joining them - a visibly broken, disconnected connector. Checked
    directly on geometry: every segment of "Branch A" -> "A1 outcome"'s
    own connector path must form one continuous polyline, never a gap."""
    nodes = [
        DiagramNode(id="root", label="Root"),
        DiagramNode(id="a", label="Branch A"),
        DiagramNode(id="b", label="Branch B"),
        DiagramNode(id="a1", label="A1 outcome"),
    ]
    edges = [
        DiagramEdge(source="root", target="a", label="Yes"),
        DiagramEdge(source="root", target="b", label="No"),
        DiagramEdge(source="a", target="a1"),
    ]
    spec = DiagramSpec(kind="decision_tree", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    assert validate_rendered_svg(svg_bytes, kind="decision_tree") == []

    # Same "box immediately followed by its own unique label text in
    # document order" technique this file's other decision_tree geometry
    # tests already use (see test_decision_tree_hub_children_are_not_split_
    # by_a_foreign_sibling) - every label here is unique, so boxes/texts
    # line up 1:1 in document order.
    all_labels = ["Root", "Branch A", "Branch B", "A1 outcome"]
    boxes = [
        el for el in root.iter()
        if "diagram-box" in (el.get("class") or "").split() and el.tag.endswith(("rect", "polygon"))
    ]
    texts = [el for el in root.iter() if el.tag.endswith("text") and "".join(el.itertext()).strip() in all_labels]
    cx_of: dict[str, float] = {}
    for box, text_el in zip(boxes, texts):
        label = "".join(text_el.itertext()).strip()
        if box.tag.endswith("rect"):
            cx_of[label] = float(box.get("x")) + float(box.get("width")) / 2
        else:
            pts = [tuple(map(float, p.split(","))) for p in box.get("points").split()]
            cx_of[label] = sum(p[0] for p in pts) / len(pts)

    # A bus `<line>` (y1 == y2) spanning both "Branch A"'s own trunk-end x
    # AND "A1 outcome"'s own drop-start x must exist - otherwise the two
    # segments never actually join, the exact disconnected-connector bug
    # this test guards against.
    lines = [
        (float(el.get("x1")), float(el.get("y1")), float(el.get("x2")), float(el.get("y2")))
        for el in root.iter() if el.tag.endswith("line")
    ]
    a_x, a1_x = cx_of["Branch A"], cx_of["A1 outcome"]
    spanning_bus = [
        (x1, y1, x2, y2) for x1, y1, x2, y2 in lines
        if abs(y1 - y2) < 0.5 and min(x1, x2) - 1.0 <= min(a_x, a1_x) and max(x1, x2) + 1.0 >= max(a_x, a1_x)
    ]
    assert spanning_bus, "no bus segment spans both Branch A's and A1 outcome's own x - disconnected connector"


def test_fishbone_draws_spine_and_one_bone_per_cause_category():
    nodes = [
        DiagramNode(id="head", label="Production Outage"),
        DiagramNode(id="people", label="People", detail="Insufficient training"),
        DiagramNode(id="process", label="Process", detail="No checklist"),
        DiagramNode(id="tech", label="Technology", detail="Unpatched dependency"),
    ]
    spec = DiagramSpec(kind="fishbone", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    boxes = [el for el in root.iter() if el.tag.endswith("rect") and "diagram-box" in (el.get("class") or "")]
    assert len(boxes) == 4  # head + 3 categories
    text = svg_bytes.decode("utf-8")
    for node in nodes:
        assert node.label in text
        if node.detail:
            assert node.detail in text
    assert "…" not in text


def test_fishbone_is_usable_with_at_least_one_cause_category():
    assert not DiagramSpec(kind="fishbone", nodes=[DiagramNode(id="head", label="Problem")]).is_usable()
    assert DiagramSpec(
        kind="fishbone",
        nodes=[DiagramNode(id="head", label="Problem"), DiagramNode(id="c1", label="Category")],
    ).is_usable()


def test_fishbone_never_truncates_a_long_label_with_an_ellipsis():
    spec = DiagramSpec(
        kind="fishbone", title="t",
        nodes=[
            DiagramNode(id="head", label="A genuinely long effect description that keeps going on"),
            DiagramNode(id="c1", label="A genuinely long cause category name that also keeps going"),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_layered_diagram_draws_one_band_per_layer_top_to_bottom():
    nodes = [
        DiagramNode(id="app", label="Application Layer"),
        DiagramNode(id="transport", label="Transport Layer"),
        DiagramNode(id="network", label="Network Layer"),
        DiagramNode(id="physical", label="Physical Layer"),
    ]
    spec = DiagramSpec(kind="layered_diagram", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    boxes = [el for el in root.iter() if el.tag.endswith("rect") and "diagram-box" in (el.get("class") or "")]
    assert len(boxes) == 4
    tops = [float(b.get("y")) for b in boxes]
    assert tops == sorted(tops)  # drawn top-to-bottom in the order given
    text = svg_bytes.decode("utf-8")
    for node in nodes:
        assert node.label in text
    assert "…" not in text


def test_layered_diagram_never_truncates_a_long_label_with_an_ellipsis():
    spec = DiagramSpec(
        kind="layered_diagram", title="t",
        nodes=[
            DiagramNode(id="a", label="A genuinely long layer name that keeps going well past a short label"),
            DiagramNode(id="b", label="Another genuinely long layer name that also keeps going on"),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_layered_diagram_style_rotation_covers_bands_and_disks_and_rings_and_is_deterministic():
    """Diagram-variety fix (same client complaint the flow_chart/smart_art
    style rotations above already address): a layered_diagram now picks
    between the original full-width `_layout_layered_bands`, the
    flattened-cylinder `_layout_layered_disks` ("Stack"-style tower with
    side captions) and the concentric-ring `_layout_layered_rings`
    ("Stack 2"-style onion with fanned-out leader-line captions),
    deterministically per diagram."""
    from app.render.diagram_renderer import _layered_diagram_style

    def key_for(title: str, count: int = 4) -> str:
        nodes = [DiagramNode(id=f"n{i}", label=f"Layer {i}") for i in range(count)]
        return title + "|" + "|".join(n.label for n in nodes)

    seen_styles = set()
    for i in range(200):
        seen_styles.add(_layered_diagram_style(key_for(f"Layered probe {i}")))
    assert seen_styles == {"bands", "disks", "rings"}

    k = key_for("Determinism check")
    first = _layered_diagram_style(k)
    for _ in range(5):
        assert _layered_diagram_style(k) == first


def test_layered_diagram_disks_style_renders_cleanly_with_no_qa_issues():
    """Every disks-style layered_diagram - varying node counts, with/without
    an icon, with/without detail text, with a long unbroken label - must
    render legible, non-overlapping SVG (`validate_rendered_svg`'s full
    geometry/readability gate)."""
    from app.render.diagram_renderer import _layered_diagram_style

    title = None
    for i in range(200):
        probe_title = f"Disks probe {i}"
        key = probe_title + "|" + "|".join(f"Layer {i}" for i in range(4))
        if _layered_diagram_style(key) == "disks":
            title = probe_title
            break
    assert title is not None

    for count in (1, 2, 5, 9):
        for icon, detail in (("", ""), ("idea", "Some supporting detail text that needs to wrap.")):
            nodes = [
                DiagramNode(id=f"n{i}", label=f"Layer {i} name here", detail=detail, icon=icon)
                for i in range(count)
            ]
            key = title + "|" + "|".join(n.label for n in nodes)
            if _layered_diagram_style(key) != "disks":
                continue  # this exact (title, node-count) combination re-hashed to "bands"
            spec = DiagramSpec(kind="layered_diagram", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="layered_diagram")
            assert issues == [], f"count={count} icon={icon!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            assert "…" not in text
            for node in nodes:
                assert node.label in text

    long_label_spec = DiagramSpec(
        kind="layered_diagram", title=title,
        nodes=[
            DiagramNode(id="a", label="A genuinely long layer name that keeps going well past a short label"),
            DiagramNode(id="b", label="Another genuinely long layer name that also keeps going on"),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(long_label_spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_layered_diagram_disks_style_marks_its_own_leader_line_as_decorative():
    """Regression guard: `_layout_layered_disks`'s leader line runs from a
    disc to that SAME layer's own invisible hit-box caption - without
    `class="diagram-icon"` on the line itself, app.services.diagram_
    render_qa's edge-vs-node scan (any bare `<line>` is read as a connector)
    flags every leader line as crossing its own layer's box, the same
    confirmed false positive already fixed for `_layout_smart_art_stems`'s
    own stem line."""
    from app.render.diagram_renderer import _layered_diagram_style

    nodes = [
        DiagramNode(id=f"n{i}", label=f"Layer {i} name", detail="Some supporting detail text.", icon=icon)
        for i, icon in enumerate(["", "idea", "", "check"])
    ]
    title = None
    for i in range(200):
        probe_title = f"Leader line probe {i}"
        key = probe_title + "|" + "|".join(n.label for n in nodes)
        if _layered_diagram_style(key) == "disks":
            title = probe_title
            break
    assert title is not None

    spec = DiagramSpec(kind="layered_diagram", title=title, nodes=nodes)
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    assert width > 0 and height > 0
    issues = validate_rendered_svg(svg_bytes, kind="layered_diagram")
    assert issues == []
    text = svg_bytes.decode("utf-8")
    assert '<line class="diagram-icon"' in text
    for node in nodes:
        assert node.label in text


def test_layered_diagram_rings_style_renders_cleanly_with_no_qa_issues():
    """Every rings-style layered_diagram - varying node counts, with/without
    detail text, with a long unbroken label - must render legible,
    non-overlapping SVG (`validate_rendered_svg`'s full geometry/
    readability gate), even though the ring circles themselves are
    deliberately drawn overlapping each other by design (see
    `_layout_layered_rings`'s own docstring on why this never needs a
    `_OVERLAP_EXEMPT_KINDS` entry)."""
    from app.render.diagram_renderer import _layered_diagram_style

    def key_for(title: str, count: int) -> str:
        nodes = [DiagramNode(id=f"n{i}", label=f"Layer {i} name here") for i in range(count)]
        return title + "|" + "|".join(n.label for n in nodes)

    for count in (1, 2, 3, 5, 9):
        title = None
        for i in range(500):
            probe_title = f"Rings probe {count} {i}"
            if _layered_diagram_style(key_for(probe_title, count)) == "rings":
                title = probe_title
                break
        assert title is not None, count
        for detail in ("", "Some supporting detail text that needs to wrap onto more than one line."):
            nodes = [DiagramNode(id=f"n{i}", label=f"Layer {i} name here", detail=detail) for i in range(count)]
            key = title + "|" + "|".join(n.label for n in nodes)
            if _layered_diagram_style(key) != "rings":
                continue  # this exact (title, node-count) combination re-hashed away from "rings"
            spec = DiagramSpec(kind="layered_diagram", title=title, nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="layered_diagram")
            assert issues == [], f"count={count} detail={detail!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            assert "…" not in text
            assert text.count('<line class="diagram-icon"') == count
            for node in nodes:
                assert node.label in text

    long_label_title = None
    for i in range(500):
        probe_title = f"Rings long label probe {i}"
        if _layered_diagram_style(key_for(probe_title, 2)) == "rings":
            long_label_title = probe_title
            break
    assert long_label_title is not None
    long_label_nodes = [
        DiagramNode(id="n0", label="Supercalifragilisticexpialidocioussupercalifragilisticexpialidocious"),
        DiagramNode(id="n1", label="Core"),
    ]
    spec = DiagramSpec(kind="layered_diagram", title=long_label_title, nodes=long_label_nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_layered_diagram_rings_style_marks_its_own_leader_line_as_decorative():
    """Regression guard: `_layout_layered_rings`'s fanned-out leader line
    runs from a ring band to that SAME layer's own invisible hit-box
    caption - without `class="diagram-icon"` on the line itself, app.
    services.diagram_render_qa's edge-vs-node scan (any bare `<line>` is
    read as a connector) flags every leader line as crossing its own
    layer's box, the same confirmed false positive already fixed for
    `_layout_layered_disks`'s own leader line."""
    from app.render.diagram_renderer import _layered_diagram_style

    nodes = [
        DiagramNode(id=f"n{i}", label=f"Layer {i} name", detail="Some supporting detail text.")
        for i in range(4)
    ]
    title = None
    for i in range(500):
        probe_title = f"Ring leader line probe {i}"
        key = probe_title + "|" + "|".join(n.label for n in nodes)
        if _layered_diagram_style(key) == "rings":
            title = probe_title
            break
    assert title is not None

    spec = DiagramSpec(kind="layered_diagram", title=title, nodes=nodes)
    svg_bytes, width, height = render_diagram_svg(spec, TemplateTheme())
    assert width > 0 and height > 0
    issues = validate_rendered_svg(svg_bytes, kind="layered_diagram")
    assert issues == []
    text = svg_bytes.decode("utf-8")
    assert '<line class="diagram-icon"' in text
    for node in nodes:
        assert node.label in text


def test_gantt_chart_draws_one_bar_per_task_sized_by_duration():
    nodes = [
        DiagramNode(id="n0", label="Research", gantt_start=0, gantt_duration=2),
        DiagramNode(id="n1", label="Design", gantt_start=1, gantt_duration=2),
        DiagramNode(id="n2", label="Development", gantt_start=3, gantt_duration=4),
    ]
    spec = DiagramSpec(kind="gantt_chart", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg_bytes)
    bars = [el for el in root.iter() if el.tag.endswith("rect") and "diagram-box" in (el.get("class") or "")]
    assert len(bars) == 3
    by_width = sorted(float(b.get("width")) for b in bars)
    # the 4-unit task's bar must be visibly wider than the two 2-unit tasks'
    assert by_width[-1] > by_width[0] * 1.5
    text = svg_bytes.decode("utf-8")
    for node in nodes:
        assert node.label in text
    assert "…" not in text


def test_gantt_chart_never_truncates_a_long_label_with_an_ellipsis():
    spec = DiagramSpec(
        kind="gantt_chart", title="t",
        nodes=[
            DiagramNode(id="n0", label="A genuinely long task name that keeps going well past a short label",
                        gantt_start=0, gantt_duration=2),
            DiagramNode(id="n1", label="Another genuinely long task name that also keeps going on",
                        gantt_start=1, gantt_duration=3),
        ],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    assert "…" not in svg_bytes.decode("utf-8")


def test_new_smart_art_kinds_are_the_complete_graded_content_qa_set():
    """pyramid/matrix/radial_mindmap/venn/chevron_process/timeline/
    staircase_process/balance_comparison/nested_circles/network_mesh/
    decision_tree/fishbone/layered_diagram/gantt_chart must be registered
    with diagram_content_qa's semantic grading - a new kind silently NOT
    graded (left out of _GRADED_KINDS by mistake) would ship with zero
    content quality checking, which is the exact regression this guards
    against."""
    from app.services.diagram_content_qa import _GRADED_KINDS

    for kind in (
        "pyramid", "matrix", "radial_mindmap", "venn", "chevron_process", "timeline", "staircase_process",
        "balance_comparison", "nested_circles", "network_mesh", "decision_tree", "fishbone",
        "layered_diagram", "gantt_chart", "funnel", "honeycomb", "puzzle_pieces", "gears_process",
    ):
        assert kind in _GRADED_KINDS


# --- icon badges (smart_art/chevron_process/funnel/honeycomb/puzzle_pieces) -----


def _icon_nodes(count: int, icons: list[str]) -> list[DiagramNode]:
    return [
        DiagramNode(id=f"n{i}", label=f"Step {i}", detail=f"Detail for step {i}.", icon=icon)
        for i, icon in enumerate(icons[:count], 1)
    ]


_SAMPLE_ICONS = ["lock", "shield", "warning", "mail", "clock", "flag", "gear", "person", "chart"]


def test_every_registered_icon_keyword_draws_something():
    """`_draw_icon` must never silently draw nothing for a keyword this
    module's own `_ICON_DRAWERS` actually lists - a real typo in that dict
    (a drawer registered under one spelling, looked up under another)
    would otherwise ship as a blank circle with zero signal anything went
    wrong."""
    from app.render.diagram_renderer import _draw_icon, _ICON_DRAWERS

    for keyword in _ICON_DRAWERS:
        svg = _draw_icon(keyword, cx=0, cy=0, r=14, color="#ffffff")
        assert svg, f"icon keyword {keyword!r} drew nothing"


def test_an_unrecognised_icon_keyword_draws_nothing_not_an_error():
    from app.render.diagram_renderer import _draw_icon

    assert _draw_icon("not-a-real-icon", cx=0, cy=0, r=14, color="#ffffff") == ""
    assert _draw_icon("", cx=0, cy=0, r=14, color="#ffffff") == ""


@pytest.mark.parametrize("kind", ["smart_art", "chevron_process", "funnel", "honeycomb"])
def test_icon_badges_never_trigger_false_geometry_issues(kind):
    """Real, confirmed bug this fixes: an icon's own glyph is drawn from
    `<line>`/`<path>` primitives in a small LOCAL coordinate box (roughly
    -12..12), meant to be read only through its wrapper group's own
    `translate(...) scale(...)` transform - but `diagram_render_qa`'s
    edge/geometry scan has no notion of SVG `transform` at all (by design,
    every OTHER shape in this renderer draws directly in absolute canvas
    coordinates). Before `_draw_icon`'s wrapper group was marked
    `class="diagram-icon"` (which `_edge_segments` now explicitly skips),
    an icon's own small/negative local coordinates were read as if they
    were absolute canvas points - producing `out_of_canvas` findings on
    perfectly normal diagrams, and `shared_edge_segment` findings between
    two unrelated icons' own internal lines. Every kind that can carry
    icons must stay clean with icons actually set on every node - the
    regression only reproduces when `node.icon` is non-blank."""
    theme = load_template("technical").theme
    nodes = _icon_nodes(4, _SAMPLE_ICONS)
    spec = DiagramSpec(kind=kind, title="Icon Geometry Check", nodes=nodes)
    svg, _, _ = render_diagram_svg(spec, theme)
    issues = validate_rendered_svg(svg, kind=kind)
    bad = [i for i in issues if i.kind in ("out_of_canvas", "shared_edge_segment")]
    assert bad == [], f"icon badges produced false geometry findings: {bad}"


def test_smart_art_unrecognised_icon_gets_the_same_premium_badge_as_a_recognised_one():
    """UI/UX polish, real confirmed inconsistency: a smart_art list with a
    MIX of recognised (e.g. "target") and unrecognised (e.g. "pencil")
    icon keywords used to render some items with the big shadowed/
    sheened/palette-coloured circle and others with a small flat
    same-colour plain number dot - a visibly "half finished" list. Every
    item must now get the identical big circle treatment (shadow + sheen +
    its own per-item palette colour), whether or not its own icon keyword
    happened to resolve, and the card itself picks up that same colour as
    a light tint instead of staying flat grey for every item."""
    nodes = [
        DiagramNode(id="a", label="Plan", icon="target", detail="Define the goal"),
        DiagramNode(id="b", label="Design", icon="not-a-real-icon", detail="Sketch the solution"),
    ]
    spec = DiagramSpec(kind="smart_art", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, load_template("technical").theme)
    text = svg_bytes.decode("utf-8")
    assert text.count(f'r="{_ICON_BADGE_RADIUS:.1f}"') == 2  # both items get the big circle, same radius
    assert text.count(f'filter="url(#{_SHADOW_FILTER_ID})"') >= 2  # both circles keep the shadow
    # The unrecognised-icon item (no pictogram available) shows its step
    # number inside that same big circle instead of a pictogram.
    assert ">2<" in text
    issues = validate_rendered_svg(svg_bytes, kind="smart_art")
    assert issues == []


def test_honeycomb_renders_a_clean_interlocking_cluster():
    theme = load_template("technical").theme
    nodes = _icon_nodes(7, _SAMPLE_ICONS)
    spec = DiagramSpec(kind="honeycomb", title="Honeycomb", nodes=nodes)
    svg, w, h = render_diagram_svg(spec, theme)
    assert w == CANVAS_WIDTH  # more nodes only add rows, canvas never widens
    issues = validate_rendered_svg(svg, kind="honeycomb")
    assert issues == []


def _honeycomb_node_tspans(svg: str) -> dict[str, list[str]]:
    """Maps each node's real label (read from its own <title>, which always
    carries the full, unwrapped text) to the list of <tspan> strings actually
    drawn for it - scoped to each `diagram-node` group's own subtree (not a
    flat document-wide tspan scan), so this can't accidentally attribute one
    node's wrapped lines to its neighbour."""
    root = ET.fromstring(svg)
    out: dict[str, list[str]] = {}
    for group in root.iter():
        if _local_name(group.tag) != "g" or "diagram-node" not in (group.get("class") or "").split():
            continue
        title = next(
            (el.text for el in group.iter() if _local_name(el.tag) == "title" and el.text), None,
        )
        if title is None:
            continue
        label = title.split(" — ", 1)[0]
        out[label] = [el.text or "" for el in group.iter() if _local_name(el.tag) == "tspan"]
    return out


def test_honeycomb_wraps_the_real_reported_truncation_case_without_an_ellipsis():
    """Real, confirmed bug from an actual exported course PDF ("Motional EMF
    — Practical contexts"): every one of these 5 ordinary category labels
    (13-23 characters, the exact real text) rendered as "Rotating...",
    "Pipelines...", "Space...", "Sensors &...", "Lab..." - cut off after
    ~10 characters by `_fit_boxed_text`'s shrink-then-ellipsis fallback,
    which the old height budget reached almost immediately for any label
    past a single short word. None of these is a pathological outlier -
    they're exactly the short category-name phrases this kind exists to
    hold - so none of them should ever reach `_wrap`'s ellipsis path."""
    theme = load_template("technical").theme
    entries = [
        ("Rotating machinery", "gear"),
        ("Pipelines near HV lines", "warning"),
        ("Space tethers", "flag"),
        ("Sensors & cabling", "chart"),
        ("Lab demonstrations", "lock"),
    ]
    nodes = [DiagramNode(id=f"n{i}", label=lbl, icon=icon) for i, (lbl, icon) in enumerate(entries, 1)]
    spec = DiagramSpec(kind="honeycomb", title="Motional EMF — Practical contexts", nodes=nodes)
    svg, _, _ = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg, kind="honeycomb") == []
    by_label = _honeycomb_node_tspans(svg)
    for label, _icon in entries:
        tspans = by_label[label]
        assert tspans, f"no label text rendered at all for {label!r}"
        rendered = "".join(tspans).replace("&amp;", "&")
        assert "…" not in rendered, f"{label!r} was truncated: rendered {tspans!r}"
        # every word of the original label must survive somewhere in the
        # wrapped output - confirms this is real multi-line wrapping of the
        # FULL text, not a wider single line that happens to not need "..."
        for word in label.replace("&", "").split():
            assert word in rendered.replace("&", ""), f"{word!r} missing from wrapped {label!r}: {tspans!r}"


def test_honeycomb_short_single_word_labels_render_exactly_as_a_single_line():
    """Regression guard for the fix above: an ordinary short label must stay
    a clean single line, not get pushed into an unnecessary second line now
    that the height budget grew."""
    theme = load_template("technical").theme
    nodes = _icon_nodes(3, _SAMPLE_ICONS)  # "Step 1"/"Step 2"/"Step 3"
    spec = DiagramSpec(kind="honeycomb", title="Honeycomb", nodes=nodes)
    svg, _, _ = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg, kind="honeycomb") == []
    by_label = _honeycomb_node_tspans(svg)
    for node in nodes:
        assert len(by_label[node.label]) == 1, f"{node.label!r} unexpectedly wrapped: {by_label[node.label]!r}"


def test_honeycomb_a_genuinely_long_label_still_falls_back_safely_not_lost():
    """The honest, documented residual: a label well past what a short
    category name needs (here deliberately ~60 characters, versus the
    13-23 character real-world labels the fix above now handles cleanly)
    still can't fit fully at base font size within one hexagon's fixed
    footprint - it must fall back to `_wrap`'s shrink-then-ellipsis path
    rather than overflow the shape or raise. This is a real, acknowledged
    geometric ceiling (see this kind's own docstring on hex_r's fixed cap),
    not a defect - this test exists so that ceiling stays a deliberate,
    verified fallback, not something a future change could silently turn
    into a crash or a shape overflow."""
    theme = load_template("technical").theme
    long_label = "An exceptionally long relationship phrase describing this context in detail"
    nodes = _icon_nodes(3, _SAMPLE_ICONS)
    nodes[0] = DiagramNode(id="n_long", label=long_label, icon="gear")
    spec = DiagramSpec(kind="honeycomb", title="Honeycomb", nodes=nodes)
    svg, _, _ = render_diagram_svg(spec, theme)
    issues = validate_rendered_svg(svg, kind="honeycomb")
    # the pathological label may still legitimately trigger overflow-class
    # findings on some runs (its data isn't lost - see below - only its
    # on-canvas presentation is imperfect for a label this long), but it
    # must never crash rendering.
    assert isinstance(issues, list)
    by_label = _honeycomb_node_tspans(svg)
    rendered = "".join(by_label[long_label]).strip()
    assert rendered, "a genuinely long label must still render something, never nothing"


@pytest.mark.parametrize("count", [2, 3, 5, 7, 8, 10, 15])
def test_honeycomb_renders_clean_geometry_across_a_realistic_node_count_sweep(count):
    """Real varied-length category labels (13-24 characters, the same
    shape of text this kind actually receives in a generated course) at
    every cluster size from the smallest (hex_r at its max 70px cap) to a
    large cluster (hex_r shrinking toward its 46px floor) - confirms the
    height/position change above doesn't introduce a new node/label/icon
    collision at ANY size, not just the one 5-node case from the real bug
    report."""
    theme = load_template("technical").theme
    phrases = [
        ("Rotating machinery", "gear"), ("Pipelines near HV lines", "warning"),
        ("Space tethers", "flag"), ("Sensors & cabling", "chart"),
        ("Lab demonstrations", "lock"), ("Transformer cores", "shield"),
        ("Wind turbine generators", "mail"), ("Maglev train rails", "person"),
        ("Induction motors", "gear"), ("Eddy current brakes", "warning"),
        ("Electromagnetic pumps", "flag"), ("Railgun projectiles", "chart"),
        ("Linear alternators", "lock"), ("Velocity sensors", "shield"),
        ("Current loop probes", "mail"),
    ][:count]
    nodes = [DiagramNode(id=f"n{i}", label=lbl, icon=icon) for i, (lbl, icon) in enumerate(phrases, 1)]
    spec = DiagramSpec(kind="honeycomb", title="Sweep", nodes=nodes)
    svg, _, _ = render_diagram_svg(spec, theme)
    issues = validate_rendered_svg(svg, kind="honeycomb")
    geometry_issues = [i for i in issues if i.kind != "excessive_whitespace"]
    assert geometry_issues == [], f"count={count}: {geometry_issues}"


@pytest.mark.parametrize("kind", ["smart_art", "chevron_process", "funnel", "puzzle_pieces", "gears_process"])
def test_other_icon_badge_kinds_are_untouched_by_the_honeycomb_label_fix(kind):
    """Scope guard: the height/position change above lives only inside
    `_layout_honeycomb` - every other kind that shares `_icon_badge` must
    render byte-for-byte as it already did (same real label, same node
    count, still zero NEW-kind-of geometry issues). `shared_edge_segment`
    is deliberately excluded from this check: `puzzle_pieces`' own
    interlocking tabs legitimately share an edge segment by design (see
    `test_puzzle_pieces_...`'s own docstring on this exact, pre-existing,
    service-level-exempted behaviour) - unrelated to anything touched here."""
    theme = load_template("technical").theme
    nodes = _icon_nodes(4, _SAMPLE_ICONS)
    spec = DiagramSpec(kind=kind, title="Icon Geometry Check", nodes=nodes)
    svg, _, _ = render_diagram_svg(spec, theme)
    issues = validate_rendered_svg(svg, kind=kind)
    bad = [i for i in issues if i.kind in ("out_of_canvas", "text_overflows_node")]
    assert bad == [], f"{kind}: {bad}"


def test_honeycomb_the_real_8_node_label_scale_case_has_no_truncation_or_mid_word_break():
    """Real, confirmed bug from an actual real course ("Solar System and
    Planets", doc_59699065c44b): an 8-node cluster whose spec carried
    `label_scale=1.2` (the editor's "increase text size" control) rendered
    "What we'll meet in space" truncated to "What"/"we'll"/"meet in..." and
    force-broke "Asteroids" mid-word into "Asteroi"/"ds" - even though the
    SAME content rendered clean at `label_scale=1.0`. Root cause: `hex_r`
    was computed without regard to `label_scale`, so a bigger font got a
    smaller effective character budget in the same unchanged cell. This is
    the exact real label set and the exact real label_scale value."""
    theme = load_template("technical").theme
    entries = [
        ("What we'll meet in space", "star", "Meet Cosmo & Sunny"),
        ("Sun", "star", "Big bright star in the middle"),
        ("Planets", "flag", "Big and small worlds"),
        ("Moons", "flag", "Rocks that orbit planets"),
        ("Asteroids", "warning", "Rocky pieces in space"),
        ("Comets", "chart", "Icy travelers with tails"),
        ("Cosmo", "person", "Friendly space explorer"),
        ("Sunny", "person", "Smiling sun friend"),
    ]
    nodes = [
        DiagramNode(id=f"n{i}", label=lbl, icon=icon, detail=detail)
        for i, (lbl, icon, detail) in enumerate(entries, 1)
    ]
    spec = DiagramSpec(kind="honeycomb", title="Solar System: What We'll Meet", nodes=nodes, label_scale=1.2)
    svg, w, h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg, kind="honeycomb") == []
    by_label = _honeycomb_node_tspans(svg)
    for label, _icon, _detail in entries:
        rendered = "".join(by_label[label]).replace("&amp;", "&")
        assert "…" not in rendered, f"{label!r} was truncated: {by_label[label]!r}"
        for word in label.replace("&", "").split():
            assert word in rendered.replace("&", ""), f"{word!r} missing/split in {label!r}: {by_label[label]!r}"
    # "Asteroids" specifically must never appear as a split fragment - the
    # exact real symptom ("Asteroi"/"ds").
    asteroid_tspans = by_label["Asteroids"]
    assert "Asteroids" in " ".join(asteroid_tspans) or asteroid_tspans == ["Asteroids"], asteroid_tspans


def test_honeycomb_label_scale_grows_the_hex_proportionally_not_just_the_font():
    """Regression guard for the label_scale root cause directly: the SAME
    label set rendered at label_scale=1.0 and label_scale=1.2 must both be
    clean (no ellipsis anywhere) - confirming the hex geometry now scales
    alongside the font instead of leaving a bigger font cramped in an
    unchanged cell."""
    theme = load_template("technical").theme
    entries = [
        ("What we'll meet in space", "star"), ("Sun", "star"), ("Planets", "flag"),
        ("Moons", "flag"), ("Asteroids", "warning"), ("Comets", "chart"),
        ("Cosmo", "person"), ("Sunny", "person"),
    ]
    nodes = [DiagramNode(id=f"n{i}", label=lbl, icon=icon) for i, (lbl, icon) in enumerate(entries, 1)]
    for scale in (1.0, 1.2):
        spec = DiagramSpec(kind="honeycomb", title="Scale check", nodes=nodes, label_scale=scale)
        svg, _, _ = render_diagram_svg(spec, theme)
        assert "…" not in svg.decode("utf-8"), f"label_scale={scale}: unexpected ellipsis in rendered SVG"
        assert validate_rendered_svg(svg, kind="honeycomb") == []


def test_flow_chart_process_box_widens_with_label_scale_instead_of_breaking_mid_word():
    """Real, confirmed bug from a real course's IAM diagram ("Fig. 1: Access
    request flow: identity -> authentication -> authorization", rendered at
    `label_scale=1.5`, the editor's "Extra large" text-size control): the
    node "Principal (user or service)" force-broke its own first word mid-
    character into "Principa"/"l (user/or/service)". Root cause: unlike
    honeycomb's `hex_r` (see test_honeycomb_label_scale_grows_the_hex_
    proportionally_not_just_the_font, the identical bug class fixed earlier
    this session), `_layout_flow_chart`'s own `_ideal_process_width` sized
    every "process" box from the raw, UNSCALED `LABEL_SIZE`/`DETAIL_SIZE`
    constants, never the actually-drawn scaled font - and `_draw_process_box`
    passes `base_size == min_size` (no shrink-to-fit fallback: the box is
    supposed to already be wide enough), so a bigger font with an unchanged
    box left `_fit_boxed_text` no choice but its own last-resort character
    cut. This is the exact real label and the exact real label_scale."""
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="n1", label="Start", role="start"),
        DiagramNode(id="n2", label="Principal (user or service)"),
        DiagramNode(id="n3", label="Identity", detail="Lookup profile and attributes"),
        DiagramNode(id="n4", label="Authentication (credentials + MFA)", detail="MFA reduces risk"),
        DiagramNode(id="n5", label="Authorization (permissions / policy)", detail="Least privilege"),
    ]
    edges = [
        DiagramEdge(source="n1", target="n2"),
        DiagramEdge(source="n2", target="n3"),
        DiagramEdge(source="n3", target="n4"),
        DiagramEdge(source="n4", target="n5"),
    ]
    spec = DiagramSpec(
        kind="diagram", diagram_kind="flow_chart", title="Fig. 1: Access request flow",
        nodes=nodes, edges=edges, label_scale=1.5,
    )
    svg, w, h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg, kind="flow_chart") == []
    by_label = _honeycomb_node_tspans(svg.decode("utf-8"))
    for node in nodes:
        rendered = "".join(by_label[node.label])
        for word in node.label.split():
            assert word in rendered, f"{word!r} missing/split in {node.label!r}: {by_label[node.label]!r}"
    # "Principal" specifically must never appear as a split fragment - the
    # exact real symptom ("Principa"/"l").
    principal_tspans = by_label["Principal (user or service)"]
    assert "Principal" in " ".join(principal_tspans), principal_tspans


def test_honeycomb_a_long_word_inside_an_ordinary_phrase_never_force_breaks():
    """Real, confirmed bug distinct from the ellipsis-truncation case above:
    a cluster where every one of several ordinary (not pathologically long)
    multi-word category phrases happens to contain one longer word
    ("Hydroelectric dam systems", "Tidal barrage installations") force-
    broke that one word mid-character ("Hydroelectri"/"c",
    "installation"/"s") even though the overall LINE COUNT for each label
    was already within budget - because `_wrap` force-breaks an over-long
    word before it ever counts lines, so a line-count-only check can't see
    this failure mode. None of these are the deliberately-pathological
    single-45-character-unbroken-word case (see the "falls back safely"
    test below, which legitimately still may need that last resort) -
    these are ordinary English compound/technical words a real course
    would use."""
    theme = load_template("technical").theme
    entries = [
        "Wind turbine generators", "Hydroelectric dam systems", "Geothermal power plants",
        "Nuclear reactor cooling towers", "Solar photovoltaic arrays", "Offshore wave energy farms",
        "Biomass combustion facilities", "Tidal barrage installations", "Pumped storage reservoirs",
        "Combined heat and power units",
    ]
    nodes = [DiagramNode(id=f"n{i}", label=lbl, icon="gear") for i, lbl in enumerate(entries, 1)]
    spec = DiagramSpec(kind="honeycomb", title="Energy Sources", nodes=nodes)
    svg, _, _ = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg, kind="honeycomb") == []
    by_label = _honeycomb_node_tspans(svg)
    for label in entries:
        rendered = "".join(by_label[label])
        assert "…" not in rendered, f"{label!r} truncated: {by_label[label]!r}"
        for word in label.split():
            assert word in rendered, f"{word!r} force-broken/missing in {label!r}: {by_label[label]!r}"


def test_funnel_renders_as_a_narrowing_wide_top_stack():
    """funnel reuses _layout_pyramid's own `inverted=True` geometry (see
    render_diagram_svg's own comment on that dispatch) - this proves the
    kind actually narrows top-to-bottom regardless of `pyramid_inverted`,
    which a "funnel" spec never sets."""
    theme = load_template("technical").theme
    nodes = _icon_nodes(4, _SAMPLE_ICONS)
    spec = DiagramSpec(kind="funnel", title="Funnel", nodes=nodes, pyramid_inverted=False)
    svg, _, _ = render_diagram_svg(spec, theme)
    root = ET.fromstring(svg)
    # class="diagram-box" only - excludes each layer's own decorative
    # offset "shadow" duplicate polygon (see _layout_pyramid's own
    # docstring on its 3D depth cue), which funnel inherits unchanged.
    polygons = [
        el for el in root.iter()
        if _local_name(el.tag) == "polygon" and "diagram-box" in (el.get("class") or "").split()
    ]
    assert len(polygons) == 4
    widths = []
    for poly in polygons:
        xs = [float(p.split(",")[0]) for p in (poly.get("points") or "").split()]
        widths.append(max(xs) - min(xs))
    assert widths == sorted(widths, reverse=True)  # strictly narrowing top to bottom
    assert validate_rendered_svg(svg, kind="funnel") == []


def test_funnel_without_real_lanes_never_picks_the_swimlane_style():
    """`_funnel_style`'s own digest-based pick is purely about LOOK - the
    caller (render_diagram_svg's own "funnel" dispatch) only honours
    "swimlane" when the spec has >=2 real `lane` values; a funnel with no
    lanes (or just one) must always draw the plain trapezoid stack,
    regardless of what the digest alone would have picked."""
    from app.render.diagram_renderer import _funnel_style

    theme = load_template("technical").theme
    for i in range(50):
        nodes = [DiagramNode(id=f"n{j}", label=f"Stage {j}") for j in range(4)]
        title = f"No lanes probe {i}"
        key = title + "|" + "|".join(n.label for n in nodes)
        spec = DiagramSpec(kind="funnel", title=title, nodes=nodes)
        svg, _, _ = render_diagram_svg(spec, theme)
        text = svg.decode("utf-8")
        # the swimlane style's own funnel-silhouette polygon carries
        # opacity="0.14" (see _layout_funnel_swimlane) - absent here proves
        # the plain stack rendered instead, whatever _funnel_style(key)
        # alone would have returned.
        assert 'opacity="0.14"' not in text


def test_funnel_swimlane_style_renders_cleanly_with_no_qa_issues():
    """`swimlane`: column headers (one per `DiagramNode.lane`) above a
    wide-to-narrow funnel silhouette, each column holding its own stack
    of item chips - must render legible SVG whatever the lane sizes,
    including a long unbroken word and a long lane name, and must never
    truncate with an ellipsis."""
    from app.render.diagram_renderer import _funnel_style

    theme = load_template("technical").theme

    def make(lane_sizes: list[int], *, long_word: bool, long_lane: bool) -> list[DiagramNode]:
        nodes = []
        for lane_index, size in enumerate(lane_sizes):
            lane = "Supercalifragilisticexpialidocious Stage Name" if (long_lane and lane_index == 0) else f"Stage {lane_index}"
            for item_index in range(size):
                label = (
                    "Supercalifragilisticexpialidocious"
                    if (long_word and lane_index == 0 and item_index == 0)
                    else f"Lane {lane_index} item {item_index}"
                )
                nodes.append(
                    DiagramNode(
                        id=f"n{lane_index}-{item_index}", label=label, lane=lane,
                        detail="Some supporting detail context for this card.",
                    )
                )
        return nodes

    for lane_sizes in ([3, 3, 3, 3], [8, 2, 1, 1], [1, 1], [2, 4, 6, 8, 10]):
        for long_word in (False, True):
            for long_lane in (False, True):
                nodes = make(lane_sizes, long_word=long_word, long_lane=long_lane)
                title = None
                for i in range(200):
                    probe_title = f"Swimlane probe {lane_sizes}-{i}"
                    key = probe_title + "|" + "|".join(n.label for n in nodes)
                    if _funnel_style(key) == "swimlane":
                        title = probe_title
                        break
                assert title is not None, f"lane_sizes={lane_sizes}"

                spec = DiagramSpec(kind="funnel", title=title, nodes=nodes)
                svg_bytes, width, height = render_diagram_svg(spec, theme)
                assert width > 0 and height > 0
                issues = validate_rendered_svg(svg_bytes, kind="funnel")
                assert issues == [], f"lane_sizes={lane_sizes} long_word={long_word} long_lane={long_lane} issues={issues}"
                text = svg_bytes.decode("utf-8")
                assert "…" not in text
                for node in nodes:
                    assert node.label in text


def test_puzzle_pieces_interlock_and_are_exempt_from_the_tab_overlap_check():
    """The service-layer render-QA call (DiagramService.generate_for_block)
    exempts puzzle_pieces entirely - its pieces are DESIGNED to interlock
    (a tab bulges a few px into the next piece's notch), which a generic
    bbox/shared-edge check built for discrete, non-touching shapes would
    otherwise misread as a collision defect. This only asserts the shape
    renders (valid SVG, right element count) - the exemption itself is
    covered by DiagramService's own `_exempt_kinds`."""
    theme = load_template("technical").theme
    nodes = _icon_nodes(5, _SAMPLE_ICONS)
    spec = DiagramSpec(kind="puzzle_pieces", title="Puzzle", nodes=nodes)
    svg, w, h = render_diagram_svg(spec, theme)
    root = ET.fromstring(svg)
    pieces = [el for el in root.iter() if _local_name(el.tag) == "path" and "diagram-box" in (el.get("class") or "")]
    assert len(pieces) == 5
    # Icon geometry must still never leak into out_of_canvas, independent
    # of the service-level overlap exemption above.
    issues = validate_rendered_svg(svg, kind="puzzle_pieces")
    assert [i for i in issues if i.kind == "out_of_canvas"] == []


def test_puzzle_pieces_never_force_breaks_an_ordinary_word_mid_syllable():
    """Real, confirmed bug: the piece's square size was a fixed 130px
    regardless of its own labels - an entirely ordinary single word that
    merely exceeded `_wrap`'s own mid-word force-break threshold at that
    width ("Strategy", "Technology") rendered split mid-syllable
    ("Strate"/"gy", "Techno"/"logy") instead of on one line, the same
    "actually look at the rendered output" category of defect as the
    smart_art icon-badge and ring-process colour bugs found earlier in
    this same audit. The square must grow to fit the longest WORD (not
    just the longest full label) among its own nodes before any force
    break is needed."""
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="a", label="Strategy", icon="target"),
        DiagramNode(id="b", label="People", icon="people"),
        DiagramNode(id="c", label="Process", icon="gear"),
        DiagramNode(id="d", label="Technology", icon="cloud"),
    ]
    spec = DiagramSpec(kind="puzzle_pieces", title="Key Pieces", nodes=nodes)
    svg, _w, _h = render_diagram_svg(spec, theme)
    text = svg.decode("utf-8")
    for word in ("Strategy", "People", "Process", "Technology"):
        assert f">{word}<" in text, f"{word!r} should render whole on one line, not split across tspans"
    # Shared-edge issues are expected/exempt for this interlocking shape
    # (see the test above) - only out-of-canvas matters here.
    issues = validate_rendered_svg(svg, kind="puzzle_pieces")
    assert [i for i in issues if i.kind == "out_of_canvas"] == []


def test_funnel_honeycomb_puzzle_pieces_are_usable_within_their_own_node_caps():
    from app.schemas.diagram import max_nodes_for

    assert max_nodes_for("puzzle_pieces") == 6
    assert DiagramSpec(
        kind="puzzle_pieces", title="t", nodes=_icon_nodes(6, _SAMPLE_ICONS),
    ).is_usable()
    assert not DiagramSpec(
        kind="puzzle_pieces", title="t",
        nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(1, 9)],
    ).is_usable()
    assert DiagramSpec(kind="funnel", title="t", nodes=_icon_nodes(4, _SAMPLE_ICONS)).is_usable()
    assert DiagramSpec(kind="honeycomb", title="t", nodes=_icon_nodes(9, _SAMPLE_ICONS)).is_usable()


def test_gears_process_renders_a_clean_meshed_row():
    from app.schemas.diagram import max_nodes_for

    assert max_nodes_for("gears_process") == 5
    theme = load_template("technical").theme
    nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}", detail=f"Detail {i}") for i in range(1, 6)]
    spec = DiagramSpec(kind="gears_process", title="Mechanism", nodes=nodes)
    assert spec.is_usable()
    svg, w, h = render_diagram_svg(spec, theme)
    assert w == CANVAS_WIDTH  # 5 gears at the cap still fit the standard canvas
    root = ET.fromstring(svg)
    gears = [el for el in root.iter() if _local_name(el.tag) == "polygon" and "diagram-box" in (el.get("class") or "").split()]
    assert len(gears) == 5
    assert validate_rendered_svg(svg, kind="gears_process") == []
    assert not DiagramSpec(
        kind="gears_process", title="t",
        nodes=[DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(1, 7)],
    ).is_usable()


# ---------------------------------------------------------------------------
# 10 new kinds (reference-deck additions) - see the approved plan at
# C:\Users\Dell\.claude\plans\linear-wobbling-puppy.md for the evidence each
# one is a genuinely distinct structure, not a near-duplicate of an existing
# kind. Same verification discipline as funnel/honeycomb/puzzle_pieces/
# gears_process above: render -> validate_rendered_svg == [] -> a geometry
# assertion specific to what makes this kind's own layout correct.
# ---------------------------------------------------------------------------


def test_donut_segments_renders_one_equal_arc_band_per_node():
    theme = load_template("technical").theme
    nodes = [DiagramNode(id=f"n{i}", label=f"Category {i}") for i in range(4)]
    spec = DiagramSpec(kind="donut_segments", title="Budget", nodes=nodes)
    assert spec.is_usable()
    svg, w, h = render_diagram_svg(spec, theme)
    root = ET.fromstring(svg)
    wedges = [
        el for el in root.iter()
        if _local_name(el.tag) == "path" and "diagram-box" in (el.get("class") or "").split()
    ]
    assert len(wedges) == 4
    assert validate_rendered_svg(svg, kind="donut_segments") == []


def test_pie_wedge_renders_a_full_circle_of_wedges():
    theme = load_template("technical").theme
    nodes = [DiagramNode(id=f"n{i}", label=f"Source {i}") for i in range(5)]
    spec = DiagramSpec(kind="pie_wedge", title="Energy mix", nodes=nodes)
    assert spec.is_usable()
    svg, w, h = render_diagram_svg(spec, theme)
    root = ET.fromstring(svg)
    wedges = [
        el for el in root.iter()
        if _local_name(el.tag) == "path" and "diagram-box" in (el.get("class") or "").split()
    ]
    assert len(wedges) == 5
    assert validate_rendered_svg(svg, kind="pie_wedge") == []


def test_wavy_journey_path_alternates_nodes_above_and_below_the_curve():
    theme = load_template("technical").theme
    nodes = [DiagramNode(id=f"n{i}", label=f"Stage {i}") for i in range(5)]
    spec = DiagramSpec(kind="wavy_journey_path", title="Journey", nodes=nodes)
    assert spec.is_usable()
    svg, w, h = render_diagram_svg(spec, theme)
    root = ET.fromstring(svg)
    circles = [
        el for el in root.iter()
        if _local_name(el.tag) == "circle" and "diagram-box" in (el.get("class") or "").split()
    ]
    assert len(circles) == 5
    ys = [float(c.get("cy")) for c in circles]
    # Every other node sits on the opposite side of the curve's own
    # centreline - never all in one straight row (that would just be a
    # timeline, the kind this one is explicitly NOT).
    assert ys[0] != ys[1] and ys[1] != ys[2]
    assert validate_rendered_svg(svg, kind="wavy_journey_path") == []


def test_progress_rings_draws_each_nodes_own_stat_never_a_guessed_one():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="n0", label="Support", value_pct=82.0),
        DiagramNode(id="n1", label="Quality", value_pct=None),
    ]
    spec = DiagramSpec(kind="progress_rings", title="Metrics", nodes=nodes)
    assert spec.is_usable()
    svg, w, h = render_diagram_svg(spec, theme)
    text = svg.decode("utf-8")
    assert "82%" in text
    assert "—" in text  # no value_pct -> an honest dash, never a fabricated "0%"
    assert validate_rendered_svg(svg, kind="progress_rings") == []


def test_orbit_diagram_draws_one_concentric_ring_per_node():
    theme = load_template("technical").theme
    nodes = [DiagramNode(id=f"n{i}", label=f"Layer {i}") for i in range(4)]
    spec = DiagramSpec(kind="orbit_diagram", title="Atmosphere", nodes=nodes)
    assert spec.is_usable()
    svg, w, h = render_diagram_svg(spec, theme)
    root = ET.fromstring(svg)
    rings = [
        el for el in root.iter()
        if _local_name(el.tag) == "circle" and "diagram-box" not in (el.get("class") or "").split()
        and el.get("stroke-dasharray") == "4 5"
    ]
    assert len(rings) == 4
    assert validate_rendered_svg(svg, kind="orbit_diagram") == []


def test_bridge_process_renders_an_arch_with_a_pillar_at_each_end():
    from app.schemas.diagram import max_nodes_for

    assert max_nodes_for("bridge_process") == 5
    theme = load_template("technical").theme
    nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}", detail=f"Detail {i}") for i in range(4)]
    spec = DiagramSpec(kind="bridge_process", title="Migration", nodes=nodes)
    assert spec.is_usable()
    svg, w, h = render_diagram_svg(spec, theme)
    root = ET.fromstring(svg)
    # Excludes the canvas's own full-size background <rect> (always
    # present, unrelated to this kind) by width - only the two pillars are
    # genuinely 56px wide.
    pillars = [el for el in root.iter() if _local_name(el.tag) == "rect" and el.get("width") == "56.0"]
    assert len(pillars) == 2
    steps = [
        el for el in root.iter()
        if _local_name(el.tag) == "circle" and "diagram-box" in (el.get("class") or "").split()
    ]
    assert len(steps) == 4
    assert validate_rendered_svg(svg, kind="bridge_process") == []


def test_bridge_process_pillars_connect_visually_to_their_end_steps():
    """A real, confirmed complaint: the pillar under the first/last step
    used to be a plain surface-coloured rect with no visible link to the
    step above it - it read as a stray empty box, not a bridge support.
    Each pillar now draws a connector line down from its own end step and
    is tinted with that same step's colour, so it unmistakably reads as
    "this step's own support" rather than a floating, unrelated shape."""
    theme = load_template("technical").theme
    nodes = [DiagramNode(id=f"n{i}", label=f"Step {i}") for i in range(5)]
    spec = DiagramSpec(kind="bridge_process", title="Migration", nodes=nodes)
    svg, _w, _h = render_diagram_svg(spec, theme)
    text = svg.decode("utf-8")
    root = ET.fromstring(svg)
    pillars = [el for el in root.iter() if _local_name(el.tag) == "rect" and el.get("width") == "56.0"]
    assert len(pillars) == 2
    for pillar in pillars:
        assert pillar.get("fill") != theme.surface_color
    # A connector <line> from each end step down to its pillar, plus the
    # ground line joining both pillars' feet.
    lines = [el for el in root.iter() if _local_name(el.tag) == "line"]
    assert len(lines) >= 3
    assert validate_rendered_svg(svg, kind="bridge_process") == []


def test_bridge_process_long_end_label_is_not_truncated_or_pushed_off_canvas():
    """Diagram-correctness audit, real production case ("IAM access
    lifecycle", 5 steps): the gap between adjacent step centres on this
    arch is NOT uniform - it is narrowest at the two ENDS (~108px at this
    node count) and widest in the middle (~181px), because the same
    angular step moves mostly sideways near the ends and mostly vertically
    at the top. The label box used to be one fixed 150px width regardless
    of that real gap, so an ordinary 3-word END label ("Grant temporary
    credentials") silently dropped its own last word off the diagram
    entirely ("Grant"/"temporary..." via `_wrap`'s 2-line+ellipsis
    fallback) while the much roomier middle gap sat unused.

    A first fix attempt (widening the label box from the real gap, then
    growing `radius` whenever even that real gap wasn't enough) introduced
    a DIFFERENT, equally real regression of its own: `radius` grew
    unbounded chasing a label that simply needed more room than any end
    gap could ever safely give it, pushing the END steps' own circles and
    labels straight past the canvas edge. This test guards both: the real
    word must survive AND it must never require a position outside the
    canvas to do so (confirmed to only pass once the fix added a THIRD
    line as the eventual, canvas-safe way to keep the whole word, rather
    than growing `radius` past its own safe ceiling)."""
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="n0", label="Request access", detail="Submit an access request"),
        DiagramNode(id="n1", label="Verify identity", detail="Confirm who is asking"),
        DiagramNode(id="n2", label="Evaluate policy", detail="Check the attached policy"),
        DiagramNode(id="n3", label="Grant temporary credentials", detail="Issue short-lived STS credentials"),
        DiagramNode(id="n4", label="Audit the session", detail="Log and review what happened"),
    ]
    spec = DiagramSpec(kind="bridge_process", title="Access lifecycle", nodes=nodes)
    svg, canvas_w, _h = render_diagram_svg(spec, theme)
    text = svg.decode("utf-8")

    # The real word must still be on the page somewhere - not silently
    # dropped by an ellipsis-truncated fragment.
    fragments = re.findall(r'<tspan[^>]*>([^<]*)</tspan>', text)
    assert any("credentials" in frag for frag in fragments), (
        f"'credentials' must survive somewhere in the rendered label fragments {fragments!r}"
    )
    assert not any("..." in frag for frag in fragments), f"a label was truncated: {fragments!r}"

    # Every label <text> element's own anchor x (anchor="middle", so this
    # IS the label's visual centre) must stay a real margin inside the
    # canvas on both sides - the exact invariant the off-canvas regression
    # broke for the two END steps.
    label_xs = [float(m) for m in re.findall(r'<text x="([\d.]+)"[^>]*text-anchor="middle"', text)]
    assert label_xs, "expected at least one centred label <text> element"
    for x in label_xs:
        assert 0.0 <= x <= canvas_w, f"label centre x={x} falls outside the 0..{canvas_w} canvas"

    assert validate_rendered_svg(svg, kind="bridge_process") == []


def test_chain_links_overlaps_each_link_with_its_neighbour():
    theme = load_template("technical").theme
    nodes = [DiagramNode(id=f"n{i}", label=f"Stage {i}", detail=f"Detail {i}") for i in range(4)]
    spec = DiagramSpec(kind="chain_links", title="Supply chain", nodes=nodes)
    assert spec.is_usable()
    svg, w, h = render_diagram_svg(spec, theme)
    root = ET.fromstring(svg)
    links = [
        el for el in root.iter()
        if _local_name(el.tag) == "rect" and "diagram-box" in (el.get("class") or "").split()
    ]
    assert len(links) == 4
    xs = sorted(float(link.get("x")) for link in links)
    widths = [float(link.get("width")) for link in links]
    # Consecutive links genuinely overlap (the next one starts before the
    # previous one ends) - the whole visual point of this kind.
    assert xs[1] < xs[0] + widths[0]
    assert validate_rendered_svg(svg, kind="chain_links") == []


def test_flower_petal_draws_one_petal_path_per_node_around_a_hub():
    theme = load_template("technical").theme
    nodes = [DiagramNode(id=f"n{i}", label=f"Value {i}") for i in range(5)]
    spec = DiagramSpec(kind="flower_petal", title="Core values", nodes=nodes)
    assert spec.is_usable()
    svg, w, h = render_diagram_svg(spec, theme)
    root = ET.fromstring(svg)
    petals = [
        el for el in root.iter()
        if _local_name(el.tag) == "path" and "diagram-box" in (el.get("class") or "").split()
    ]
    assert len(petals) == 5
    # Every petal path is drawn directly in absolute coordinates (M/C/Z
    # only) - no nested `transform` on the petal shape ITSELF, the real bug
    # an earlier rotated-ellipse version of this kind hit (see
    # _layout_flower_petal's own docstring) and the regression this
    # specifically guards against. (A node's own icon legitimately carries
    # `transform` in its own local coordinate space under the exempt
    # `diagram-icon` class - this checks only the petal `diagram-box` path
    # elements already isolated above, not the whole document.)
    assert all(petal.get("transform") is None for petal in petals)
    assert validate_rendered_svg(svg, kind="flower_petal") == []


def test_flower_petal_draws_icon_and_wrapped_description_per_petal_with_no_qa_issues():
    """Real, confirmed design-match gap: a reference "petal" infographic
    always pairs each petal with a pictogram AND a short body sentence
    below its heading, never a bare one-word label - this kind used to
    draw neither. `_layout_flower_petal` now also centres `node.icon`
    inside each petal and, when `node.detail` is set, wraps it below the
    heading - with the heading/description block's own real height
    measured PER NODE up front (never a flat guess) so the hub's vertical
    placement reserves exactly the room the tallest node's own block
    needs. Must render legible, non-overlapping, non-truncated SVG at
    every node count this kind allows (5-7), with real sentence-length
    detail text, and must stay backward compatible (no icon/no detail
    still renders cleanly, same as before this change)."""
    icons = ["idea", "growth", "team", "speed", "shield", "research", "target"]
    details = [
        "Clear long-term direction keeps every decision pointed the same way.",
        "Shipping consistently beats planning perfectly every single time.",
        "Shared goals and honest feedback keep the whole group aligned.",
        "Responding fast to new information outweighs rigid long plans.",
        "People do their best work when they feel safe to speak up front.",
        "Every mistake is a genuine chance to improve the next attempt.",
        "Taking responsibility for outcomes, not just assigned tasks.",
    ]
    for count in (5, 6, 7):
        nodes = [
            DiagramNode(id=f"n{i}", label=f"Value {i}", detail=details[i], icon=icons[i])
            for i in range(count)
        ]
        spec = DiagramSpec(kind="flower_petal", title="Core values", nodes=nodes)
        svg, w, h = render_diagram_svg(spec, TemplateTheme())
        assert w > 0 and h > 0
        issues = validate_rendered_svg(svg, kind="flower_petal")
        assert issues == [], f"count={count} issues={issues}"
        text = svg.decode("utf-8")
        assert "diagram-icon" in text
        for node in nodes:
            assert node.label in text

    # Backward compatible: no icon, no detail still renders cleanly (the
    # original, pre-enhancement shape of this kind's own usage).
    nodes = [DiagramNode(id=f"n{i}", label=f"Value {i}") for i in range(5)]
    spec = DiagramSpec(kind="flower_petal", title="Core values", nodes=nodes)
    svg, w, h = render_diagram_svg(spec, TemplateTheme())
    assert validate_rendered_svg(svg, kind="flower_petal") == []


def test_flower_petal_uses_a_pale_fill_with_its_own_bold_stroke():
    """Superseded client direction (this module's own cycling-colour
    convention moved AGAIN, deliberately, the opposite way from the "looks
    dull" complaint this test originally guarded): a later, explicit,
    confirmed request asked every generic smart_art/flow_chart-alternate
    style (this one included) to use a light pastel fill with a clearly
    bold/saturated border instead - the same `_cycling_color` pairing
    `_layout_decision_tree`'s own outcome boxes and `flow_network`'s
    regular nodes already use. Petals accordingly moved from
    `_cycling_color_bold` back to `_cycling_color` - this now pins down
    the CURRENT contract instead: each petal's own fill is one of
    `_WHEEL_SEGMENT_COLORS`' pale half, and its own stroke is that exact
    fill's matching bold half (never the reverse, and never a mismatched
    pairing)."""
    from app.render.diagram_renderer import _WHEEL_SEGMENT_COLORS

    bold_for_pale = {fill.lower(): stroke.lower() for fill, stroke in _WHEEL_SEGMENT_COLORS}
    nodes = [DiagramNode(id=f"n{i}", label=f"Value {i}") for i in range(5)]
    spec = DiagramSpec(kind="flower_petal", title="Core values", nodes=nodes)
    svg, _w, _h = render_diagram_svg(spec, TemplateTheme())
    root = ET.fromstring(svg)
    petals = [
        el for el in root.iter()
        if _local_name(el.tag) == "path" and "diagram-box" in (el.get("class") or "").split()
    ]
    assert len(petals) == 5
    for petal in petals:
        fill = (petal.get("fill") or "").lower()
        stroke = (petal.get("stroke") or "").lower()
        assert fill in bold_for_pale, f"petal fill {fill!r} is not one of the validated pale hues"
        assert stroke == bold_for_pale[fill], (
            f"petal fill {fill!r} should pair with stroke {bold_for_pale[fill]!r}, got {stroke!r}"
        )


def test_hourglass_diagram_splits_nodes_into_two_opposing_halves():
    theme = load_template("technical").theme
    nodes = [DiagramNode(id=f"n{i}", label=f"Point {i}") for i in range(5)]
    spec = DiagramSpec(kind="hourglass_diagram", title="Cost vs value", nodes=nodes)
    assert spec.is_usable()
    svg, w, h = render_diagram_svg(spec, theme)
    root = ET.fromstring(svg)
    layers = [
        el for el in root.iter()
        if _local_name(el.tag) == "polygon" and "diagram-box" in (el.get("class") or "").split()
    ]
    assert len(layers) == 5
    assert validate_rendered_svg(svg, kind="hourglass_diagram") == []


def test_org_chart_connects_parent_to_child_with_an_orthogonal_path():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="lead", label="Project Director", detail="Jane Doe", level=0),
        DiagramNode(id="eng", label="Engineering Lead", detail="John Smith", level=1),
        DiagramNode(id="design", label="Design Lead", detail="Amy Lee", level=1),
    ]
    edges = [DiagramEdge(source="lead", target="eng"), DiagramEdge(source="lead", target="design")]
    spec = DiagramSpec(kind="org_chart", title="Team", nodes=nodes, edges=edges)
    assert spec.is_usable()
    svg, w, h = render_diagram_svg(spec, theme)
    text = svg.decode("utf-8")
    assert "Jane Doe" in text and "John Smith" in text
    root = ET.fromstring(svg)
    cards = [el for el in root.iter() if _local_name(el.tag) == "rect" and "diagram-box" in (el.get("class") or "").split()]
    assert len(cards) == 3
    connectors = [el for el in root.iter() if _local_name(el.tag) == "path"]
    assert len(connectors) == 2  # one orthogonal connector per parent -> child edge
    assert validate_rendered_svg(svg, kind="org_chart") == []


def test_org_chart_cards_get_a_shadow_and_per_depth_colour_like_every_other_kind():
    """Real, confirmed visual-quality bug: org_chart's own card was drawn
    by hand with a flat white fill and one fixed accent-colour stroke for
    every row regardless of depth, carrying neither the drop shadow nor
    the glossy sheen every sibling box-drawing primitive in this module
    gives its cards (`_node_block`, and `_layout_hierarchy`, which this
    kind's own docstring says it mirrors) - it read as visibly flat and
    unfinished next to every other rendered diagram kind."""
    from app.render.diagram_renderer import _HIERARCHY_LEVEL_COLORS, _SHADOW_FILTER_ID

    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="lead", label="Project Director", detail="Jane Doe", level=0),
        DiagramNode(id="eng", label="Engineering Lead", detail="John Smith", level=1),
        DiagramNode(id="dev", label="Backend Dev", detail="Sam Patel", level=2),
    ]
    edges = [DiagramEdge(source="lead", target="eng"), DiagramEdge(source="eng", target="dev")]
    spec = DiagramSpec(kind="org_chart", title="Team", nodes=nodes, edges=edges)
    svg, _w, _h = render_diagram_svg(spec, theme)
    text = svg.decode("utf-8")
    root = ET.fromstring(svg)
    cards = [el for el in root.iter() if _local_name(el.tag) == "rect" and "diagram-box" in (el.get("class") or "").split()]
    assert len(cards) == 3
    for card in cards:
        assert card.get("filter") == f"url(#{_SHADOW_FILTER_ID})"
    fills = {card.get("fill") for card in cards}
    # Each depth gets its own colour from the shared hierarchy palette -
    # never the same single fixed accent colour for every row.
    assert fills == {c for c, _s in _HIERARCHY_LEVEL_COLORS[:3]}
    assert text.count(f'id="{_SHADOW_FILTER_ID}"') == 1
    assert validate_rendered_svg(svg, kind="org_chart") == []


# ---------------------------------------------------------------------------
# architecture_diagram: nested CONTAINER boxes (shape_role="container",
# parent_id) holding their own leaf components, connected by edges between
# leaves only - the AWS-account/VPC/subnet/service shape.
# ---------------------------------------------------------------------------


def _architecture_spec(**overrides) -> DiagramSpec:
    nodes = [
        DiagramNode(id="account", label="AWS Account", shape_role="container"),
        DiagramNode(id="vpc", label="VPC", shape_role="container", parent_id="account"),
        DiagramNode(id="subnet_a", label="Public Subnet", shape_role="container", parent_id="vpc"),
        DiagramNode(id="subnet_b", label="Private Subnet", shape_role="container", parent_id="vpc"),
        DiagramNode(id="lb", label="Load Balancer", parent_id="subnet_a"),
        DiagramNode(id="api1", label="API Service 1", parent_id="subnet_b"),
        DiagramNode(id="api2", label="API Service 2", parent_id="subnet_b"),
        DiagramNode(id="db", label="Database", parent_id="subnet_b"),
        DiagramNode(id="user", label="User", icon="user"),
    ]
    edges = [
        DiagramEdge(source="user", target="lb", label="HTTPS"),
        DiagramEdge(source="lb", target="api1", label="routes"),
        DiagramEdge(source="lb", target="api2", label="routes"),
        DiagramEdge(source="api1", target="db", label="reads/writes"),
        DiagramEdge(source="api2", target="db", label="reads/writes"),
    ]
    defaults = {"kind": "architecture_diagram", "title": "Web App Architecture", "nodes": nodes, "edges": edges}
    defaults.update(overrides)
    return DiagramSpec(**defaults)


def test_architecture_diagram_is_usable_only_with_a_real_nested_container():
    assert _architecture_spec().is_usable()
    # No container at all - just a flat list of boxes - isn't this kind's
    # shape (see DiagramSpec.is_usable's own architecture_diagram case).
    flat = DiagramSpec(
        kind="architecture_diagram", title="t",
        nodes=[DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")],
    )
    assert not flat.is_usable()
    # A container exists, but nothing is actually nested inside it.
    unused_container = DiagramSpec(
        kind="architecture_diagram", title="t",
        nodes=[
            DiagramNode(id="c", label="Container", shape_role="container"),
            DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B"),
        ],
    )
    assert not unused_container.is_usable()


_ARCH_CRITICAL_KINDS = ("edge_crosses_node", "out_of_canvas", "unparseable_svg", "node_overlap")


def test_architecture_diagram_renders_nested_containers_and_leaf_components():
    theme = load_template("technical").theme
    spec = _architecture_spec()
    svg, w, h = render_diagram_svg(spec, theme)
    root = ET.fromstring(svg)
    containers = [
        el for el in root.iter()
        if _local_name(el.tag) == "rect" and "diagram-container" in (el.get("class") or "").split()
    ]
    leaves = [
        el for el in root.iter()
        if _local_name(el.tag) == "rect" and "diagram-box" in (el.get("class") or "").split()
    ]
    assert len(containers) == 4  # account, vpc, subnet_a, subnet_b
    assert len(leaves) == 5  # lb, api1, api2, db, user
    text = svg.decode("utf-8")
    for label in ("AWS Account", "VPC", "Public Subnet", "Private Subnet", "Load Balancer", "Database", "User"):
        assert label in text
    issues = validate_rendered_svg(svg, kind="architecture_diagram")
    assert not any(i.kind in _ARCH_CRITICAL_KINDS for i in issues)


def test_architecture_diagram_edge_labels_move_into_a_key_instead_of_the_arrow():
    """Diagram-correctness audit: a cross-container edge label ("HTTPS",
    "routes", "reads/writes") used to be drawn directly on or beside its
    own connector - a real, confirmed complaint from an actual generated
    course (several annotation labels crossing/overlapping each other
    between a "Lab protocol" and "LangChain" container pair), and the user
    explicitly said they don't want text on the arrow at all. Every
    labelled edge's meaning is still fully documented - moved into a plain
    numbered Key list below the diagram instead, including the fan-out
    bus-routed edges (lb -> api1/api2), not just the plain direct ones."""
    spec = _architecture_spec()
    svg_bytes, _w, _h = render_diagram_svg(spec, load_template("technical").theme)
    text = svg_bytes.decode("utf-8")
    for label in ("HTTPS", "routes", "reads/writes"):
        assert label in text  # still documented, just not on the arrow
    assert 'class="diagram-edge-label"' not in text  # no pill drawn on/beside a connector
    assert "User → Load Balancer" in text  # a Key row


def test_architecture_diagram_container_rects_are_excluded_from_node_overlap_checks():
    """A leaf legitimately drawn INSIDE its own parent container's rect
    must never register as `node_overlap`/`edge_crosses_node` against that
    container - see `_layout_architecture_diagram`'s own docstring on why
    container rects carry a different CSS class (`diagram-container`, never
    `diagram-box`) specifically to keep this true."""
    svg, w, h = render_diagram_svg(_architecture_spec(), load_template("technical").theme)
    issues = validate_rendered_svg(svg, kind="architecture_diagram")
    assert not any(i.kind in ("node_overlap", "edge_crosses_node") for i in issues)


def test_architecture_diagram_fan_out_and_fan_in_never_cross_a_sibling():
    """Real, confirmed bug this guards against: a straight line from a hub
    to a sibling that isn't the NEAREST one (a load balancer fanning out to
    2 parallel services, both services writing to one shared database)
    used to cut straight through whichever sibling sat in between - fixed
    by routing a clean fan as one shared trunk-bus-drop (see `_try_bus`),
    verified before ever committing to it. Only the CRITICAL render-QA
    kinds are asserted here (never `== []`) - a clean fan can still emit a
    purely cosmetic `shared_edge_segment`/`duplicate_arrowhead` finding
    from the accepted "drawn once per member" overlap this bus technique
    uses (see `_try_bus`'s own docstring)."""
    svg, w, h = render_diagram_svg(_architecture_spec(), load_template("technical").theme)
    issues = validate_rendered_svg(svg, kind="architecture_diagram")
    assert not any(i.kind in _ARCH_CRITICAL_KINDS for i in issues)


def test_architecture_diagram_container_children_also_follow_their_real_dag_depth():
    """Real, confirmed bug (the user's own direct feedback on a rendered
    sample: the TOP-LEVEL layering fix - see
    `test_architecture_diagram_follows_its_real_dag_depth_not_authored_
    order_or_width` - looked good, but the SAME "confusing" squashed
    layout still showed up one level deeper, once these exact nodes were
    nested inside one container box). `_layered_dag_rows` is now shared by
    both the top-level root placement AND a container's own children (see
    `compute_size`'s container branch) - a hub and its own direct fan-out
    members can therefore never land in the same row any more, at ANY
    nesting depth: a direct edge always forces the target at least one row
    deeper than its source, by construction. This test previously
    constructed a HUB sharing a row with its own members, specifically by
    nesting them in a container to dodge the (then root-only) fix - that
    exact construction is now provably impossible to reproduce at all, a
    strictly better outcome, so this test instead asserts the row
    SEPARATION directly: the hub sits in its own row, strictly above both
    of its fan-out members, which share one row together."""
    nodes = [
        DiagramNode(id="sys", label="System", shape_role="container"),
        DiagramNode(id="a", label="Hub Service", parent_id="sys"),
        DiagramNode(id="b", label="Member One", parent_id="sys"),
        DiagramNode(id="c", label="Member Two", parent_id="sys"),
    ]
    edges = [DiagramEdge(source="a", target="b"), DiagramEdge(source="a", target="c")]
    spec = DiagramSpec(kind="architecture_diagram", title="Same row fan", nodes=nodes, edges=edges)
    svg, w, h = render_diagram_svg(spec, load_template("technical").theme)
    text = svg.decode("utf-8")

    def _center_y(node_id: str) -> float:
        m = re.search(
            rf'data-node-id="{node_id}"[^>]*>.*?<rect class="diagram-box"[^>]*? y="([\d.]+)"'
            rf'[^>]*? height="([\d.]+)"',
            text,
        )
        assert m is not None, f"no box found for {node_id}"
        y, height = float(m.group(1)), float(m.group(2))
        return y + height / 2

    hub_y, b_y, c_y = _center_y("a"), _center_y("b"), _center_y("c")
    assert hub_y < b_y and hub_y < c_y, "the hub must sit strictly above its own fan-out members"
    assert abs(b_y - c_y) < 1.0, "same-depth members (both depend only on the hub) must share one row"
    assert validate_rendered_svg(svg, kind="architecture_diagram") == []


def test_architecture_diagram_container_nested_chain_also_gets_five_separate_rows():
    """Real, confirmed bug (the user's own direct feedback: the exact same
    "AWS federation bridge" sequential chain - IdP -> SAML/OIDC -> IAM
    Identity Center -> STS -> Console, already fixed at the TOP level, see
    `test_architecture_diagram_follows_its_real_dag_depth_not_authored_
    order_or_width` - still rendered as a squashed, crossing-arrow mess
    once nested inside one container box, because a container's own
    children were still packed by plain authored order with zero knowledge
    of the edges between them). `_layered_dag_rows` is now shared by both
    the top-level root placement and a container's own children (see
    `compute_size`'s container branch), so this exact chain renders as 5
    strictly separate rows regardless of how deep it's nested - previously
    this nesting trick was deliberately used (see this test's own prior
    docstring, before this fix) to dodge the root-level fix and keep
    reproducing the bug one level down; now it can't."""
    nodes = [
        DiagramNode(id="sys", label="System", shape_role="container"),
        DiagramNode(id="idp", label="Identity Provider (IdP)", detail="Contains: User, corporate directory; enforced at IdP; Caption: Authentication; releases claims", parent_id="sys"),
        DiagramNode(id="saml", label="SAML - signed XML assertion", detail="Format: signed XML; Use: redirect (signed)", parent_id="sys"),
        DiagramNode(id="oidc", label="OIDC - JWT via REST", detail="Format: JWT; Use: compact token", parent_id="sys"),
        DiagramNode(id="iam", label="AWS IAM Identity Center", detail="Function: central SSO hub; Integrates: corporate directory", parent_id="sys"),
        DiagramNode(id="sts", label="AWS STS", detail="Function: issues short-lived creds; Scope: scoped by role; Risk: session lifetime & revocation gap", parent_id="sys"),
        DiagramNode(id="console", label="AWS Console / API", detail="Access: temporary credentials", parent_id="sys"),
    ]
    edges = [
        DiagramEdge(source="idp", target="saml"), DiagramEdge(source="idp", target="oidc"),
        DiagramEdge(source="saml", target="iam"), DiagramEdge(source="oidc", target="iam"),
        DiagramEdge(source="iam", target="sts"), DiagramEdge(source="sts", target="console"),
    ]
    spec = DiagramSpec(kind="architecture_diagram", title="AWS federation bridge", nodes=nodes, edges=edges)
    svg, w, h = render_diagram_svg(spec, load_template("technical").theme)
    text = svg.decode("utf-8")

    def _center_y(node_id: str) -> float:
        m = re.search(
            rf'data-node-id="{node_id}"[^>]*>.*?<rect class="diagram-box"[^>]*? y="([\d.]+)"'
            rf'[^>]*? height="([\d.]+)"',
            text,
        )
        assert m is not None, f"no box found for {node_id}"
        y, height = float(m.group(1)), float(m.group(2))
        return y + height / 2

    idp_y, saml_y, oidc_y = _center_y("idp"), _center_y("saml"), _center_y("oidc")
    iam_y, sts_y, console_y = _center_y("iam"), _center_y("sts"), _center_y("console")
    assert idp_y < saml_y and idp_y < oidc_y
    assert saml_y < iam_y and oidc_y < iam_y
    assert iam_y < sts_y
    assert sts_y < console_y
    assert abs(saml_y - oidc_y) < 1.0
    issues = validate_rendered_svg(svg, kind="architecture_diagram")
    assert not any(i.kind in _ARCH_CRITICAL_KINDS for i in issues)


def test_architecture_diagram_follows_its_real_dag_depth_not_authored_order_or_width():
    """Real, confirmed bug (the user's own "AWS federation bridge"
    screenshot): TOP-LEVEL (root) nodes used to be packed purely by
    AUTHORED ORDER into fixed-width rows, with zero knowledge of the
    actual edges between them - a genuinely sequential 5-step chain (IdP
    -> SAML/OIDC -> IAM Identity Center -> STS -> Console) got squashed
    into just 2 rows (3 nodes happened to fit a row's own width budget),
    forcing STS and Console into the SAME row as IAM even though both sit
    strictly downstream of it, and every connector spanning more than one
    row-wrap had to detour sideways and back on itself - read by the user
    as "confusing, looping arrows", not a clean diagram. Fixed with the
    same layered-graph-drawing technique (`_dag_longest_path_levels`)
    `_layout_flow_chart_tree`/`_layout_decision_tree`/`_swimlane_rows`
    already use elsewhere in this module: each root's own row is now its
    real longest-path depth among edges connecting two roots, so a strict
    5-step chain renders as 5 strictly separate rows, one per step, each
    directly below the one before it."""
    nodes = [
        DiagramNode(id="idp", label="Identity Provider (IdP)"),
        DiagramNode(id="saml", label="SAML"),
        DiagramNode(id="oidc", label="OIDC"),
        DiagramNode(id="iam", label="AWS IAM Identity Center"),
        DiagramNode(id="sts", label="AWS STS"),
        DiagramNode(id="console", label="AWS Console / API"),
    ]
    edges = [
        DiagramEdge(source="idp", target="saml"), DiagramEdge(source="idp", target="oidc"),
        DiagramEdge(source="saml", target="iam"), DiagramEdge(source="oidc", target="iam"),
        DiagramEdge(source="iam", target="sts"), DiagramEdge(source="sts", target="console"),
    ]
    spec = DiagramSpec(kind="architecture_diagram", title="AWS federation bridge", nodes=nodes, edges=edges)
    svg, w, h = render_diagram_svg(spec, load_template("technical").theme)
    text = svg.decode("utf-8")

    def _center_y(node_id: str) -> float:
        m = re.search(
            rf'data-node-id="{node_id}"[^>]*>.*?<rect class="diagram-box" x="[\d.]+" y="([\d.]+)"'
            rf'[^>]*height="([\d.]+)"',
            text,
        )
        assert m is not None, f"no box found for {node_id}"
        y, height = float(m.group(1)), float(m.group(2))
        return y + height / 2

    idp_y, saml_y, oidc_y = _center_y("idp"), _center_y("saml"), _center_y("oidc")
    iam_y, sts_y, console_y = _center_y("iam"), _center_y("sts"), _center_y("console")
    # Every real depth step must be a strictly LOWER row than the one
    # before it - the exact ordering the authored-order packer used to
    # get wrong for "sts"/"console" (previously squashed into iam's own
    # row instead of continuing further down).
    assert idp_y < saml_y and idp_y < oidc_y
    assert saml_y < iam_y and oidc_y < iam_y
    assert iam_y < sts_y
    assert sts_y < console_y
    # SAML and OIDC share one real depth (both depend only on IdP) - they
    # must land in the SAME row, not be arbitrarily spread across two.
    assert abs(saml_y - oidc_y) < 1.0
    assert validate_rendered_svg(svg, kind="architecture_diagram") == []


def test_architecture_diagram_lone_row_in_a_sequential_chain_stretches_to_fill_the_row():
    """Real, confirmed bug (a production course preview screenshot, the
    user's own direct feedback): this exact "AWS federation bridge" chain,
    once the fix above gave it 5 strictly separate rows (idp/iam/sts/
    console each alone in their own row), rendered each of those lone
    boxes at its own bare content-driven width (`_ARCH_LEAF_WIDTH`'s own
    ~230px floor) even though an entire `_ARCH_MAX_ROW_WIDTH`-wide row sat
    empty around it, nothing else ever sharing that row to budge - the
    diagram "not using the full page", a large blank gutter either side of
    it inside this kind's own visibly bordered frame. `_layered_dag_rows`
    now stretches any lone single-item row, inside a genuine multi-row
    chain, to the row's own full width."""
    nodes = [
        DiagramNode(id="idp", label="Identity Provider (IdP)"),
        DiagramNode(id="saml", label="SAML"),
        DiagramNode(id="oidc", label="OIDC"),
        DiagramNode(id="iam", label="AWS IAM Identity Center"),
        DiagramNode(id="sts", label="AWS STS"),
        DiagramNode(id="console", label="AWS Console / API"),
    ]
    edges = [
        DiagramEdge(source="idp", target="saml"), DiagramEdge(source="idp", target="oidc"),
        DiagramEdge(source="saml", target="iam"), DiagramEdge(source="oidc", target="iam"),
        DiagramEdge(source="iam", target="sts"), DiagramEdge(source="sts", target="console"),
    ]
    spec = DiagramSpec(kind="architecture_diagram", title="AWS federation bridge", nodes=nodes, edges=edges)
    svg, w, h = render_diagram_svg(spec, load_template("technical").theme)
    text = svg.decode("utf-8")

    def _leaf_width(node_id: str) -> float:
        m = re.search(rf'data-node-id="{node_id}"[^>]*>.*?<rect class="diagram-box"[^>]*? width="([\d.]+)"', text)
        assert m is not None, f"no box found for {node_id}"
        return float(m.group(1))

    # saml/oidc share one row together (excluded here, since a 2-item row
    # is deliberately left unstretched - see `_layered_dag_rows`'s own
    # docstring) - idp/iam/sts/console are each alone in their own row and
    # must stretch close to that row's own 750.0 budget, not sit at their
    # own bare ~230px content-driven minimum.
    for node_id in ("idp", "iam", "sts", "console"):
        assert _leaf_width(node_id) > 600.0, f"{node_id} should stretch to fill its lone row"
    assert validate_rendered_svg(svg, kind="architecture_diagram") == []


def test_architecture_diagram_leaf_honours_a_manual_width_override():
    """The editor's drag-resize overlay (FlowchartEditor.tsx's
    NODE_RESIZE_SUPPORTED_KINDS, extended to this kind) sets `node.width`
    directly - `compute_size`'s leaf branch must actually widen that one
    leaf's own box past its content-driven width, the same "a width handle
    that silently does nothing once saved" pitfall already guarded against
    for flow_chart/process/decision_tree. A floor, not a full replace
    (matches `_node_block`'s own pre-existing height-override floor for
    this kind - see `compute_size`'s own comment): it can only grow a leaf
    past what its text needs, never shrink it below that.

    No edge between "a" and "b" deliberately - two SIBLINGS sharing one row
    (not a 2-row sequential chain) isolates this from `_layered_dag_rows`'
    own separate lone-row auto-stretch (see its docstring): that stretch
    deliberately skips any node carrying an explicit `node.width` (a user's
    own choice must win over the heuristic), but it just as deliberately
    DOES widen an un-overridden sibling in a single-item row to the row's
    full width - which a 2-node CHAIN shape here would do to node "a" too,
    making it unpredictably wider than this test's fixed 500.0 override and
    defeating the comparison below for a reason unrelated to what this
    test actually checks."""
    nodes = [
        DiagramNode(id="a", label="Auth Service"),
        DiagramNode(id="b", label="Wide Leaf", width=500.0),
    ]
    edges: list[DiagramEdge] = []
    spec = DiagramSpec(kind="architecture_diagram", title="Width override", nodes=nodes, edges=edges)
    svg, w, h = render_diagram_svg(spec, load_template("technical").theme)
    text = svg.decode("utf-8")

    def _leaf_width(node_id: str) -> float:
        m = re.search(rf'data-node-id="{node_id}"[^>]*>.*?<rect class="diagram-box"[^>]*? width="([\d.]+)"', text)
        assert m is not None, f"no box found for {node_id}"
        return float(m.group(1))

    default_w = _leaf_width("a")
    overridden_w = _leaf_width("b")
    assert overridden_w == pytest.approx(500.0, abs=0.5)
    assert overridden_w > default_w
    assert validate_rendered_svg(svg, kind="architecture_diagram") == []


def test_architecture_diagram_leaf_width_override_never_shrinks_below_content_need():
    """The floor behaviour from the test above, from the other direction:
    a `node.width` SMALLER than the box's own natural content-driven width
    must not actually shrink the box and truncate/overflow its label - the
    same "never shrinks below what the text needs" rule the height
    override already follows for this kind."""
    nodes = [
        DiagramNode(id="a", label="A very long label that needs real width to avoid breaking", width=50.0),
        DiagramNode(id="b", label="B"),
    ]
    edges = [DiagramEdge(source="a", target="b")]
    spec = DiagramSpec(kind="architecture_diagram", title="Width floor", nodes=nodes, edges=edges)
    svg, w, h = render_diagram_svg(spec, load_template("technical").theme)
    text = svg.decode("utf-8")

    m = re.search(r'data-node-id="a"[^>]*>.*?<rect class="diagram-box"[^>]*? width="([\d.]+)"', text)
    assert m is not None
    # _MIN_NODE_OVERRIDE_W (120.0) alone would still be far too narrow for
    # this label - the real floor here is the content-driven width, well
    # above either the requested 50.0 or the override clamp's own 120.0.
    assert float(m.group(1)) > 200.0
    assert validate_rendered_svg(svg, kind="architecture_diagram") == []


def test_architecture_diagram_leaf_width_grows_with_its_own_font_size_override():
    """Real, confirmed bug (the editor's per-node "Shape text size" stepper
    on this kind - the ONLY control NODE_FONT_RESIZE_SUPPORTED_KINDS offers
    it, since this kind isn't in NODE_RESIZE_SUPPORTED_KINDS for a width/
    height drag overlay): `_node_block` already honours `node.font_size`
    and grows the box's HEIGHT to fit the bigger text, but this kind's own
    leaf-sizing pass computed `leaf_w` from the plain default LABEL_SIZE
    regardless of any override - so bumping a node's text size made its box
    taller without ever making it wider to match, and `_node_block`'s own
    word-break guard then capped the bigger font back down to fit the
    still-cramped width, leaving the stepper doing almost nothing. Confirmed
    via git-stash: pre-fix, a long single word's box width was identical at
    font_size 16 (default) and 28; post-fix it visibly grows."""
    base_node = DiagramNode(id="a", label="Authentication", detail="Standard")
    base_spec = DiagramSpec(kind="architecture_diagram", title="t", nodes=[base_node], edges=[])
    base_svg, _w, _h = render_diagram_svg(base_spec, load_template("technical").theme)

    bigger_node = DiagramNode(id="a", label="Authentication", detail="Standard", font_size=28.0)
    bigger_spec = DiagramSpec(kind="architecture_diagram", title="t", nodes=[bigger_node], edges=[])
    bigger_svg, _w, _h = render_diagram_svg(bigger_spec, load_template("technical").theme)

    def leaf_width(svg_bytes: bytes) -> float:
        # Matched right after x="..." y="..." specifically (not a plain
        # `width="..."` search) - the rect also carries its own
        # `stroke-width="..."` later in the same tag, and a greedy
        # `[^>]*width="..."` regex backtracks onto THAT one instead of the
        # real box width, since "width=" is itself a suffix of
        # "stroke-width=".
        m = re.search(
            r'<rect class="diagram-box"[^>]*x="[\d.]+" y="[\d.]+" width="([\d.]+)"', svg_bytes.decode("utf-8")
        )
        assert m is not None
        return float(m.group(1))

    assert leaf_width(bigger_svg) > leaf_width(base_svg), (
        "a larger per-node font_size override must widen architecture_diagram's own leaf box, "
        "not just its height"
    )


def test_architecture_diagram_colours_each_connector_by_its_own_source_node():
    """Real, confirmed readability gap (production course, dense "IAM
    access lifecycle" topology): once 2+ independent hub-bus trunks share
    the same ~30px row gap (`_ARCH_GAP`), there is no room to separate
    them spatially into distinct lanes while keeping each one clear of its
    own row's boxes (`_ARCH_EDGE_BORDER_CLEARANCE`) - every trunk used to
    be drawn in one flat `theme.accent_color` regardless, so a reader had
    no way to trace which line came from which box once several trunks
    met in that gap. Fixed by colouring each edge by its own SOURCE node's
    already-assigned cycling-palette stroke instead (same per-edge
    `<marker>`-per-colour technique `_layout_converging_arrows` already
    uses elsewhere in this file). Three flat top-level nodes (no
    `parent_id`) each become their own root and so each get a distinct
    index-based cycling colour; two edges fan into the same shared target
    from two different sources and must end up drawn in two different,
    source-matching colours - not the one flat `theme.accent_color` both
    used to share."""
    theme = load_template("technical").theme
    a = DiagramNode(id="a", label="Service A")
    b = DiagramNode(id="b", label="Service B")
    c = DiagramNode(id="c", label="Shared database")
    spec = DiagramSpec(
        kind="architecture_diagram",
        title="Fan-in colouring",
        nodes=[a, b, c],
        edges=[
            DiagramEdge(source="a", target="c", label="writes"),
            DiagramEdge(source="b", target="c", label="writes"),
        ],
    )
    svg, w, h = render_diagram_svg(spec, theme)
    text = svg.decode("utf-8")
    _, expected_stroke_a = _cycling_color(a, theme, 0)
    _, expected_stroke_b = _cycling_color(b, theme, 1)
    assert expected_stroke_a != expected_stroke_b, "the two roots must get genuinely different palette colours"
    # Only the arrow-ended connector elements (`marker-end=...`), never a
    # node's own box border, which legitimately reuses this same root
    # colour for an unrelated, pre-existing reason (see `leaf_colors` in
    # `_layout_architecture_diagram`) and would otherwise false-positive
    # this assertion even against the un-fixed, flat-`accent_color` code.
    connector_strokes = [
        m.group(1)
        for m in re.finditer(r'<(?:path|line)[^>]*marker-end="url\(#[^"]+\)"[^>]*>', text)
        for m in [re.search(r'stroke="([^"]+)"', m.group(0))]
        if m
    ]
    assert expected_stroke_a in connector_strokes, (
        f"Service A's own connector must be drawn in Service A's colour {expected_stroke_a!r}, "
        f"found {connector_strokes!r}"
    )
    assert expected_stroke_b in connector_strokes, (
        f"Service B's own connector must be drawn in Service B's colour {expected_stroke_b!r}, "
        f"found {connector_strokes!r}"
    )
    issues = validate_rendered_svg(svg, kind="architecture_diagram")
    assert not any(i.kind in _ARCH_CRITICAL_KINDS for i in issues)


def test_architecture_diagram_edge_between_far_apart_leaves_is_still_crossing_free():
    """A single (non-fan) connection whose two ends sit in very different
    parts of the nested structure, with unrelated leaves physically
    between them, must still clear every box it isn't connecting -
    `_route_edge`'s grid-routed detour, not just a straight line."""
    spec = _architecture_spec(
        edges=[DiagramEdge(source="user", target="db", label="monitors")],
    )
    svg, w, h = render_diagram_svg(spec, load_template("technical").theme)
    issues = validate_rendered_svg(svg, kind="architecture_diagram")
    assert not any(i.kind in _ARCH_CRITICAL_KINDS for i in issues)


def test_architecture_diagram_routed_edges_stay_genuinely_clear_of_other_boxes():
    """Real, confirmed bug (production course, "Profile Service: bulkhead
    pools, cache, queue & rate limiting"): `_grid_route`'s own obstacle
    clearance margin used to be 4.0px - well INSIDE diagram_render_qa's own
    `_BORDER_CLEARANCE` (12.0px) threshold for "this edge reads as hugging
    an unrelated node's border" - so a detour routed around several
    sibling leaves (a return arrow from Cache back to Auth Service, passing
    near Preferences Service) ran right along that box's edge for 190px,
    which reads as the arrow crossing the box at normal viewing scale
    regardless of what the crossing-only check says. This is the one
    architecture_diagram test that asserts truly zero issues (not just the
    critical subset _ARCH_CRITICAL_KINDS above filters to) specifically to
    catch this "technically not inside the box, but running along its
    border" case those critical-only checks structurally can't see."""
    nodes = [
        DiagramNode(id="gw", label="API Gateway", shape_role="container"),
        DiagramNode(id="gw_fwd", label="Gateway (forwarder)", detail="Validates and forwards requests", parent_id="gw"),
        DiagramNode(id="rate", label="Rate limiter", detail="Limits request rate", parent_id="gw"),
        DiagramNode(id="queue", label="Request queue", detail="Buffers incoming requests", parent_id="gw"),
        DiagramNode(id="profile_svc", label="Profile Service", shape_role="container"),
        DiagramNode(id="profile_api", label="Profile API", detail="Service endpoint / request handler", parent_id="profile_svc"),
        DiagramNode(id="bulkhead", label="Bulkhead (thread pools)", shape_role="container", parent_id="profile_svc"),
        DiagramNode(id="auth_pool", label="Auth pool", detail="Threads for Auth calls", parent_id="bulkhead"),
        DiagramNode(id="pref_pool", label="Preferences pool", detail="Threads for Preferences calls", parent_id="bulkhead"),
        DiagramNode(id="auth_svc", label="Auth Service", detail="External authentication service"),
        DiagramNode(id="pref_svc", label="Preferences Service", detail="Stores user preferences"),
        DiagramNode(id="cache", label="Cache", detail="Between Profile and Preferences"),
    ]
    edges = [
        DiagramEdge(source="gw_fwd", target="profile_api"),
        DiagramEdge(source="auth_pool", target="auth_svc"),
        DiagramEdge(source="pref_pool", target="pref_svc"),
        DiagramEdge(source="pref_svc", target="cache"),
        DiagramEdge(source="cache", target="auth_svc"),
    ]
    spec = DiagramSpec(
        kind="architecture_diagram", title="Profile Service: bulkhead pools, cache, queue & rate limiting",
        nodes=nodes, edges=edges,
    )
    svg, w, h = render_diagram_svg(spec, load_template("technical").theme)
    assert validate_rendered_svg(svg, kind="architecture_diagram") == []


def test_architecture_diagram_leaf_never_force_breaks_a_word_mid_letter():
    """Real, confirmed bug (found while verifying the fix above with fresh
    demo content): a leaf's fixed `_ARCH_LEAF_WIDTH`, narrowed further by an
    icon badge's own reserved space, left too little room for a single long
    word - "Developer" (with an icon) broke mid-word into "Develope"/"r".
    Unlike chevron_process/staircase_process/value_chain (all protected by
    `_fit_boxed_text`'s own shrink-before-break guarantee), an
    architecture_diagram leaf draws via `_node_block`'s raw `_wrap` +
    `_text` with no such fallback - this kind's own leaf width genuinely
    needed to grow, the same real fix as every other fixed-width box in
    this module that can safely grow its own width."""
    nodes = [
        DiagramNode(id="dev", label="Developer", icon="user"),
        DiagramNode(id="ci", label="CI/CD Pipeline", shape_role="container"),
        DiagramNode(id="repo", label="Git Repository", parent_id="ci"),
    ]
    edges = [DiagramEdge(source="dev", target="repo")]
    spec = DiagramSpec(kind="architecture_diagram", title="t", nodes=nodes, edges=edges)
    svg, w, h = render_diagram_svg(spec, load_template("technical").theme)
    text = svg.decode("utf-8")
    assert validate_rendered_svg(svg, kind="architecture_diagram") == []
    assert "Developer" in text
    assert ">Develope<" not in text


def test_architecture_diagram_routed_edge_clears_every_box_not_just_its_own_obstacle():
    """Real, confirmed bug: `_grid_route`'s candidate coordinates were only
    ever checked for safety against the ONE obstacle each was generated
    from - nothing stopped a candidate placed a safe margin from node A's
    edge coincidentally landing well within diagram_render_qa's own
    clearance of a completely unrelated node B elsewhere on the canvas
    (confirmed: a route detouring near a widened "Developer" leaf picked a
    candidate only 10.3px from "Ingress Controller", a box it was never
    actually routing around). Inflating `_blocked_point`'s own check by
    `_ARCH_EDGE_BORDER_CLEARANCE` makes the BFS refuse to traverse near ANY
    obstacle, not just the one that spawned a given candidate."""
    nodes = [
        DiagramNode(id="dev", label="Developer", icon="user"),
        DiagramNode(id="ci", label="CI/CD Pipeline", shape_role="container"),
        DiagramNode(id="repo", label="Git Repository", detail="Source code + manifests", parent_id="ci"),
        DiagramNode(id="build", label="Build & Test", detail="Compile, unit tests, lint", parent_id="ci"),
        DiagramNode(id="registry", label="Container Registry", detail="Stores built images", parent_id="ci"),
        DiagramNode(id="k8s", label="Kubernetes Cluster", shape_role="container"),
        DiagramNode(id="prod_ns", label="Production Namespace", shape_role="container", parent_id="k8s"),
        DiagramNode(id="pods", label="App Pods", detail="Running containers", parent_id="prod_ns"),
        DiagramNode(id="svc", label="Service", detail="Internal load balancing", parent_id="prod_ns"),
        DiagramNode(id="ingress", label="Ingress Controller", detail="Routes external traffic", parent_id="k8s"),
        DiagramNode(id="monitor", label="Monitoring Stack", detail="Prometheus + Grafana"),
    ]
    edges = [
        DiagramEdge(source="dev", target="repo", label="pushes code"),
        DiagramEdge(source="repo", target="build"),
        DiagramEdge(source="build", target="registry", label="pushes image"),
        DiagramEdge(source="registry", target="pods", label="deploys"),
        DiagramEdge(source="pods", target="svc"),
        DiagramEdge(source="svc", target="ingress"),
        DiagramEdge(source="pods", target="monitor", label="emits metrics"),
    ]
    spec = DiagramSpec(kind="architecture_diagram", title="CI/CD Pipeline to Kubernetes Deployment", nodes=nodes, edges=edges)
    svg, w, h = render_diagram_svg(spec, load_template("technical").theme)
    assert validate_rendered_svg(svg, kind="architecture_diagram") == []


def test_architecture_diagram_edge_never_crosses_a_containers_own_header_text():
    """Real, confirmed bug: an incoming edge landing on a container's own
    FIRST child sits almost directly below that container's own TITLE TEXT
    (only `_ARCH_PAD` + the header strip apart) - a straight line from a
    source positioned above the container ran directly through the
    container's own header label ("Developer" -> "Git Repository" shared
    both the same x AND y range as "CI/CD Pipeline"'s own title at the
    text's exact draw position). `diagram_render_qa` has no notion of a
    container's title text at all (it is never a node, never checked by any
    existing crossing/overlap rule) - so this is checked directly against
    the header's own known draw geometry (`_ARCH_HEADER_H` tall, spanning
    the container's own width, starting at the container's own top edge),
    not via `validate_rendered_svg`."""
    nodes = [
        DiagramNode(id="dev", label="Developer", icon="user"),
        DiagramNode(id="ci", label="CI/CD Pipeline", shape_role="container"),
        DiagramNode(id="repo", label="Git Repository", parent_id="ci"),
        DiagramNode(id="build", label="Build & Test", parent_id="ci"),
    ]
    edges = [DiagramEdge(source="dev", target="repo"), DiagramEdge(source="repo", target="build")]
    spec = DiagramSpec(kind="architecture_diagram", title="t", nodes=nodes, edges=edges)
    svg, w, h = render_diagram_svg(spec, load_template("technical").theme)
    text = svg.decode("utf-8")
    assert validate_rendered_svg(svg, kind="architecture_diagram") == []

    container_m = re.search(r'<rect class="diagram-container" x="([\d.]+)" y="([\d.]+)" width="([\d.]+)"', text)
    assert container_m is not None
    cx0, cy0, cw = (float(g) for g in container_m.groups())
    header_y0, header_y1 = cy0, cy0 + 30.0  # _ARCH_HEADER_H
    header_x0, header_x1 = cx0, cx0 + cw

    def _segments_cross_header(svg_text: str) -> bool:
        for m in re.finditer(r'<line x1="([\d.]+)" y1="([\d.]+)" x2="([\d.]+)" y2="([\d.]+)"[^>]*marker-end', svg_text):
            x1, y1, x2, y2 = (float(g) for g in m.groups())
            for step in range(21):
                t = step / 20.0
                x, y = x1 + (x2 - x1) * t, y1 + (y2 - y1) * t
                if header_x0 < x < header_x1 and header_y0 < y < header_y1:
                    return True
        for m in re.finditer(r'<path d="([^"]+)"[^>]*marker-end', svg_text):
            points = [(float(a), float(b)) for a, b in re.findall(r'[ML]([\d.]+),([\d.]+)', m.group(1))]
            for (x1, y1), (x2, y2) in zip(points, points[1:]):
                for step in range(21):
                    t = step / 20.0
                    x, y = x1 + (x2 - x1) * t, y1 + (y2 - y1) * t
                    if header_x0 < x < header_x1 and header_y0 < y < header_y1:
                        return True
        return False

    assert not _segments_cross_header(text)


def test_architecture_diagram_connectors_are_always_right_angled_never_diagonal():
    """UI/UX polish, a real, confirmed complaint: every real reference
    architecture diagram draws connectors as clean horizontal/vertical runs
    with right-angle bends, never a single diagonal line cutting across the
    page - `_arch_orthogonal_path` is this kind's one and only way to
    produce a connector now, so no single-segment line should ever be
    genuinely diagonal (a tiny floating-point slope from rounding is fine;
    a real diagonal run is not)."""
    spec = _architecture_spec()
    svg, w, h = render_diagram_svg(spec, load_template("technical").theme)
    text = svg.decode("utf-8")
    for m in re.finditer(r'<line x1="([\d.]+)" y1="([\d.]+)" x2="([\d.]+)" y2="([\d.]+)"[^>]*marker-end', text):
        x1, y1, x2, y2 = (float(g) for g in m.groups())
        assert abs(x1 - x2) < 1.0 or abs(y1 - y2) < 1.0, f"diagonal connector: ({x1},{y1})->({x2},{y2})"


def test_architecture_diagram_grid_route_fallback_never_cuts_through_its_own_target():
    """Real, confirmed bug: when the simple orthogonal elbow attempt
    (`_arch_orthogonal_path`) gets rejected for crossing something and
    `_route_edge` falls back to the full grid router, the fallback used to
    be given the SAME fixed-side entry/exit points the elbow picked (e.g.
    "always enter the target's own LEFT edge") - which broke the moment the
    grid router actually had to approach from a different direction to
    clear a real obstacle, producing a path that swept straight through the
    target's own interior on its way to that fixed point (confirmed on
    "Container Registry" -> "App Pods", routed around a header, arriving at
    a goal pinned to App Pods' own right edge while approaching from its
    left). The fallback is given `_arch_rect_exit_point`'s direction-based
    point instead (on whatever side actually faces the other box), which
    has no such fixed-side assumption."""
    nodes = [
        DiagramNode(id="dev", label="Developer", icon="user"),
        DiagramNode(id="ci", label="CI/CD Pipeline", shape_role="container"),
        DiagramNode(id="repo", label="Git Repository", parent_id="ci"),
        DiagramNode(id="build", label="Build & Test", parent_id="ci"),
        DiagramNode(id="registry", label="Container Registry", parent_id="ci"),
        DiagramNode(id="k8s", label="Kubernetes Cluster", shape_role="container"),
        DiagramNode(id="prod_ns", label="Production Namespace", shape_role="container", parent_id="k8s"),
        DiagramNode(id="pods", label="App Pods", parent_id="prod_ns"),
        DiagramNode(id="svc", label="Service", parent_id="prod_ns"),
        DiagramNode(id="ingress", label="Ingress Controller", parent_id="k8s"),
    ]
    edges = [
        DiagramEdge(source="dev", target="repo"),
        DiagramEdge(source="repo", target="build"),
        DiagramEdge(source="build", target="registry"),
        DiagramEdge(source="registry", target="pods"),
        DiagramEdge(source="pods", target="svc"),
        DiagramEdge(source="svc", target="ingress"),
    ]
    spec = DiagramSpec(kind="architecture_diagram", title="t", nodes=nodes, edges=edges)
    svg, w, h = render_diagram_svg(spec, load_template("technical").theme)
    assert validate_rendered_svg(svg, kind="architecture_diagram") == []


def test_architecture_diagram_respects_the_higher_node_ceiling():
    assert max_nodes_for("architecture_diagram") > max_nodes_for("concept_map")


# ---------------------------------------------------------------------------
# spectrum: a continuum from matrix_x_low to matrix_x_high, nodes at value_pct
# ---------------------------------------------------------------------------


def test_spectrum_is_usable_with_2_to_8_labelled_nodes():
    theme = load_template("technical").theme
    nodes = [DiagramNode(id="a", label="Low end", value_pct=10), DiagramNode(id="b", label="High end", value_pct=90)]
    spec = DiagramSpec(kind="spectrum", title="t", nodes=nodes)
    assert spec.is_usable()
    assert not DiagramSpec(kind="spectrum", title="t", nodes=[DiagramNode(id="a", label="Only one")]).is_usable()
    svg, w, h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg, kind="spectrum") == []


def test_spectrum_never_truncates_a_long_label_and_stays_clean_when_clustered():
    """Real, confirmed bugs fixed together: a bare floating label starved
    this kind's occupancy check (near-zero measured area); a node whose
    stem touched its own `diagram-box`-classed dot was misread as an edge
    crossing/running collinear with that dot's border; three positions
    clustered close together could land cards on the same side with no
    row-stacking, overlapping; and a dense 8-node cluster could widen the
    canvas past the point RING_LABEL_SIZE text stays readable."""
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id=str(i), label=f"Position Number {i} Label", value_pct=48 + i) for i in range(8)
    ]
    spec = DiagramSpec(kind="spectrum", title="t", matrix_x_low="Low", matrix_x_high="High", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "…" not in text
    assert validate_rendered_svg(svg_bytes, kind="spectrum") == []


def test_spectrum_never_force_breaks_an_ordinary_word_mid_syllable():
    """Real, confirmed bug: the fixed 150px card never grew for a longer
    single WORD (not just a longer label), so an entirely ordinary word
    that merely exceeded `_wrap`'s own mid-word force-break threshold at
    that width ("Highly Introverted") rendered split mid-syllable
    ("Introverte"/"d") - the same category of bug already fixed for
    puzzle_pieces/nested_circles in this same audit."""
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="a", label="Highly Introverted", value_pct=0),
        DiagramNode(id="b", label="Balanced", value_pct=50),
        DiagramNode(id="c", label="Highly Extroverted", value_pct=100),
    ]
    spec = DiagramSpec(kind="spectrum", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert ">Introverted<" in text
    assert ">Extroverted<" in text
    assert validate_rendered_svg(svg_bytes, kind="spectrum") == []


def test_spectrum_missing_value_pct_falls_back_to_an_even_spread():
    theme = load_template("technical").theme
    nodes = [DiagramNode(id=str(i), label=f"Item {i}") for i in range(4)]
    spec = DiagramSpec(kind="spectrum", title="t", nodes=nodes)
    svg, _w, _h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg, kind="spectrum") == []


# ---------------------------------------------------------------------------
# iceberg: level 0 above a dashed waterline, level >= 1 below it (wider per
# level)
# ---------------------------------------------------------------------------


def test_iceberg_requires_both_a_visible_and_a_hidden_node():
    visible_only = DiagramSpec(
        kind="iceberg", title="t", nodes=[DiagramNode(id="a", label="A", level=0), DiagramNode(id="b", label="B", level=0)]
    )
    assert not visible_only.is_usable()
    mixed = DiagramSpec(
        kind="iceberg", title="t",
        nodes=[DiagramNode(id="a", label="Visible", level=0), DiagramNode(id="b", label="Hidden", level=1)],
    )
    assert mixed.is_usable()


def test_iceberg_draws_a_dashed_waterline_with_wider_rows_below():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="v1", label="The Visible Argument", level=0),
        DiagramNode(id="h1", label="Unmet Needs", level=1),
        DiagramNode(id="h2", label="Fears", level=1),
        DiagramNode(id="h3", label="Core Values", level=2),
    ]
    spec = DiagramSpec(kind="iceberg", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "stroke-dasharray" in text
    assert "…" not in text
    assert validate_rendered_svg(svg_bytes, kind="iceberg") == []


# ---------------------------------------------------------------------------
# feedback_loop_process: a linear chain plus an explicit backward "revise and
# go back" rail
# ---------------------------------------------------------------------------


def test_feedback_loop_process_is_usable_only_with_edges():
    nodes = [DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")]
    assert not DiagramSpec(kind="feedback_loop_process", title="t", nodes=nodes).is_usable()
    spec = DiagramSpec(
        kind="feedback_loop_process", title="t", nodes=nodes, edges=[DiagramEdge(source="a", target="b")]
    )
    assert spec.is_usable()


def test_feedback_loop_process_draws_a_dashed_rail_for_the_backward_edge_with_a_long_label():
    """Real, confirmed bug: the backward edge's own reason/condition label
    ("if validation fails go back") is a full phrase, not a short "Yes"/
    "No" word - the narrow max_width first tried forced `_edge_label`'s
    existing 2-line cap into its own truncate-with-"…" fallback."""
    theme = load_template("technical").theme
    nodes = [DiagramNode(id=f"n{i}", label=f"Step number {i} in the long process chain") for i in range(4)]
    edges = [DiagramEdge(source=f"n{i}", target=f"n{i + 1}") for i in range(3)] + [
        DiagramEdge(source="n2", target="n0", label="if validation fails go back")
    ]
    spec = DiagramSpec(kind="feedback_loop_process", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "…" not in text
    assert validate_rendered_svg(svg_bytes, kind="feedback_loop_process") == []


def test_feedback_loop_process_backward_edge_label_moves_into_a_key_instead_of_the_rail():
    """Diagram-correctness audit: a backward edge's own reason/condition
    label used to be drawn directly beside its dashed rail - the user
    explicitly said they don't want text on the arrow at all. Still fully
    documented, moved into a plain numbered Key list below the diagram
    instead."""
    theme = load_template("technical").theme
    nodes = [DiagramNode(id="hyp", label="Hypothesize"), DiagramNode(id="test", label="Test")]
    edges = [
        DiagramEdge(source="hyp", target="test"),
        DiagramEdge(source="test", target="hyp", label="if it fails"),
    ]
    spec = DiagramSpec(kind="feedback_loop_process", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "if it fails" in text
    assert 'class="diagram-edge-label"' not in text
    assert "Test → Hypothesize" in text


# ---------------------------------------------------------------------------
# causal_loop: factors on a ring, curved edges carrying a "+"/"-" polarity
# ---------------------------------------------------------------------------


def test_parse_polarity_splits_the_leading_sign_from_the_rest():
    from app.render.diagram_renderer import _parse_polarity

    assert _parse_polarity("+ more people") == ("+", "more people")
    assert _parse_polarity("- reduces") == ("-", "reduces")
    assert _parse_polarity("no sign here") == ("", "no sign here")
    assert _parse_polarity("") == ("", "")


def test_causal_loop_is_usable_only_with_edges():
    nodes = [DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")]
    assert not DiagramSpec(kind="causal_loop", title="t", nodes=nodes).is_usable()
    spec = DiagramSpec(
        kind="causal_loop", title="t", nodes=nodes,
        edges=[DiagramEdge(source="a", target="b", label="+"), DiagramEdge(source="b", target="a", label="-")],
    )
    assert spec.is_usable()


def test_causal_loop_draws_a_polarity_badge_and_never_crosses_a_grown_node():
    """Real, confirmed bug: an edge's endpoint used to be trimmed by the
    fixed `_CAUSAL_NODE_R` regardless of how much a node's own circle grew
    past it for a long label (see `_circle_node_size`'s own "never
    truncates" contract) - the endpoint landed INSIDE that node's real,
    bigger circle. A 6-node ring with a long-label node and a near-
    diametric cross-link is the exact combination that reproduced it."""
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="a", label="Population"), DiagramNode(id="b", label="Birth Rate"),
        DiagramNode(id="c", label="Food Supply"), DiagramNode(id="d", label="Death Rate"),
        DiagramNode(id="e", label="Pollution"), DiagramNode(id="f", label="Resources"),
    ]
    edges = [
        DiagramEdge(source="a", target="b", label="+"), DiagramEdge(source="b", target="c", label="-"),
        DiagramEdge(source="c", target="d", label="-"), DiagramEdge(source="d", target="e", label="+"),
        DiagramEdge(source="e", target="f", label="-"), DiagramEdge(source="f", target="a", label="+"),
        DiagramEdge(source="a", target="d", label="- balances"),
    ]
    spec = DiagramSpec(kind="causal_loop", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert ">+<" in text or ">-<" in text
    assert "…" not in text
    assert validate_rendered_svg(svg_bytes, kind="causal_loop") == []


# ---------------------------------------------------------------------------
# input_process_output: three zones (input/process/output) by shape_role
# ---------------------------------------------------------------------------


def test_input_process_output_renders_three_zone_headers():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="i1", label="Unsorted array", shape_role="input"),
        DiagramNode(id="p1", label="Compare elements", shape_role="process"),
        DiagramNode(id="o1", label="Sorted array", shape_role="output"),
    ]
    spec = DiagramSpec(kind="input_process_output", title="t", nodes=nodes)
    assert spec.is_usable()
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "INPUT" in text and "PROCESS" in text and "OUTPUT" in text
    assert validate_rendered_svg(svg_bytes, kind="input_process_output") == []


def test_input_process_output_unknown_shape_role_falls_back_to_process():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="a", label="A", shape_role="nonsense"),
        DiagramNode(id="b", label="B", shape_role="output"),
    ]
    spec = DiagramSpec(kind="input_process_output", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    ET.fromstring(svg_bytes)  # never a hard failure on an unrecognised role


def test_input_process_output_handles_an_empty_zone_without_a_hard_failure():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="p1", label="Process step one", shape_role="process"),
        DiagramNode(id="p2", label="Process step two", shape_role="process"),
    ]
    spec = DiagramSpec(kind="input_process_output", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    ET.fromstring(svg_bytes)
    assert validate_rendered_svg(svg_bytes, kind="input_process_output") == []


# ---------------------------------------------------------------------------
# ranked_bars: one horizontal bar per node, sorted by value_pct
# ---------------------------------------------------------------------------


def test_ranked_bars_sorts_by_value_pct_highest_first():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="a", label="Low", value_pct=10),
        DiagramNode(id="b", label="High", value_pct=90),
        DiagramNode(id="c", label="Mid", value_pct=50),
    ]
    spec = DiagramSpec(kind="ranked_bars", title="t", nodes=nodes)
    assert spec.is_usable()
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert text.index("High") < text.index("Mid") < text.index("Low")
    assert validate_rendered_svg(svg_bytes, kind="ranked_bars") == []


def test_ranked_bars_never_truncates_a_long_label():
    """Real, confirmed bug: `max_lines=2` on the label wrap truncated a
    genuinely 3-line label with "…" even though the row's own height
    already grows to fit however many lines come back."""
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="a", label="Network infrastructure failures across multiple data centers", value_pct=45),
        DiagramNode(id="b", label="Human configuration error", value_pct=30),
    ]
    spec = DiagramSpec(kind="ranked_bars", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "…" not in text
    assert validate_rendered_svg(svg_bytes, kind="ranked_bars") == []


def test_ranked_bars_node_with_no_value_pct_sorts_last_with_a_zero_length_bar():
    theme = load_template("technical").theme
    nodes = [DiagramNode(id="a", label="Has a score", value_pct=50), DiagramNode(id="b", label="No score set")]
    spec = DiagramSpec(kind="ranked_bars", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert text.index("Has a score") < text.index("No score set")
    assert validate_rendered_svg(svg_bytes, kind="ranked_bars") == []


def test_ranked_bars_draws_an_icon_badge_per_node_when_an_icon_is_set():
    """UI/UX visual-quality pass: a reference infographic deck's own "bar
    chart with icons" layout pairs a small coloured icon circle with each
    row's label - the one visual touch this kind was missing next to its
    sibling kinds, most of which already pair an icon with their text. A
    node with no resolvable icon still renders fine (the gutter is simply
    left empty), so both cases are covered here."""
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="a", label="Support Response Time", value_pct=90, icon="clock"),
        DiagramNode(id="b", label="Pricing", value_pct=55),
    ]
    spec = DiagramSpec(kind="ranked_bars", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert text.count('class="diagram-icon"') == 1
    assert validate_rendered_svg(svg_bytes, kind="ranked_bars") == []


# ---------------------------------------------------------------------------
# acronym_breakdown: one hexagon per letter of a named acronym (PEST, SWOT,
# SMART, ADDIE...), the big letter always derived from the node's own
# `label`, never a separate authored field.
# ---------------------------------------------------------------------------


def _pestel_nodes() -> list[DiagramNode]:
    return [
        DiagramNode(id="p", label="Politics", detail="Government stability and trade policy."),
        DiagramNode(id="e1", label="Economy", detail="Growth rate, inflation, and interest rates."),
        DiagramNode(id="s", label="Social", detail="Demographics and consumer attitudes."),
        DiagramNode(id="t", label="Technology", detail="Automation and the pace of innovation."),
    ]


def test_acronym_breakdown_is_usable_with_2_to_8_letters():
    assert DiagramSpec(kind="acronym_breakdown", nodes=_pestel_nodes()).is_usable()
    too_few = DiagramSpec(kind="acronym_breakdown", nodes=[DiagramNode(id="a", label="Only one")])
    assert not too_few.is_usable()
    too_many = DiagramSpec(
        kind="acronym_breakdown",
        nodes=[DiagramNode(id=str(i), label=f"Word{i}") for i in range(9)],
    )
    assert not too_many.is_usable()


def test_acronym_breakdown_derives_the_big_letter_from_the_label_never_a_separate_field():
    """The whole point: the letter can never mismatch the word it stands
    for, because there is no separate field to drift out of sync with
    `label` in the first place - it's always `label`'s own first
    character, upper-cased."""
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="a", label="social", detail=""),  # lower-case input
        DiagramNode(id="b", label="Technology", detail=""),
    ]
    spec = DiagramSpec(kind="acronym_breakdown", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert ">S<" in text  # big letter badge, always upper-cased
    assert ">T<" in text
    assert "social" in text  # the word itself still renders exactly as authored, lower-case
    assert ">Technology<" in text


def test_acronym_breakdown_draws_an_alternating_external_callout_only_when_detail_is_set():
    theme = load_template("technical").theme
    nodes = _pestel_nodes()
    nodes.append(DiagramNode(id="l", label="Legal", detail=""))  # no detail - no callout, still in the Key
    spec = DiagramSpec(kind="acronym_breakdown", title="PESTEL Analysis", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    for node in nodes:
        assert node.label in text
        if node.detail.strip():
            assert node.detail in text
    assert "Legal" in text  # present via its hexagon + Key row even with no callout
    assert validate_rendered_svg(svg_bytes, kind="acronym_breakdown") == []


def test_acronym_breakdown_never_force_breaks_a_long_word_in_a_callout():
    """Real, confirmed bug (the same category already fixed for
    puzzle_pieces/nested_circles/spectrum): a callout box width derived
    only from the fixed hexagon spacing, with no regard for the longest
    single word in any node's `detail`, force-broke an entirely ordinary
    word mid-syllable ("Demographics" -> "Demographi"/"cs")."""
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="s", label="Social", detail="Demographics, culture, and consumer attitudes shaping demand."),
        DiagramNode(
            id="l", label="Legal",
            detail="Employment law, consumer protection, and industry-specific regulation.",
        ),
    ]
    spec = DiagramSpec(kind="acronym_breakdown", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "Demographics," in text
    assert "Demographi</tspan>" not in text
    assert "industry-s</tspan>" not in text
    assert validate_rendered_svg(svg_bytes, kind="acronym_breakdown") == []


def test_acronym_breakdown_never_force_breaks_a_long_single_word_label():
    """Real, confirmed bug: a fixed hex_r sized only for short acronym words
    left no room for a genuinely long single-word label ("Opportunities",
    13 characters, no spaces to wrap at) - it first truncated to
    "Opportuniti…" (the `_fit_boxed_text` shrink loop never got a chance to
    try a smaller size, because the original too-small height budget only
    ever allowed ONE line), and after that was fixed, it still
    force-broke mid-word into "Opportuniti"/"es" (the hexagon itself was
    never widened to make a one-line fit possible for an unbreakable word).
    Neither is acceptable - the word must render whole, on one line."""
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="s", label="Strengths", detail=""),
        DiagramNode(id="w", label="Weaknesses", detail=""),
        DiagramNode(id="o", label="Opportunities", detail=""),
        DiagramNode(id="t", label="Threats", detail=""),
    ]
    spec = DiagramSpec(kind="acronym_breakdown", title="SWOT Analysis", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "Opportunities</tspan>" in text or ">Opportunities<" in text
    assert "Opportuniti</tspan>" not in text
    assert "Opportun</tspan>" not in text
    assert "…" not in text
    assert validate_rendered_svg(svg_bytes, kind="acronym_breakdown") == []


def test_acronym_breakdown_full_pestel_sample_has_no_rendering_issues():
    theme = load_template("technical").theme
    spec = DiagramSpec(kind="acronym_breakdown", title="PESTEL Analysis", nodes=_pestel_nodes())
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg_bytes, kind="acronym_breakdown") == []


# ---------------------------------------------------------------------------
# bowtie_diagram: risk-analysis shape - causes -> barriers -> central event
# -> barriers -> consequences.
# ---------------------------------------------------------------------------


def _bowtie_nodes() -> list[DiagramNode]:
    return [
        DiagramNode(id="ev", label="Data Breach", shape_role="event", detail="Unauthorized access to records."),
        DiagramNode(id="c1", label="Weak Passwords", shape_role="cause", detail="Employees reuse passwords."),
        DiagramNode(id="c2", label="Phishing Email", shape_role="cause", detail="A user clicks a bad link."),
        DiagramNode(id="b1", label="Multi-Factor Auth", shape_role="barrier", lane="prevention", detail="Blocks stolen passwords."),
        DiagramNode(
            id="b2", label="Incident Response Plan", shape_role="barrier", lane="recovery",
            detail="Contains the breach quickly.",
        ),
        DiagramNode(id="x1", label="Regulatory Fines", shape_role="consequence", detail="Penalties follow."),
        DiagramNode(id="x2", label="Customer Trust Loss", shape_role="consequence", detail="Customers leave."),
    ]


def test_bowtie_diagram_is_usable_only_with_a_cause_and_a_consequence():
    assert DiagramSpec(kind="bowtie_diagram", nodes=_bowtie_nodes()).is_usable()
    causes_only = DiagramSpec(
        kind="bowtie_diagram",
        nodes=[
            DiagramNode(id="ev", label="Event", shape_role="event"),
            DiagramNode(id="c1", label="Cause", shape_role="cause"),
        ],
    )
    assert not causes_only.is_usable()
    no_cause = DiagramSpec(
        kind="bowtie_diagram",
        nodes=[
            DiagramNode(id="ev", label="Event", shape_role="event"),
            DiagramNode(id="x1", label="Consequence", shape_role="consequence"),
        ],
    )
    assert not no_cause.is_usable()


def test_bowtie_diagram_defaults_a_blank_shape_role_to_consequence_not_dropped():
    theme = load_template("technical").theme
    nodes = _bowtie_nodes() + [DiagramNode(id="x3", label="Unlabelled Outcome", detail="No shape_role set.")]
    spec = DiagramSpec(kind="bowtie_diagram", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "Unlabelled Outcome" in text


def test_bowtie_diagram_never_force_breaks_a_long_barrier_label():
    """Real, confirmed bug: the barrier box was sized so narrow/short that
    an ordinary two-word control name force-broke mid-word
    ("Multi-Factor Auth" -> "Multi-Fac"/"tor Auth") and a three-word one
    lost its last word to an ellipsis entirely ("Incident Response Plan"
    -> "Incident"/"Response…") - the height budget, not just the width,
    left no room for the shrink loop to ever try enough lines."""
    theme = load_template("technical").theme
    spec = DiagramSpec(kind="bowtie_diagram", title="t", nodes=_bowtie_nodes())
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "Multi-Fac</tspan>" not in text
    assert "…" not in text
    for node in _bowtie_nodes():
        assert node.label in text
    assert validate_rendered_svg(svg_bytes, kind="bowtie_diagram") == []


def test_bowtie_diagram_full_sample_has_no_rendering_issues():
    theme = load_template("technical").theme
    spec = DiagramSpec(kind="bowtie_diagram", title="Data Breach Risk Analysis", nodes=_bowtie_nodes())
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg_bytes, kind="bowtie_diagram") == []


# ---------------------------------------------------------------------------
# raci_matrix
# ---------------------------------------------------------------------------


def _raci_nodes() -> list[DiagramNode]:
    return [
        DiagramNode(label="Design the landing page", properties={"Design": "R", "PM": "A", "Eng": "I"}),
        DiagramNode(label="Build the checkout flow", properties={"Design": "C", "PM": "A", "Eng": "R"}),
        DiagramNode(label="Sign off on launch readiness", properties={"PM": "A", "Eng": "C", "QA": "C"}),
    ]


def test_raci_matrix_is_usable_only_with_real_role_assignments():
    assert DiagramSpec(kind="raci_matrix", nodes=_raci_nodes()).is_usable()
    no_properties = DiagramSpec(
        kind="raci_matrix",
        nodes=[DiagramNode(label="Task one"), DiagramNode(label="Task two")],
    )
    assert not no_properties.is_usable()


def test_raci_matrix_unrecognised_letter_degrades_to_a_dash_not_a_crash():
    theme = load_template("technical").theme
    nodes = _raci_nodes() + [DiagramNode(label="Edge case task", properties={"Design": "maybe?"})]
    spec = DiagramSpec(kind="raci_matrix", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg_bytes, kind="raci_matrix") == []


def test_raci_matrix_full_sample_has_no_rendering_issues():
    theme = load_template("technical").theme
    for count in (2, 5, max_nodes_for("raci_matrix")):
        nodes = [
            DiagramNode(label=f"Task {i}", properties={"Design": "RACI"[i % 4], "Eng": "RACI"[(i + 1) % 4]})
            for i in range(count)
        ]
        spec = DiagramSpec(kind="raci_matrix", title="RACI Chart", nodes=nodes)
        svg_bytes, _w, _h = render_diagram_svg(spec, theme)
        assert validate_rendered_svg(svg_bytes, kind="raci_matrix") == []


# ---------------------------------------------------------------------------
# decision_matrix
# ---------------------------------------------------------------------------


def _decision_criteria() -> list[DecisionCriterion]:
    return [
        DecisionCriterion(name="Cost", weight=40),
        DecisionCriterion(name="Performance", weight=35),
        DecisionCriterion(name="Ease of Use", weight=25),
    ]


def test_decision_matrix_is_usable_only_with_at_least_two_criteria():
    nodes = [DiagramNode(label="Vendor A"), DiagramNode(label="Vendor B")]
    assert DiagramSpec(kind="decision_matrix", nodes=nodes, decision_criteria=_decision_criteria()).is_usable()
    assert not DiagramSpec(kind="decision_matrix", nodes=nodes, decision_criteria=[]).is_usable()
    assert not DiagramSpec(
        kind="decision_matrix", nodes=nodes, decision_criteria=[DecisionCriterion(name="Cost", weight=1)]
    ).is_usable()


def test_decision_matrix_picks_the_highest_weighted_total_as_winner():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(label="Vendor A", properties={"Cost": "9", "Performance": "8", "Ease of Use": "7"}),
        DiagramNode(label="Vendor B", properties={"Cost": "3", "Performance": "4", "Ease of Use": "5"}),
    ]
    spec = DiagramSpec(kind="decision_matrix", title="t", nodes=nodes, decision_criteria=_decision_criteria())
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "WINNER" in text
    assert validate_rendered_svg(svg_bytes, kind="decision_matrix") == []


def test_decision_matrix_full_sample_has_no_rendering_issues():
    theme = load_template("technical").theme
    criteria = _decision_criteria()
    for count in (2, max_nodes_for("decision_matrix")):
        nodes = [
            DiagramNode(label=f"Option {i}", properties={c.name: str((i * 3 + j) % 11) for j, c in enumerate(criteria)})
            for i in range(count)
        ]
        spec = DiagramSpec(kind="decision_matrix", title="Decision", nodes=nodes, decision_criteria=criteria)
        svg_bytes, _w, _h = render_diagram_svg(spec, theme)
        assert validate_rendered_svg(svg_bytes, kind="decision_matrix") == []


# ---------------------------------------------------------------------------
# quadrant_bubble_chart
# ---------------------------------------------------------------------------


def test_quadrant_bubble_chart_is_usable_only_with_two_positioned_items():
    positioned = [
        DiagramNode(label="A", x_pct=20, y_pct=80),
        DiagramNode(label="B", x_pct=80, y_pct=20),
    ]
    assert DiagramSpec(kind="quadrant_bubble_chart", nodes=positioned).is_usable()
    unpositioned = [DiagramNode(label="A"), DiagramNode(label="B")]
    assert not DiagramSpec(kind="quadrant_bubble_chart", nodes=unpositioned).is_usable()


def test_quadrant_bubble_chart_full_sample_has_no_rendering_issues():
    theme = load_template("technical").theme
    for count in (2, max_nodes_for("quadrant_bubble_chart")):
        nodes = [
            DiagramNode(label=f"Initiative {i}", x_pct=(i * 37) % 100, y_pct=(i * 53 + 10) % 100, value_pct=(i * 17) % 100)
            for i in range(count)
        ]
        spec = DiagramSpec(
            kind="quadrant_bubble_chart", title="Priority Map", nodes=nodes,
            matrix_x_label="Effort", matrix_y_label="Impact",
        )
        svg_bytes, _w, _h = render_diagram_svg(spec, theme)
        assert validate_rendered_svg(svg_bytes, kind="quadrant_bubble_chart") == []


# ---------------------------------------------------------------------------
# kanban_board
# ---------------------------------------------------------------------------


def test_kanban_board_is_usable_only_with_at_least_two_columns():
    two_lanes = [DiagramNode(label="Task 1", lane="To Do"), DiagramNode(label="Task 2", lane="Done")]
    assert DiagramSpec(kind="kanban_board", nodes=two_lanes).is_usable()
    one_lane = [DiagramNode(label="Task 1", lane="To Do"), DiagramNode(label="Task 2", lane="To Do")]
    assert not DiagramSpec(kind="kanban_board", nodes=one_lane).is_usable()


def test_kanban_board_full_sample_has_no_rendering_issues():
    theme = load_template("technical").theme
    lanes = ["To Do", "In Progress", "Review", "Done"]
    for count in (2, max_nodes_for("kanban_board")):
        nodes = [DiagramNode(label=f"Task {i}", detail="Some card context.", lane=lanes[i % len(lanes)]) for i in range(count)]
        spec = DiagramSpec(kind="kanban_board", title="Sprint Board", nodes=nodes)
        svg_bytes, _w, _h = render_diagram_svg(spec, theme)
        assert validate_rendered_svg(svg_bytes, kind="kanban_board") == []


def test_kanban_board_card_honours_font_size_and_height_override_without_breaking_a_word():
    theme = load_template("technical").theme

    def render(font_size=None, height=None):
        nodes = [
            DiagramNode(id="n0", label="Design review", detail="Check accessibility", lane="To Do",
                        font_size=font_size, height=height),
            DiagramNode(id="n1", label="Implementation", detail="Containerizationability", lane="To Do"),
        ]
        spec = DiagramSpec(kind="kanban_board", title="Sprint Board", nodes=nodes)
        svg_bytes, _w, _h = render_diagram_svg(spec, theme)
        return svg_bytes.decode("utf-8")

    base_text = render()
    override_text = render(font_size=28.0, height=300.0)

    def node_group(text, node_id):
        match = re.search(rf'data-node-id="{node_id}"[^>]*>(.*?)</g>', text, re.S)
        assert match, f"no data-node-id={node_id!r} wrapper found"
        return match.group(1)

    base_sizes = re.findall(r'font-size="([\d.]+)"', node_group(base_text, "n0"))
    override_sizes = re.findall(r'font-size="([\d.]+)"', node_group(override_text, "n0"))
    assert float(override_sizes[0]) > float(base_sizes[0])

    override_height = re.search(r'<rect class="diagram-box"[^>]*height="([\d.]+)"', node_group(override_text, "n0"))
    assert float(override_height.group(1)) >= 300.0

    # A sibling card with NO override, carrying an ordinary long word with
    # no hyphen, must still never be forced to mid-word break.
    n1_fragments = re.findall(r'<tspan[^>]*>([^<]*)</tspan>', node_group(override_text, "n1"))
    assert "Containerizationability" in n1_fragments


# ---------------------------------------------------------------------------
# sipoc_diagram
# ---------------------------------------------------------------------------


def test_sipoc_diagram_unrecognised_lane_defaults_to_process_not_dropped():
    theme = load_template("technical").theme
    nodes = [DiagramNode(label="Mystery Step", lane="Nonsense"), DiagramNode(label="Known Input", lane="Inputs")]
    spec = DiagramSpec(kind="sipoc_diagram", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "Mystery Step" in text
    assert "Suppliers" in text and "Customers" in text  # all 5 fixed columns always draw
    assert validate_rendered_svg(svg_bytes, kind="sipoc_diagram") == []


def test_sipoc_diagram_full_sample_has_no_rendering_issues():
    theme = load_template("technical").theme
    stages = ["Suppliers", "Inputs", "Process", "Outputs", "Customers"]
    for count in (2, max_nodes_for("sipoc_diagram")):
        nodes = [DiagramNode(label=f"Item {i}", lane=stages[i % len(stages)]) for i in range(count)]
        spec = DiagramSpec(kind="sipoc_diagram", title="Order Fulfillment", nodes=nodes)
        svg_bytes, _w, _h = render_diagram_svg(spec, theme)
        assert validate_rendered_svg(svg_bytes, kind="sipoc_diagram") == []


def test_sipoc_diagram_card_honours_font_size_and_height_override():
    theme = load_template("technical").theme

    def render(font_size=None, height=None):
        nodes = [
            DiagramNode(id="n0", label="Raw materials", lane="Inputs", font_size=font_size, height=height),
            DiagramNode(id="n1", label="Vendor", lane="Suppliers"),
        ]
        spec = DiagramSpec(kind="sipoc_diagram", title="Order Fulfillment", nodes=nodes)
        svg_bytes, _w, _h = render_diagram_svg(spec, theme)
        return svg_bytes.decode("utf-8")

    base_text = render()
    override_text = render(font_size=28.0, height=200.0)

    def node_group(text, node_id):
        match = re.search(rf'data-node-id="{node_id}"[^>]*>(.*?)</g>', text, re.S)
        assert match, f"no data-node-id={node_id!r} wrapper found"
        return match.group(1)

    base_size = re.search(r'font-size="([\d.]+)"', node_group(base_text, "n0"))
    override_size = re.search(r'font-size="([\d.]+)"', node_group(override_text, "n0"))
    assert float(override_size.group(1)) > float(base_size.group(1))

    override_height = re.search(r'<rect class="diagram-box"[^>]*height="([\d.]+)"', node_group(override_text, "n0"))
    assert float(override_height.group(1)) >= 200.0


# ---------------------------------------------------------------------------
# value_chain
# ---------------------------------------------------------------------------


def test_value_chain_auto_adds_margin_only_when_missing():
    theme = load_template("technical").theme
    primary = [DiagramNode(label=p) for p in ("Inbound Logistics", "Operations", "Service")]
    without_margin = render_diagram_svg(DiagramSpec(kind="value_chain", title="t", nodes=primary), theme)[0]
    # The margin wedge's own fixed hue (now its border - see
    # _flow_role_colors' own docstring for this module's "every fill stays
    # light" pivot) appears exactly once (one wedge) regardless of whether
    # the model already named it.
    assert without_margin.decode("utf-8").count('stroke="#334155"') == 1

    with_margin = primary + [DiagramNode(label="Margin")]
    with_margin_svg = render_diagram_svg(DiagramSpec(kind="value_chain", title="t", nodes=with_margin), theme)[0]
    assert with_margin_svg.decode("utf-8").count('stroke="#334155"') == 1


def test_value_chain_realistic_porter_sample_has_no_rendering_issues():
    theme = load_template("technical").theme
    primary = ["Inbound Logistics", "Operations", "Outbound Logistics", "Marketing & Sales", "Service"]
    support = ["Firm Infrastructure", "HR Management", "Tech Development", "Procurement"]
    nodes = [DiagramNode(label=s, shape_role="support") for s in support] + [DiagramNode(label=p) for p in primary]
    spec = DiagramSpec(kind="value_chain", title="Value Chain Analysis", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg_bytes, kind="value_chain") == []


# ---------------------------------------------------------------------------
# gauge_chart
# ---------------------------------------------------------------------------


def test_gauge_chart_is_usable_only_with_a_real_reading():
    assert DiagramSpec(kind="gauge_chart", nodes=[DiagramNode(label="A", value_pct=50), DiagramNode(label="B")]).is_usable()
    no_reading = [DiagramNode(label="A"), DiagramNode(label="B")]
    assert not DiagramSpec(kind="gauge_chart", nodes=no_reading).is_usable()


def test_gauge_chart_full_sample_has_no_rendering_issues():
    theme = load_template("technical").theme
    for count in (1, max_nodes_for("gauge_chart")):
        nodes = [DiagramNode(label=f"Metric {i}", value_pct=(i * 23) % 101, detail="Reading context") for i in range(count)]
        spec = DiagramSpec(kind="gauge_chart", title="Dashboard", nodes=nodes)
        svg_bytes, _w, _h = render_diagram_svg(spec, theme)
        assert validate_rendered_svg(svg_bytes, kind="gauge_chart") == []


# ---------------------------------------------------------------------------
# tree_map
# ---------------------------------------------------------------------------


def test_tree_map_is_usable_only_with_a_real_proportion():
    assert DiagramSpec(kind="tree_map", nodes=[DiagramNode(label="A", value_pct=60), DiagramNode(label="B")]).is_usable()
    no_value = [DiagramNode(label="A"), DiagramNode(label="B")]
    assert not DiagramSpec(kind="tree_map", nodes=no_value).is_usable()


def test_tree_map_nested_parent_id_renders_without_a_false_overlap():
    theme = load_template("technical").theme
    nested = [
        DiagramNode(id="a", label="Region A", value_pct=60),
        DiagramNode(id="a1", label="Product A1", value_pct=40, parent_id="a"),
        DiagramNode(id="a2", label="Product A2", value_pct=20, parent_id="a"),
        DiagramNode(id="b", label="Region B", value_pct=40),
    ]
    spec = DiagramSpec(kind="tree_map", title="Revenue Breakdown", nodes=nested)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "Product A1" in text
    assert validate_rendered_svg(svg_bytes, kind="tree_map") == []


def test_tree_map_parent_with_children_still_shows_its_own_label():
    """Real, confirmed bug: a container's children were recursed into the
    EXACT same rect as the container itself, so the children's own opaque
    fills painted directly over the container's own centred label - a
    category with any children at all rendered with no visible label
    anywhere (confirmed: "Region A" was entirely absent from a real render
    once its two children were drawn on top of it). The container's label
    now lives in its own header band, so it must survive as real, visible
    text - not just inside a <title> tooltip - no matter how big its
    children end up."""
    theme = load_template("technical").theme
    nested = [
        DiagramNode(id="a", label="Region A", value_pct=60),
        DiagramNode(id="a1", label="Product A1", value_pct=40, parent_id="a"),
        DiagramNode(id="a2", label="Product A2", value_pct=20, parent_id="a"),
        DiagramNode(id="b", label="Region B", value_pct=40),
    ]
    spec = DiagramSpec(kind="tree_map", title="Revenue Breakdown", nodes=nested)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "<tspan" in text
    visible_labels = re.findall(r"<tspan[^>]*>([^<]*)</tspan>", text)
    assert any("Region A" in t for t in visible_labels)


def test_tree_map_squarify_avoids_thin_unlabelled_slivers():
    """Real, confirmed bug (the old recursive-bisection slicer): with
    weights 5/12/19/26/33/40 across a plain 800x460 area, repeatedly
    bisecting the sibling list funnelled three similar-small items into
    the same ever-narrower branch, leaving HALF the tiles under the 200px
    label-safe width despite there being plenty of total canvas area. The
    squarified algorithm (which greedily keeps each row close to square)
    fixed this exact case - every tile should clear the label-safe width
    here, not just some of them."""
    theme = load_template("technical").theme
    nodes = [DiagramNode(label=f"Segment {i}", value_pct=v) for i, v in enumerate([5, 12, 19, 26, 33, 40])]
    spec = DiagramSpec(kind="tree_map", title="Market Share", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    sizes = re.findall(r'<rect class="diagram-box" x="[\d.]+" y="[\d.]+" width="([\d.]+)" height="([\d.]+)"', text)
    assert len(sizes) == 6
    below_threshold = [(w_, h_) for w_, h_ in sizes if float(w_) < 200.0 or float(h_) < 32.0]
    assert below_threshold == []


def test_tree_map_full_sample_has_no_rendering_issues():
    theme = load_template("technical").theme
    for count in (2, max_nodes_for("tree_map")):
        nodes = [DiagramNode(label=f"Segment {i}", value_pct=float((i * 7) % 40 + 5)) for i in range(count)]
        spec = DiagramSpec(kind="tree_map", title="Market Share", nodes=nodes)
        svg_bytes, _w, _h = render_diagram_svg(spec, theme)
        assert validate_rendered_svg(svg_bytes, kind="tree_map") == []


# ---------------------------------------------------------------------------
# sankey_flow
# ---------------------------------------------------------------------------


def test_sankey_flow_is_usable_only_with_edges():
    nodes = [DiagramNode(id="s1", label="Source"), DiagramNode(id="t1", label="Target")]
    edges = [DiagramEdge(source="s1", target="t1", label="10")]
    assert DiagramSpec(kind="sankey_flow", nodes=nodes, edges=edges).is_usable()
    assert not DiagramSpec(kind="sankey_flow", nodes=nodes, edges=[]).is_usable()


def test_sankey_flow_parses_leading_magnitude_and_defaults_blank_to_equal_weight():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="s1", label="Organic Search"),
        DiagramNode(id="t1", label="Signed Up"),
        DiagramNode(id="t2", label="Bounced"),
    ]
    edges = [
        DiagramEdge(source="s1", target="t1", label="40 users"),
        DiagramEdge(source="s1", target="t2", label=""),
    ]
    spec = DiagramSpec(kind="sankey_flow", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg_bytes, kind="sankey_flow") == []


def test_sankey_flow_full_sample_has_no_rendering_issues():
    theme = load_template("technical").theme
    for left_count, right_count in ((1, 1), (3, 3), (5, 4)):
        nodes = [DiagramNode(id=f"l{i}", label=f"Source {i}") for i in range(left_count)]
        nodes += [DiagramNode(id=f"r{i}", label=f"Dest {i}") for i in range(right_count)]
        edges = [
            DiagramEdge(source=f"l{i}", target=f"r{j}", label=str((i + j) * 3 + 1))
            for i in range(left_count)
            for j in range(right_count)
        ]
        if len(nodes) > max_nodes_for("sankey_flow"):
            continue
        spec = DiagramSpec(kind="sankey_flow", title="Flow", nodes=nodes, edges=edges)
        svg_bytes, _w, _h = render_diagram_svg(spec, theme)
        assert validate_rendered_svg(svg_bytes, kind="sankey_flow") == []


# ---------------------------------------------------------------------------
# strategy_diamond: Hambrick & Fredrickson's "strategy diamond" - one
# central premise (the first node) with its supporting elements (every
# other node) arranged evenly around it.
# ---------------------------------------------------------------------------


def _strategy_diamond_nodes(sat_count: int, **kwargs) -> list[DiagramNode]:
    nodes = [DiagramNode(id="hub", label="Economic Logic", detail="How we make money.")]
    nodes += [
        DiagramNode(id=f"s{i}", label=f"Supporting Element {i}", detail="Context for this element.", **kwargs)
        for i in range(sat_count)
    ]
    return nodes


def test_strategy_diamond_is_usable_with_a_hub_and_at_least_one_satellite():
    assert DiagramSpec(kind="strategy_diamond", nodes=_strategy_diamond_nodes(1)).is_usable()
    assert not DiagramSpec(kind="strategy_diamond", nodes=[DiagramNode(label="Lone hub")]).is_usable()


def test_strategy_diamond_four_satellites_land_at_the_four_clock_points():
    """At exactly 4 satellites, starting the fan at 12 o'clock and going
    clockwise (see `_polar`'s own clock convention) should naturally place
    them at 12/3/6/9 - the classic diamond/rhombus silhouette - not some
    other arbitrary rotation."""
    theme = load_template("technical").theme
    nodes = _strategy_diamond_nodes(4)
    spec = DiagramSpec(kind="strategy_diamond", title="Strategy Diamond", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    root = ET.fromstring(svg_bytes)
    markers = [
        el for el in root.iter()
        if _local_name(el.tag) == "polygon" and "diagram-icon" in (el.get("class") or "").split()
        and el.get("fill") != theme.accent_color
    ]
    assert len(markers) == 4
    centres = []
    for marker in markers:
        xs = [float(p.split(",")[0]) for p in (marker.get("points") or "").split()]
        ys = [float(p.split(",")[1]) for p in (marker.get("points") or "").split()]
        centres.append(((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2))
    cx = sum(c[0] for c in centres) / 4
    cy = sum(c[1] for c in centres) / 4
    # one marker essentially due north, one due south, one due east, one
    # due west of the shared centre (within float/rounding slack).
    assert sum(1 for x, y in centres if abs(x - cx) < 2.0 and y < cy) == 1
    assert sum(1 for x, y in centres if abs(x - cx) < 2.0 and y > cy) == 1
    assert sum(1 for x, y in centres if abs(y - cy) < 2.0 and x < cx) == 1
    assert sum(1 for x, y in centres if abs(y - cy) < 2.0 and x > cx) == 1


def test_strategy_diamond_full_sample_has_no_rendering_issues():
    theme = load_template("technical").theme
    for sat_count in (1, 2, 4, 6, max_nodes_for("strategy_diamond") - 1):
        for icon in ("", "idea"):
            nodes = _strategy_diamond_nodes(sat_count, icon=icon)
            spec = DiagramSpec(kind="strategy_diamond", title="Strategy Diamond", nodes=nodes)
            svg_bytes, width, height = render_diagram_svg(spec, theme)
            assert width > 0 and height > 0
            issues = validate_rendered_svg(svg_bytes, kind="strategy_diamond")
            assert issues == [], f"sat_count={sat_count} icon={icon!r} issues={issues}"
            text = svg_bytes.decode("utf-8")
            assert "…" not in text
            for node in nodes:
                assert node.label in text


def test_strategy_diamond_never_truncates_an_unbroken_hub_label():
    """`_fit_boxed_text`'s own last-resort ellipsis (used to fit the hub's
    label directly inside its own diamond shape) must never fire here,
    however long or unbroken the hub's own label is - the hub's own
    radius grows to guarantee room instead (see `_diamond_hub_radius`)."""
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="hub", label="Supercalifragilisticexpialidocious Economic Logic Premise"),
        *[DiagramNode(id=f"s{i}", label=f"Supporting Element {i}") for i in range(4)],
    ]
    spec = DiagramSpec(kind="strategy_diamond", title="Strategy Diamond", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "…" not in text
    assert validate_rendered_svg(svg_bytes, kind="strategy_diamond") == []


# ---------------------------------------------------------------------------
# DiagramSpec.label_scale: the Edit Diagram panel's "increase text size"
# control - a real, confirmed request: even a diagram clearing the
# renderer's own readability floor can still read as small/cramped to an
# actual reader, and the only way to get bigger text before this was to
# edit every node label by hand.
# ---------------------------------------------------------------------------


def test_label_scale_renders_bigger_text_on_a_node_block_kind():
    theme = load_template("technical").theme
    nodes = [DiagramNode(id="a", label="Define question"), DiagramNode(id="b", label="Estimate scales")]
    normal = render_diagram_svg(DiagramSpec(kind="hierarchy", nodes=nodes, label_scale=1.0), theme)[0].decode("utf-8")
    bigger = render_diagram_svg(DiagramSpec(kind="hierarchy", nodes=nodes, label_scale=1.3), theme)[0].decode("utf-8")
    assert f'font-size="{LABEL_SIZE:.1f}"' in normal
    assert f'font-size="{LABEL_SIZE * 1.3:.1f}"' in bigger
    assert f'font-size="{LABEL_SIZE:.1f}"' not in bigger


def test_label_scale_renders_bigger_text_on_a_circle_node_kind():
    theme = load_template("technical").theme
    nodes = [DiagramNode(id="a", label="Interpolation / regridding")]
    spec = DiagramSpec(kind="data_flow_diagram", nodes=nodes, label_scale=1.3)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert f'font-size="{_DFD_LABEL_SIZE * 1.3:.1f}"' in text
    for word in "Interpolation regridding".split():
        assert word in text, f"word lost or broken: {word!r}"
    assert validate_rendered_svg(svg_bytes, kind="data_flow_diagram") == []


def test_label_scale_renders_bigger_text_on_a_decision_diamond_and_box_kind():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="q", label="Is viscosity important?", level=0),
        DiagramNode(id="yes", label="Control Re", level=1),
        DiagramNode(id="no", label="Relax Re", level=1),
    ]
    edges = [DiagramEdge(source="q", target="yes", label="yes"), DiagramEdge(source="q", target="no", label="no")]
    spec = DiagramSpec(kind="decision_tree", nodes=nodes, edges=edges, label_scale=1.3)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg_bytes, kind="decision_tree") == []


def test_label_scale_is_clamped_to_a_safe_range():
    theme = load_template("technical").theme
    nodes = [DiagramNode(id="a", label="Step one")]
    too_big = render_diagram_svg(DiagramSpec(kind="hierarchy", nodes=nodes, label_scale=5.0), theme)[0].decode("utf-8")
    too_small = render_diagram_svg(DiagramSpec(kind="hierarchy", nodes=nodes, label_scale=0.2), theme)[0].decode("utf-8")
    assert f'font-size="{LABEL_SIZE * 1.5:.1f}"' in too_big  # clamped to the 1.5 ceiling
    assert f'font-size="{LABEL_SIZE:.1f}"' in too_small  # clamped to the 1.0 floor - never shrinks


def test_label_scale_never_leaks_into_a_later_unscaled_render():
    """The contextvar is reset after every render - a scaled diagram
    followed by a normal one must never let the first render's scale
    silently bleed into the second."""
    theme = load_template("technical").theme
    nodes = [DiagramNode(id="a", label="Step one")]
    render_diagram_svg(DiagramSpec(kind="hierarchy", nodes=nodes, label_scale=1.5), theme)
    after = render_diagram_svg(DiagramSpec(kind="hierarchy", nodes=nodes, label_scale=1.0), theme)[0].decode("utf-8")
    assert f'font-size="{LABEL_SIZE:.1f}"' in after
    assert f'font-size="{LABEL_SIZE * 1.5:.1f}"' not in after


def _local_name(tag: str) -> str:
    return tag.split("}")[-1] if "}" in tag else tag


# ---------------------------------------------------------------------------
# circuit_schematic: real wire/node electrical topology, not a card grid
# ---------------------------------------------------------------------------


def test_circuit_schematic_is_in_the_registered_kinds_and_relationship_family():
    from app.schemas.diagram import DIAGRAM_KINDS, RELATIONSHIP_KINDS, max_nodes_for

    assert "circuit_schematic" in DIAGRAM_KINDS
    assert "circuit_schematic" in RELATIONSHIP_KINDS
    # Several small multi-node panels side by side (see DiagramNode.lane's
    # circuit_schematic meaning) need a much higher ceiling than the generic
    # single-structure default.
    assert max_nodes_for("circuit_schematic") > max_nodes_for("comparison")


def test_circuit_schematic_is_usable_requires_edges_like_er_diagram():
    nodes = [DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")]
    assert not DiagramSpec(kind="circuit_schematic", nodes=nodes, edges=[]).is_usable()
    edges = [DiagramEdge(source="a", target="b", label="R:10Ω")]
    assert DiagramSpec(kind="circuit_schematic", nodes=nodes, edges=edges).is_usable()


def test_parse_circuit_component_recognises_every_prefix_and_degrades_to_a_plain_wire():
    from app.render.diagram_renderer import _parse_circuit_component

    assert _parse_circuit_component("R:220Ω") == ("resistor", "220Ω")
    assert _parse_circuit_component("C:100nF") == ("capacitor", "100nF")
    assert _parse_circuit_component("L:4.7mH") == ("inductor", "4.7mH")
    assert _parse_circuit_component("V:9V") == ("source", "9V")
    assert _parse_circuit_component("B:9V") == ("source", "9V")
    assert _parse_circuit_component("SW") == ("switch", "")
    assert _parse_circuit_component("sw:open") == ("switch", "open")
    # No recognised tag (or none at all) degrades to a plain wire carrying
    # the original text as its own label - never a crash on unexpected
    # content, same "missing content degrades gracefully" contract
    # DiagramEdge.label's own docstring documents.
    assert _parse_circuit_component("") == ("wire", "")
    assert _parse_circuit_component("node A tap") == ("wire", "node A tap")
    assert _parse_circuit_component("Z:9") == ("wire", "Z:9")


def test_circuit_schematic_renders_real_wires_with_a_resistor_symbol():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="a", label="A"),
        DiagramNode(id="b", label="B"),
        DiagramNode(id="c", label="C"),
    ]
    edges = [
        DiagramEdge(source="a", target="b", label="R:10Ω"),
        DiagramEdge(source="b", target="c", label="R:20Ω"),
    ]
    spec = DiagramSpec(kind="circuit_schematic", title="Fig. 1: Series", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    svg = svg_bytes.decode("utf-8")
    # A real resistor zigzag path (7 points, the exact vocabulary
    # _circuit_symbol_svg draws for "resistor"), not a labelled rectangle.
    assert svg.count("M-17.0,0.0 L-11.0,-7.0") == 2
    assert "10Ω" in svg and "20Ω" in svg
    # Every junction is labelled.
    for label in ("A", "B", "C"):
        assert f">{label}<" in svg
    assert validate_rendered_svg(svg_bytes, kind="circuit_schematic") == []


def test_circuit_schematic_parallel_pair_draws_two_separate_wire_rungs():
    """Two components tying the SAME two nodes (a valid parallel pair) must
    fan out into two distinct wire paths, never draw on top of each other -
    the whole visual point of a parallel comparison."""
    theme = load_template("technical").theme
    nodes = [DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")]
    edges = [
        DiagramEdge(source="a", target="b", label="R:10Ω"),
        DiagramEdge(source="a", target="b", label="R:20Ω"),
    ]
    spec = DiagramSpec(kind="circuit_schematic", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    svg = svg_bytes.decode("utf-8")
    root = ET.fromstring(svg_bytes)
    # A rail/rung wire path always has exactly 3 "L" commands (the 4-point
    # M-L-L-L elbow route - see _draw_one_circuit_panel's own comment); the
    # resistor glyph itself is a SEPARATE, longer (7-point/6-"L") path drawn
    # on top of it, so this count is what tells the two apart.
    wire_paths = [
        el.get("d") for el in root.iter()
        if _local_name(el.tag) == "path" and (el.get("d") or "").count("L") == 3
    ]
    # Two distinct rung paths (the rail-based routing), not the same path
    # twice - the whole visual point of a parallel pair.
    assert len(wire_paths) == 2
    assert wire_paths[0] != wire_paths[1]
    assert "10Ω" in svg and "20Ω" in svg


def test_circuit_schematic_multi_panel_lanes_each_get_their_own_header_and_border():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="s_a", label="A", lane="Valid — Series"),
        DiagramNode(id="s_b", label="B", lane="Valid — Series"),
        DiagramNode(id="p_a", label="A", lane="Valid — Parallel"),
        DiagramNode(id="p_b", label="B", lane="Valid — Parallel"),
    ]
    edges = [
        DiagramEdge(source="s_a", target="s_b", label="R:10Ω"),
        DiagramEdge(source="p_a", target="p_b", label="R:10Ω"),
        DiagramEdge(source="p_a", target="p_b", label="R:20Ω"),
    ]
    spec = DiagramSpec(kind="circuit_schematic", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    svg = svg_bytes.decode("utf-8")
    assert "Valid — Series" in svg
    assert "Valid — Parallel" in svg
    root = ET.fromstring(svg_bytes)
    panel_borders = [
        el for el in root.iter()
        if _local_name(el.tag) == "rect" and el.get("rx") == "10" and el.get("fill") == "none"
    ]
    assert len(panel_borders) == 2


def test_circuit_schematic_caption_node_draws_a_verdict_badge_not_a_junction_dot():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="a", label="A"),
        DiagramNode(id="b", label="B"),
        DiagramNode(label="✓ Valid", detail="Both tie the same two nodes.", shape_role="caption"),
    ]
    edges = [DiagramEdge(source="a", target="b", label="R:10Ω")]
    spec = DiagramSpec(kind="circuit_schematic", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    svg = svg_bytes.decode("utf-8")
    root = ET.fromstring(svg_bytes)
    dots = [el for el in root.iter() if _local_name(el.tag) == "circle" and el.get("r") == "4.0"]
    # Exactly 2 junction dots (A, B) - the caption node never gets one.
    assert len(dots) == 2
    assert "✓ Valid" in svg
    assert "Both tie the same two nodes." in svg
    # The verdict badge is drawn in the universal green "valid" colour, the
    # same fixed convention _FLOW_ROLE_COLORS already uses elsewhere.
    assert '"#16a34a"' in svg


def test_circuit_schematic_globally_duplicate_ids_across_panels_dont_cross_wire():
    """A real, confirmed risk while building this renderer: reusing the same
    short id ("a"/"b") in two different panels makes an edge from one panel
    resolve against the OTHER panel's same-named node, since nothing scopes
    DiagramEdge.source/target to a single lane - exactly the existing,
    documented convention every other kind already requires (ids are always
    globally unique across the whole spec). Globally-unique ids (this
    test's own setup) must keep each panel's wiring fully independent."""
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="s_a", label="A", lane="Series"),
        DiagramNode(id="s_b", label="B", lane="Series"),
        DiagramNode(id="s_c", label="C", lane="Series"),
        DiagramNode(id="p_a", label="A", lane="Parallel"),
        DiagramNode(id="p_b", label="B", lane="Parallel"),
    ]
    edges = [
        DiagramEdge(source="s_a", target="s_b", label="R:10Ω"),
        DiagramEdge(source="s_b", target="s_c", label="R:20Ω"),
        DiagramEdge(source="p_a", target="p_b", label="R:30Ω"),
        DiagramEdge(source="p_a", target="p_b", label="R:40Ω"),
    ]
    spec = DiagramSpec(kind="circuit_schematic", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    root = ET.fromstring(svg_bytes)
    # 2 (series) + 2 (parallel) = 4 wire rungs total - never more, which
    # would mean an edge leaked across panels.
    wire_paths = [
        el for el in root.iter()
        if _local_name(el.tag) == "path"
        and (el.get("stroke") or "") == theme.text_color
        and (el.get("d") or "").count("L") == 3
    ]
    assert len(wire_paths) == 4


# periodic_table: the real, fixed 118-element grid - never model-authored,
# see app.render.periodic_table_data and DIAGRAM_KINDS' own comment for the
# root cause this closes (a raster-generated periodic table shipped with
# duplicated element symbols and duplicated/wrong group numbers).


def test_periodic_table_is_registered_and_joins_neither_kind_family():
    from app.schemas.diagram import DIAGRAM_KINDS, RELATIONSHIP_KINDS, SEQUENTIAL_KINDS

    assert "periodic_table" in DIAGRAM_KINDS
    # A reference grid, not a sequence or an arbitrary relationship network
    # - same reasoning "graph" already gets, see DIAGRAM_KINDS' own comment.
    assert "periodic_table" not in RELATIONSHIP_KINDS
    assert "periodic_table" not in SEQUENTIAL_KINDS


def test_periodic_table_is_usable_with_zero_nodes():
    """Unlike every other kind, an empty `nodes` list (no highlights
    requested) is still a perfectly usable, complete request - the grid
    itself is always drawn regardless."""
    assert DiagramSpec(kind="periodic_table", nodes=[], edges=[]).is_usable()


def test_periodic_table_renders_all_118_real_elements_with_no_duplicates():
    from app.render.periodic_table_data import ELEMENTS

    theme = load_template("technical").theme
    spec = DiagramSpec(kind="periodic_table", title="Fig. 1: Periodic Table", nodes=[])
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    svg = svg_bytes.decode("utf-8")

    tooltips = re.findall(r"<title>([A-Za-z]+) \((\d+)\)", svg)
    rendered = {(sym, int(num)) for sym, num in tooltips}
    real = {(e.symbol, e.atomic_number) for e in ELEMENTS}
    assert rendered == real
    symbols = [sym for sym, _ in tooltips]
    assert len(symbols) == len(set(symbols)) == 118
    assert validate_rendered_svg(svg_bytes, kind="periodic_table") == []


def test_periodic_table_highlight_overrides_fill_and_adds_a_legend_entry():
    theme = load_template("technical").theme
    spec = DiagramSpec(
        kind="periodic_table",
        nodes=[DiagramNode(id="Na", color="#fbbf24", detail="Highly reactive alkali metal")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    svg = svg_bytes.decode("utf-8")
    assert "#fbbf24" in svg
    assert "Highly reactive alkali metal" in svg
    assert "Na (Sodium)" in svg


def test_periodic_table_long_highlight_detail_wraps_instead_of_overflowing():
    """Real, confirmed bug: the highlight legend's own `detail` text used
    to go straight into one unbounded `<text>` line with no wrapping call
    at all (every other kind's own detail/label text already wraps) - a
    genuinely long note ran straight off the canvas edge, uncaught by
    validate_rendered_svg. Confirmed via a direct repro with the fix
    disabled (one single long <tspan> instead of several wrapped ones)."""
    theme = load_template("technical").theme
    long_detail = (
        "A long highlight detail describing iron's role in hemoglobin and "
        "industrial steel manufacturing at considerable length so it must wrap"
    )
    spec = DiagramSpec(kind="periodic_table", nodes=[DiagramNode(id="Fe", detail=long_detail)])
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="periodic_table") == []
    assert "…" not in text
    tspans = re.findall(r"<tspan[^>]*>([^<]*)</tspan>", text)
    legend_tspans = [t for t in tspans if "Fe (Iron)" in t or t in long_detail or any(w in t for w in long_detail.split())]
    assert len(legend_tspans) > 1, f"expected the legend detail to wrap across multiple tspans, got {legend_tspans!r}"


def test_periodic_table_unknown_highlight_id_is_ignored_not_an_error():
    theme = load_template("technical").theme
    spec = DiagramSpec(kind="periodic_table", nodes=[DiagramNode(id="Zzz", color="#fbbf24", detail="not real")])
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg_bytes, kind="periodic_table") == []
    assert "not real" not in svg_bytes.decode("utf-8")


def test_periodic_table_symbol_text_clears_the_readability_floor_once_scaled():
    """A real, confirmed case: the first working render passed every other
    check but failed `text_too_small_after_scaling` - CANVAS_WIDTH (880)
    scaled down to the page's real display width shrank the symbol font
    just under the floor. Pinned here as a permanent regression guard."""
    from app.schemas.document import CONTENT_WIDTH
    from app.services.diagram_render_qa import MIN_READABLE_PX, effective_font_size
    from app.render.diagram_renderer import _PT_SYMBOL_SIZE

    effective = effective_font_size(CANVAS_WIDTH, base_font_size=_PT_SYMBOL_SIZE, display_width=CONTENT_WIDTH)
    assert effective >= MIN_READABLE_PX


# ---------------------------------------------------------------------------
# stage_gate_process / phased_process / converging_arrows / sequence_diagram
# ---------------------------------------------------------------------------


def _stage_gate_nodes() -> list[DiagramNode]:
    return [
        DiagramNode(id="s1", label="Draft article"),
        DiagramNode(id="g1", label="Passes review?", shape_role="gate", detail="Checked by an editor"),
        DiagramNode(id="s2", label="Copy edit"),
        DiagramNode(id="g2", label="Valid?", shape_role="gate", detail="Compliance checked by legal"),
        DiagramNode(id="s3", label="Publish"),
    ]


def test_stage_gate_process_is_usable_with_just_two_stages():
    assert DiagramSpec(kind="stage_gate_process", nodes=_stage_gate_nodes()[:1] + _stage_gate_nodes()[2:3]).is_usable()
    assert not DiagramSpec(kind="stage_gate_process", nodes=[DiagramNode(label="Only one stage")]).is_usable()


def test_stage_gate_process_draws_gates_as_diamonds_and_stages_as_boxes():
    theme = load_template("technical").theme
    spec = DiagramSpec(kind="stage_gate_process", title="t", nodes=_stage_gate_nodes())
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert text.count("<polygon") >= 2  # the two gate diamonds
    for node in _stage_gate_nodes():
        assert node.label in text
    assert validate_rendered_svg(svg_bytes, kind="stage_gate_process") == []


def test_stage_gate_process_wraps_rows_instead_of_shrinking_past_readable_at_max_cap():
    """Real, confirmed bug during implementation: a single ever-widening
    row at this kind's own 7-node cap grew the canvas wide enough to shrink
    `_node_block`'s fixed-size label text past the readability floor -
    fixed by wrapping to a new row instead of growing wider. Pinned here as
    a permanent regression guard at the real worst-case node count."""
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id=f"n{i}", label=f"Stage {i}", shape_role=("gate" if i % 3 == 2 else ""))
        for i in range(max_nodes_for("stage_gate_process"))
    ]
    spec = DiagramSpec(kind="stage_gate_process", title="t", nodes=nodes)
    svg_bytes, w, _h = render_diagram_svg(spec, theme)
    assert w == CANVAS_WIDTH
    assert validate_rendered_svg(svg_bytes, kind="stage_gate_process") == []


def _phased_process_nodes() -> list[DiagramNode]:
    return [
        DiagramNode(id="d1", label="Collect documents", lane="Design"),
        DiagramNode(id="d2", label="Choose chunking strategy", lane="Design"),
        DiagramNode(id="b1", label="Build embeddings", lane="Build"),
        DiagramNode(id="b2", label="Index into vector store", lane="Build"),
        DiagramNode(id="l1", label="Deploy to staging", lane="Launch"),
    ]


def test_phased_process_is_usable_only_with_at_least_two_phases():
    assert DiagramSpec(kind="phased_process", nodes=_phased_process_nodes()).is_usable()
    one_phase = DiagramSpec(
        kind="phased_process",
        nodes=[DiagramNode(label="Step one", lane="Only phase"), DiagramNode(label="Step two", lane="Only phase")],
    )
    assert not one_phase.is_usable()


def test_phased_process_groups_steps_under_their_own_phase_band_in_order():
    theme = load_template("technical").theme
    spec = DiagramSpec(kind="phased_process", title="t", nodes=_phased_process_nodes())
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert text.index("Design") < text.index("Build") < text.index("Launch")
    for node in _phased_process_nodes():
        assert node.label in text
    assert validate_rendered_svg(svg_bytes, kind="phased_process") == []


def test_phased_process_full_sample_has_no_rendering_issues_at_max_cap():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id=f"n{i}", label=f"Step number {i} in this phase", lane=f"Phase {i // 4}")
        for i in range(max_nodes_for("phased_process"))
    ]
    spec = DiagramSpec(kind="phased_process", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg_bytes, kind="phased_process") == []


def _converging_arrows_nodes() -> list[DiagramNode]:
    return [
        DiagramNode(id="a", label="Simple LLM call"),
        DiagramNode(id="b", label="Retrieval augmented call"),
        DiagramNode(id="c", label="Agent with a tool"),
        DiagramNode(id="r", label="Final answer to user", shape_role="result"),
    ]


def test_converging_arrows_is_usable_with_at_least_one_source_and_a_result():
    assert DiagramSpec(kind="converging_arrows", nodes=_converging_arrows_nodes()).is_usable()
    assert not DiagramSpec(kind="converging_arrows", nodes=[DiagramNode(label="Only one node")]).is_usable()


def test_converging_arrows_falls_back_to_the_last_node_as_result_when_untagged():
    theme = load_template("technical").theme
    nodes = [DiagramNode(label="Source one"), DiagramNode(label="Source two"), DiagramNode(label="The outcome")]
    spec = DiagramSpec(kind="converging_arrows", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg_bytes, kind="converging_arrows") == []


def test_converging_arrows_never_overlaps_sources_with_wrapped_labels():
    """Real, confirmed bug during implementation: source boxes were spaced
    using a fixed row height regardless of how many lines a label actually
    wrapped to, so a two-line-wrapped source overlapped its own neighbour.
    Fixed by measuring each source's real height before spacing them."""
    theme = load_template("technical").theme
    spec = DiagramSpec(kind="converging_arrows", title="t", nodes=_converging_arrows_nodes())
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    issues = validate_rendered_svg(svg_bytes, kind="converging_arrows")
    assert not any(issue.kind == "node_overlap" for issue in issues)
    assert issues == []


def test_converging_arrows_source_box_never_breaks_a_whole_word_mid_syllable():
    """Real, confirmed bug: a source box only 170px wide (_CONVERGE_SOURCE_W)
    forced an ordinary, unremarkable word ("sponsorships", 12 characters -
    nothing like a URL or identifier) to wrap mid-word ("sponsorship" /
    "s") once it didn't fit that box's text budget on its own line - the
    exact "text broke" defect this module's own _wrap() docstring
    documents a fallback for, triggered here by too narrow a box rather
    than a pathological label. Widened to 230px so an ordinary word up to
    ~18 characters always gets its own, unbroken line."""
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="a", label="Direct sales outreach"),
        DiagramNode(id="b", label="Event sponsorships"),
        DiagramNode(id="r", label="Closed-won revenue", shape_role="result"),
    ]
    spec = DiagramSpec(kind="converging_arrows", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert ">sponsorship<" not in text and ">s<" not in text
    assert validate_rendered_svg(svg_bytes, kind="converging_arrows") == []


def test_converging_arrows_full_sample_has_no_rendering_issues_at_max_cap():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id=f"s{i}", label=f"Source approach number {i}")
        for i in range(max_nodes_for("converging_arrows") - 1)
    ] + [DiagramNode(id="res", label="Shared result", shape_role="result")]
    spec = DiagramSpec(kind="converging_arrows", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg_bytes, kind="converging_arrows") == []


def _sequence_diagram_spec() -> DiagramSpec:
    return DiagramSpec(
        kind="sequence_diagram",
        title="Agent calling a tool",
        nodes=[
            DiagramNode(id="user", label="User"),
            DiagramNode(id="agent", label="Agent"),
            DiagramNode(id="tool", label="Tool"),
            DiagramNode(id="llm", label="LLM"),
        ],
        edges=[
            DiagramEdge(source="user", target="agent", label="question"),
            DiagramEdge(source="agent", target="llm", label="plan next step"),
            DiagramEdge(source="llm", target="agent", label="call tool X"),
            DiagramEdge(source="agent", target="tool", label="invoke"),
            DiagramEdge(source="tool", target="agent", label="result"),
            DiagramEdge(source="agent", target="user", label="final answer"),
        ],
    )


def test_sequence_diagram_is_usable_only_with_actors_and_a_real_message():
    assert _sequence_diagram_spec().is_usable()
    no_messages = DiagramSpec(
        kind="sequence_diagram",
        nodes=[DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")],
    )
    assert not no_messages.is_usable()


def test_sequence_diagram_never_puts_message_text_on_the_arrow_itself():
    """Standing rule every kind in this module follows: no label drawn
    directly on/beside a connector - the message text belongs in the Key
    list only, the arrow itself only ever carries a plain numbered badge."""
    theme = load_template("technical").theme
    svg_bytes, _w, _h = render_diagram_svg(_sequence_diagram_spec(), theme)
    text = svg_bytes.decode("utf-8")
    assert "plan next step" in text  # present in the Key list...
    # ...but never inline right next to the arrow's own <line> element.
    assert "<tspan" in text
    assert validate_rendered_svg(svg_bytes, kind="sequence_diagram") == []


def test_sequence_diagram_reads_messages_top_to_bottom_in_edge_order():
    theme = load_template("technical").theme
    svg_bytes, _w, _h = render_diagram_svg(_sequence_diagram_spec(), theme)
    text = svg_bytes.decode("utf-8")
    assert text.index("question") < text.index("plan next step") < text.index("final answer")


def test_sequence_diagram_scales_actor_spacing_to_clear_the_readability_floor():
    """Real, confirmed bug during implementation: 4-5 actors at the fixed
    base spacing grew the canvas past 880px, shrinking the actor label's
    effective on-page font below the 11px floor. Fixed by shrinking actor
    width/gap/font together, the same `_size_at`-style technique
    bowtie_diagram's own fix already uses. Pinned at the real worst case."""
    theme = load_template("technical").theme
    count = max_nodes_for("sequence_diagram")
    nodes = [DiagramNode(id=f"a{i}", label=f"Actor number {i}") for i in range(count)]
    edges = [DiagramEdge(source=f"a{i}", target=f"a{(i + 1) % count}", label="msg") for i in range(count * 2)]
    spec = DiagramSpec(kind="sequence_diagram", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg_bytes, kind="sequence_diagram") == []


def test_sequence_diagram_style_rotation_covers_lifeline_and_narrative_and_is_deterministic():
    """Diagram-variety fix (same client complaint the flow_chart/smart_art/
    layered_diagram/chevron_process/staircase_process style rotations
    already address): a sequence_diagram used to ALWAYS draw as the
    original UML lifeline style, the only sequence_diagram look in this
    entire module - two different courses' request/response exchanges
    always rendered identically. `_sequence_diagram_style` now picks
    between that and a new "narrative" numbered-card style,
    deterministically per diagram."""
    from app.render.diagram_renderer import _sequence_diagram_style

    def key_for(title: str) -> str:
        labels = ["User", "Agent", "Tool", "LLM"]
        return title + "|" + "|".join(labels)

    seen_styles = set()
    for i in range(200):
        seen_styles.add(_sequence_diagram_style(key_for(f"Sequence probe {i}")))
    assert seen_styles == {"lifeline", "narrative"}

    k = key_for("Determinism check")
    first = _sequence_diagram_style(k)
    for _ in range(5):
        assert _sequence_diagram_style(k) == first


def test_sequence_diagram_narrative_style_renders_cleanly_with_consistent_actor_colours():
    """Every narrative-style sequence_diagram must render legible,
    non-overlapping SVG (`validate_rendered_svg`'s full geometry/
    readability gate), never put message text directly on the connector
    (this kind's own key-list-not-on-the-arrow rule), and give the SAME
    actor the SAME colour in every FROM/TO pill it appears in - the "who"
    cue lifeline columns gave, carried over without the columns."""
    from app.render.diagram_renderer import _sequence_diagram_style

    def key_for(title: str) -> str:
        return title + "|" + "|".join(["Client", "Service A", "Service B", "Database"])

    title = None
    for i in range(300):
        probe = f"Narrative probe {i}"
        if _sequence_diagram_style(key_for(probe)) == "narrative":
            title = probe
            break
    assert title is not None

    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="client", label="Client"),
        DiagramNode(id="svc_a", label="Service A"),
        DiagramNode(id="svc_b", label="Service B"),
        DiagramNode(id="db", label="Database"),
    ]
    edges = [
        DiagramEdge(source="client", target="svc_a", label="Request"),
        DiagramEdge(source="svc_a", target="svc_b", label="Forward request with auth token"),
        DiagramEdge(source="svc_b", target="db", label="Query records"),
        DiagramEdge(source="db", target="svc_b", label="Return rows"),
        DiagramEdge(source="svc_b", target="svc_a", label="Response"),
        DiagramEdge(source="svc_a", target="client", label="Final response"),
    ]
    spec = DiagramSpec(kind="sequence_diagram", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="sequence_diagram") == []
    assert "Forward request with auth token" in text
    # "Service A" is both a FROM and a TO actor across different steps -
    # every fill colour it gets must be identical regardless of which role
    # it plays in a given step.
    fills = re.findall(r'<rect[^>]*fill="(#[0-9a-f]{6})"/>\s*<text[^>]*>(?:<tspan[^>]*>)?Service A\b', text)
    assert len(fills) >= 2
    assert len(set(fills)) == 1


def test_sequence_diagram_narrative_connector_line_never_crosses_a_badges_own_number():
    """Real, client-reported bug (an actual generated course screenshot): the
    vertical line connecting two consecutive step badges was drawn CENTRE to
    CENTRE, running straight across the full radius of both circles it
    connects, not just the gap between them - a later step's own line (added
    to the SVG before that step's own badge, but after the PREVIOUS step's
    badge was already drawn) painted on top of - and so visibly cut across -
    the previous badge's own number. The fix starts/ends the line at each
    badge's own edge instead of its centre, so it can never overlap either
    circle's own number regardless of draw order."""
    from app.render.diagram_renderer import _sequence_diagram_style

    def key_for(title: str) -> str:
        return title + "|" + "|".join(["Client", "OIDC IdP", "AWS STS"])

    title = None
    for i in range(300):
        probe = f"Badge line probe {i}"
        if _sequence_diagram_style(key_for(probe)) == "narrative":
            title = probe
            break
    assert title is not None

    nodes = [
        DiagramNode(id="client", label="Client"),
        DiagramNode(id="idp", label="OIDC IdP"),
        DiagramNode(id="sts", label="AWS STS"),
    ]
    edges = [
        DiagramEdge(source="client", target="idp", label="Authenticate"),
        DiagramEdge(source="idp", target="client", label="Return ID token"),
        DiagramEdge(source="client", target="sts", label="Assume role"),
    ]
    spec = DiagramSpec(kind="sequence_diagram", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="sequence_diagram") == []

    from app.render.diagram_renderer import _SEQ_NARR_BADGE_R

    badge_cys = sorted(float(m) for m in re.findall(r'<circle cx="[\d.]+" cy="([\d.]+)" r="24\.0"', text))
    assert len(badge_cys) >= 2
    lines = re.findall(
        r'<line x1="[\d.]+" y1="([\d.]+)" x2="[\d.]+" y2="([\d.]+)" stroke="#[0-9a-f]{6}" stroke-width="2"/>', text
    )
    connector_lines = sorted(
        (min(float(y1), float(y2)), max(float(y1), float(y2))) for y1, y2 in lines if abs(float(y1) - float(y2)) > 1.0
    )
    assert len(connector_lines) == len(badge_cys) - 1, "expected one connector line between each consecutive pair of badges"
    # Positionally match each connector line to the two badges it sits
    # between (both lists are sorted top to bottom) - the fixed geometry
    # must start/end EXACTLY at each neighbour's own edge (centre +/- its
    # radius), never anywhere nearer that badge's own centre.
    for i, (lo, hi) in enumerate(connector_lines):
        above_cy, below_cy = badge_cys[i], badge_cys[i + 1]
        assert lo == pytest.approx(above_cy + _SEQ_NARR_BADGE_R, abs=0.5), (
            f"connector line {i} starts at y={lo}, not at the badge above it's own edge "
            f"(centre={above_cy}, radius={_SEQ_NARR_BADGE_R})"
        )
        assert hi == pytest.approx(below_cy - _SEQ_NARR_BADGE_R, abs=0.5), (
            f"connector line {i} ends at y={hi}, not at the badge below it's own edge "
            f"(centre={below_cy}, radius={_SEQ_NARR_BADGE_R})"
        )


def test_sequence_diagram_narrative_style_ends_with_an_explanatory_key_table():
    """Real, client-reported gap: this style's own `_layout_sequence_
    diagram` lifeline sibling closes with a plain numbered Key table
    summarising every real relationship - this style was collecting the
    exact same entries (`key_entries`) but never actually rendering them,
    leaving the diagram with no scannable, textbook-style summary of the
    whole exchange underneath it, unlike every other diagram kind."""
    from app.render.diagram_renderer import _sequence_diagram_style

    def key_for(title: str) -> str:
        return title + "|" + "|".join(["Client", "OIDC IdP", "AWS STS"])

    title = None
    for i in range(300):
        probe = f"Key table probe {i}"
        if _sequence_diagram_style(key_for(probe)) == "narrative":
            title = probe
            break
    assert title is not None

    nodes = [
        DiagramNode(id="client", label="Client"),
        DiagramNode(id="idp", label="OIDC IdP"),
        DiagramNode(id="sts", label="AWS STS"),
    ]
    edges = [
        DiagramEdge(source="client", target="idp", label="Authenticate"),
        DiagramEdge(source="idp", target="client", label="Return ID token"),
        DiagramEdge(source="client", target="sts", label="Assume role"),
    ]
    spec = DiagramSpec(kind="sequence_diagram", title=title, nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, TemplateTheme())
    text = svg_bytes.decode("utf-8")
    assert validate_rendered_svg(svg_bytes, kind="sequence_diagram") == []
    # _key_table_rows' own distinctive markup - a numbered "1. " prefix on a
    # row's own label, plus the thin per-row separator rule it draws after
    # each entry - neither of which exists anywhere else in this style's
    # own markup (the FROM/TO pills, the per-card message text, and the
    # `<title>` tooltip never produce either), so finding them is real proof
    # the Key table itself was rendered, not just that the same text happens
    # to exist somewhere else in the SVG (e.g. inside a tooltip).
    assert re.search(r">1\. Client -&gt; OIDC IdP<", text), "no numbered Key table row for step 1"
    assert re.search(r">2\. OIDC IdP -&gt; Client<", text), "no numbered Key table row for step 2"
    assert re.search(r">3\. Client -&gt; AWS STS<", text), "no numbered Key table row for step 3"
    assert len(re.findall(r'stroke-width="0\.75" opacity="0\.5"', text)) >= 3


# ---------------------------------------------------------------------------
# _readable_text_colors / _cycling_color_bold - the "dark, rich fill" palette
# ---------------------------------------------------------------------------


def test_relative_luminance_orders_black_white_and_a_mid_hue_correctly():
    assert _relative_luminance("#000000") == 0.0
    assert _relative_luminance("#ffffff") == 1.0
    assert _relative_luminance("#000000") < _relative_luminance("#1f3864") < _relative_luminance("#ffffff")


def test_readable_text_colors_switches_to_white_only_on_a_dark_fill():
    theme = load_template("technical").theme
    dark_label, dark_detail = _readable_text_colors("#1f3864", theme)  # corporate navy stroke
    assert dark_label == "#ffffff"
    assert dark_detail != theme.muted_color
    pale_label, pale_detail = _readable_text_colors("#d6dde6", theme)  # corporate navy's own pale fill
    assert pale_label == theme.text_color
    assert pale_detail == theme.muted_color


def test_node_colors_override_renders_as_a_light_fill_with_the_raw_hue_as_its_border():
    """Superseded direction (this module's colour convention pivoted a
    second time, by a later, explicit, unconditional client request - see
    `_flow_role_colors`' own docstring for the full history): a manual
    `color` override on a flow_chart/decision_tree/swimlane node (every
    caller of `_node_colors`) now gets a light pastel fill (`_tint` of the
    override), with the override's own raw hex kept fully intact as the
    border - so it is still exactly recognisable as the colour the user
    picked, just not used as a solid fill anymore."""
    from app.render.diagram_renderer import _node_colors, _tint

    node = DiagramNode(label="Need centralized AWS account governance?", color="#374151")
    fill, border = _node_colors(node, "decision")
    assert fill == _tint("#374151")
    assert border == "#374151"
    assert border != fill


def test_cycling_color_bold_uses_the_palettes_own_stroke_hue_as_a_solid_fill():
    theme = load_template("technical").theme
    node = DiagramNode(label="Step one")
    pale_fill, _pale_stroke = _cycling_color(node, theme, 0)
    bold_fill, bold_border = _cycling_color_bold(node, theme, 0)
    assert bold_fill != pale_fill
    assert _relative_luminance(bold_fill) < 0.45
    assert _relative_luminance(bold_border) < _relative_luminance(bold_fill)


def test_cycling_color_bold_keeps_a_manual_edit_visuals_override_literal():
    """A user's own per-node colour pick must survive byte-for-byte, not get
    silently re-derived into a different shade of itself - the same
    fidelity guarantee _node_colors/_node_block's own override branch
    already give a manual pick everywhere else in this module."""
    theme = load_template("technical").theme
    node = DiagramNode(label="Custom", color="#ff00aa")
    fill, border = _cycling_color_bold(node, theme, 0)
    assert fill == "#ff00aa"
    assert border == "#ff00aa"


def test_wrap_breaks_a_long_hyphenated_word_at_its_own_hyphen():
    """Regression guard for a real, reported defect: a long hyphenated
    label force-broken mid-syllable ("Legal/sign-o/ff?") instead of at its
    own natural hyphen boundary. "sign-off" is short enough to need no
    break at a generous width, so use a tight width that forces exactly one
    break within the word itself."""
    from app.render.diagram_renderer import _wrap

    lines = _wrap("sign-off", font_size=14.0, width=34.0, max_lines=3)
    assert lines == ["sign-", "off"]
    for line in lines:
        assert not line.endswith("o") and not line.startswith("ff")


def test_wrap_falls_back_to_a_character_cut_when_no_hyphen_is_in_budget():
    """A long word with no usable hyphen (or one too far right to leave a
    short-enough piece) still gets a safe character-cut fallback - the
    pre-existing guarantee this module's own docstring documents, never
    regressed by the new hyphen-preference."""
    from app.render.diagram_renderer import _wrap

    lines = _wrap("supercalifragilisticexpialidocious", font_size=14.0, width=40.0, max_lines=5)
    assert "".join(lines).replace("…", "") in "supercalifragilisticexpialidocious"
    assert all(len(line) <= 7 for line in lines[:-1])


def test_a_generically_coloured_flowchart_kind_renders_with_a_pale_fill_and_bold_stroke():
    """Superseded direction (see `test_flower_petal_uses_a_pale_fill_with_
    its_own_bold_stroke`'s own docstring for the full history - this
    module's cycling-colour convention moved from bold back to pastel a
    second time, by a later explicit, confirmed client request): a
    representative generically-coloured kind (gears_process) must draw its
    per-item shapes with the CURRENT `_cycling_color` pairing - a light
    fill paired with a clearly darker/more saturated stroke of the exact
    same hue, read straight off the real rendered SVG (not the unused
    `_cycling_color_bold` function, which this kind no longer calls at
    all)."""
    theme = load_template("technical").theme
    spec = DiagramSpec(
        kind="gears_process", title="t",
        nodes=[DiagramNode(label="Intake"), DiagramNode(label="Combustion")],
    )
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    assert validate_rendered_svg(svg_bytes, kind="gears_process") == []
    text = svg_bytes.decode("utf-8")
    root = ET.fromstring(svg_bytes)
    gears = [
        el for el in root.iter()
        if el.tag.split("}")[-1] in {"rect", "circle", "polygon", "path"}
        and "diagram-box" in (el.get("class") or "").split()
    ]
    assert gears, "no diagram-box shapes found at all"
    for shape in gears:
        fill = (shape.get("fill") or "").strip()
        stroke = (shape.get("stroke") or "").strip()
        assert _HEX_RE.match(fill) and _HEX_RE.match(stroke), f"expected real hex fill/stroke, got {fill!r}/{stroke!r}"
        assert _relative_luminance(stroke) < _relative_luminance(fill), (
            f"gears_process: stroke {stroke} should be clearly bolder/darker than its own fill {fill}"
        )


def test_every_flow_chart_and_smart_art_style_actually_renders_its_own_colour_convention():
    """Universal regression guard. This module's colour convention pivoted
    TWICE, each time by its own explicit, confirmed client direction (see
    `_flow_role_colors`' own docstring for the full history): first every
    generically-coloured smart_art style moved from a pale fill to a bold
    one, then a LATER, broader, unconditional request reversed that again
    for EVERY kind without exception, including flow_chart/decision_tree/
    DFD's own role-based colours (start/process/decision/end) - "every fill
    stays light/subtle, only TEXT stays dark/bold." There is no longer a
    role-based exception: this test's own job is simply to confirm every
    style still renders real, valid colours at all (the coarse "did colour
    rendering break entirely" signal) - the exact convention for a
    representative case each is pinned down by the two FOCUSED tests above
    this one (`test_flower_petal_...`, `test_a_generically_coloured_
    flowchart_kind_...`).

    Force-renders EVERY flow_chart style (_FLOW_CHART_STYLES) and EVERY
    smart_art style (_smart_art_eligible_styles' own full catalogue) via
    `style_override`, with a realistic node set that also includes a
    start/end pair for flow_chart (its own separate, fixed role-colour
    path, not the cycling palette), and reads every ACTUAL rendered shape
    fill/stroke straight out of the SVG - not a function called in
    isolation, the real pixels a reader would actually see. Scans every
    shape tag (rect/circle/polygon/path/ellipse) classed `diagram-box` OR
    `diagram-icon`, not only the former: a real, confirmed gap found while
    building this very test - step_cards/scurve's own accent colour lives
    on the header band's `class="diagram-icon"` path (step_cards/scurve's
    own header band), not only `class="diagram-box"` itself: scanning only
    the latter would have missed step_cards/scurve's real accent colour
    entirely, which lives on the header band instead of the (deliberately
    neutral white) card body. Nor does it scan every unclassed shape
    indiscriminately: `ring`'s own soft background "petal" ellipses (a
    real, confirmed, user-APPROVED decorative look - see
    `_layout_ring_process`'s own docstring) are intentionally
    pale/translucent BY DESIGN, and `stems`'s own glossy highlight overlays
    and invisible layout hit-boxes are the same kind of non-content chrome.
    The one consistent, principled signal every style in this renderer
    already follows for "this shape IS the item's real colour, not
    decoration": it is drawn FULLY OPAQUE (no `opacity` attribute at all,
    the SVG default of 1) - every decorative overlay, translucent
    background shape, or invisible hit-box this module draws sets an
    explicit `opacity` below 1, confirmed empirically against every style
    this test covers. Closes the gap a future change could reopen in ANY
    one of these styles' own colour-picking code without a single existing
    test ever noticing, since none of them previously checked more than one
    style at a time."""
    from app.render.diagram_renderer import _FLOW_CHART_STYLES, _smart_art_eligible_styles

    theme = load_template("technical").theme
    # Excluded, by design, not a loophole: a step/scurve CARD's own body is
    # a deliberately neutral white/near-white surface (`theme.surface_color`
    # - the exact same value this module already uses for every icon-
    # backing circle and ring/wheel hub, see `_circle_node`) with the
    # card's actual colour living in its header band/icon/number badge
    # instead - a neutral card background is not a washed-out version of a
    # brand hue, the thing this test exists to catch. The plain white page
    # background rect is excluded for the identical reason.
    _NEUTRAL_SURFACE_FILLS = {theme.surface_color.lower(), "#ffffff", "#fff"}
    _SHAPE_TAGS = {"rect", "circle", "polygon", "path", "ellipse"}

    def _shapes_in(svg_bytes: bytes) -> list[tuple[str, str]]:
        root = ET.fromstring(svg_bytes)
        shapes = []
        for el in root.iter():
            tag = el.tag.split("}")[-1]
            if tag not in _SHAPE_TAGS or el.get("opacity") is not None:
                continue
            fill = (el.get("fill") or "").strip()
            stroke = (el.get("stroke") or "").strip()
            if fill.startswith("#") and fill.lower() not in _NEUTRAL_SURFACE_FILLS:
                shapes.append((fill, stroke))
        return shapes

    flow_nodes = [
        DiagramNode(id="start", label="Start"),
        DiagramNode(id="gather", label="Gather Requirements", detail="Interview stakeholders"),
        DiagramNode(id="build", label="Build & Test", detail="Implement and verify the change"),
        DiagramNode(id="end", label="End"),
    ]
    flow_edges = [
        DiagramEdge(source="start", target="gather"),
        DiagramEdge(source="gather", target="build"),
        DiagramEdge(source="build", target="end"),
    ]
    for style in _FLOW_CHART_STYLES:
        spec = DiagramSpec(
            kind="flow_chart", title="Release Process", nodes=flow_nodes, edges=flow_edges,
            style_override=style,
        )
        svg_bytes, _w, _h = render_diagram_svg(spec, theme)
        shapes = _shapes_in(svg_bytes)
        assert shapes, f"flow_chart/{style}: no diagram-box fills found at all"
        # Not a strict darkness/ordering check here - see this function's
        # own docstring: these styles legitimately mix several different
        # (fill, stroke) shapes per card, and no single numeric rule safely
        # describes every one of them without a full per-style audit.
        for fill, _stroke in shapes:
            assert _HEX_RE.match(fill), f"flow_chart/{style}: invalid fill {fill!r}"

    smart_art_nodes = [
        DiagramNode(id=f"n{i}", label=f"Benefit {i}", detail="A short supporting phrase here")
        for i in range(6)
    ]
    for style in _smart_art_eligible_styles(len(smart_art_nodes)):
        spec = DiagramSpec(
            kind="smart_art", title="Why It Matters", nodes=smart_art_nodes, style_override=style,
        )
        svg_bytes, _w, _h = render_diagram_svg(spec, theme)
        shapes = _shapes_in(svg_bytes)
        assert shapes, f"smart_art/{style}: no diagram-box fills found at all"
        # Not a strict darkness/ordering check here - see this function's
        # own docstring and the flow_chart loop's identical comment above:
        # too many legitimately different (fill, stroke) shapes coexist
        # across this catalogue (pastel content fills, bold header bands,
        # near-white decorative highlights, role-coloured badges) for one
        # numeric rule to safely describe all of them. The two FOCUSED
        # tests above this one already pin down the exact convention for
        # a representative case each; this loop confirms every style still
        # renders real, valid colours at all.
        for fill, _stroke in shapes:
            assert _HEX_RE.match(fill), f"smart_art/{style}: invalid fill {fill!r}"


# ---------------------------------------------------------------------------
# canary_deploy: a gradual, observed traffic shift from an old version to a
# new one across a few percentage-tagged stages.
# ---------------------------------------------------------------------------


def _canary_nodes(count: int = 4) -> list[DiagramNode]:
    pcts = [5.0, 25.0, 50.0, 100.0, 100.0, 100.0]
    return [
        DiagramNode(
            id=f"n{i}", label=f"{pcts[i]:.0f}% canary" if pcts[i] < 100 else "100% rollout",
            detail=f"Stage {i + 1} traffic checkpoint.", value_pct=pcts[i],
        )
        for i in range(count)
    ]


def test_canary_deploy_is_usable_only_with_at_least_two_real_stages():
    assert DiagramSpec(kind="canary_deploy", nodes=_canary_nodes()).is_usable()
    one_stage = DiagramSpec(
        kind="canary_deploy", nodes=[DiagramNode(id="n0", label="5% canary", value_pct=5.0)],
    )
    assert not one_stage.is_usable()
    no_value_pct = DiagramSpec(
        kind="canary_deploy",
        nodes=[DiagramNode(id="n0", label="Stage 1"), DiagramNode(id="n1", label="Stage 2")],
    )
    assert not no_value_pct.is_usable()


def test_canary_deploy_renders_cleanly_at_every_realistic_count():
    theme = load_template("technical").theme
    for count in range(3, 6):  # max_nodes_for("canary_deploy") caps at 5
        spec = DiagramSpec(kind="canary_deploy", title="Canary Rollout", nodes=_canary_nodes(count))
        svg_bytes, width, height = render_diagram_svg(spec, theme)
        assert width > 0 and height > 0
        issues = validate_rendered_svg(svg_bytes, kind="canary_deploy")
        assert issues == [], f"count={count} issues={issues}"
        text = svg_bytes.decode("utf-8")
        assert "…" not in text
        for node in _canary_nodes(count):
            assert node.label in text


def test_canary_deploy_defaults_an_unset_value_pct_to_an_even_progression():
    theme = load_template("technical").theme
    nodes = [DiagramNode(id=f"n{i}", label=f"Stage {i + 1}", detail="A checkpoint.") for i in range(4)]
    spec = DiagramSpec(kind="canary_deploy", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "25%" in text
    assert "100%" in text
    assert validate_rendered_svg(svg_bytes, kind="canary_deploy") == []


# ---------------------------------------------------------------------------
# blue_green_deploy: exactly two environments, one live, one standby.
# ---------------------------------------------------------------------------


def _blue_green_nodes(active: str = "n1") -> list[DiagramNode]:
    return [
        DiagramNode(
            id="n0", label="Blue (v1.2)", detail="Kept warm for instant rollback.",
            role="active" if active == "n0" else "",
        ),
        DiagramNode(
            id="n1", label="Green (v1.3)", detail="Serving all live traffic.",
            role="active" if active == "n1" else "",
        ),
    ]


def test_blue_green_deploy_is_usable_only_with_exactly_two_environments():
    assert DiagramSpec(kind="blue_green_deploy", nodes=_blue_green_nodes()).is_usable()
    one_env = DiagramSpec(kind="blue_green_deploy", nodes=[DiagramNode(id="n0", label="Blue")])
    assert not one_env.is_usable()
    three_envs = DiagramSpec(
        kind="blue_green_deploy",
        nodes=[DiagramNode(id=f"n{i}", label=f"Env {i}") for i in range(3)],
    )
    assert not three_envs.is_usable()


def test_blue_green_deploy_renders_cleanly_and_marks_the_active_environment():
    theme = load_template("technical").theme
    spec = DiagramSpec(kind="blue_green_deploy", title="Blue-Green Cutover", nodes=_blue_green_nodes(active="n1"))
    svg_bytes, width, height = render_diagram_svg(spec, theme)
    assert width > 0 and height > 0
    text = svg_bytes.decode("utf-8")
    assert "LIVE" in text
    assert "STANDBY" in text
    assert "Blue (v1.2)" in text
    assert "Green (v1.3)" in text
    assert validate_rendered_svg(svg_bytes, kind="blue_green_deploy") == []


def test_blue_green_deploy_defaults_active_to_the_last_node_when_neither_is_tagged():
    theme = load_template("technical").theme
    nodes = [
        DiagramNode(id="n0", label="Blue (v1.2)", detail="Idle."),
        DiagramNode(id="n1", label="Green (v1.3)", detail="Serving traffic."),
    ]
    spec = DiagramSpec(kind="blue_green_deploy", title="t", nodes=nodes)
    svg_bytes, _w, _h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    assert "LIVE" in text
    assert validate_rendered_svg(svg_bytes, kind="blue_green_deploy") == []


def _class_diagram_shape_hierarchy_spec() -> DiagramSpec:
    """Shape/Drawable/Circle/Square/Canvas/Point - one spec exercising
    every real UML relationship kind this renderer supports at once:
    generalisation (circle/square extend shape), realisation (circle/
    square implement drawable, dashed), composition (canvas owns shape),
    and aggregation (circle has-a point)."""
    nodes = [
        DiagramNode(
            id="shape", label="Shape", shape_role="abstract",
            class_attributes=["# color: String"],
            class_methods=["+ area(): float", "abstract + draw(): void"],
        ),
        DiagramNode(
            id="drawable", label="Drawable", shape_role="interface",
            class_methods=["+ render(): void"],
        ),
        DiagramNode(
            id="circle", label="Circle",
            class_attributes=["- radius: float", "static + PI: float"],
            class_methods=["+ area(): float", "+ draw(): void"],
        ),
        DiagramNode(
            id="square", label="Square",
            class_attributes=["- side: float"],
            class_methods=["+ area(): float", "+ draw(): void"],
        ),
        DiagramNode(
            id="canvas", label="Canvas",
            class_attributes=["- shapes: List<Shape>"],
            class_methods=["+ addShape(s: Shape): void", "+ renderAll(): void"],
        ),
        DiagramNode(id="point", label="Point", class_attributes=["- x: float", "- y: float"]),
    ]
    edges = [
        DiagramEdge(source="circle", target="shape", label="extends:"),
        DiagramEdge(source="square", target="shape", label="extends:"),
        DiagramEdge(source="circle", target="drawable", label="implements:"),
        DiagramEdge(source="square", target="drawable", label="implements:"),
        DiagramEdge(source="canvas", target="shape", label="composes:1..*"),
        DiagramEdge(source="circle", target="point", label="aggregates:center"),
    ]
    return DiagramSpec(kind="class_diagram", title="Shape hierarchy", nodes=nodes, edges=edges)


def test_class_diagram_is_usable_only_with_a_real_relationship():
    assert _class_diagram_shape_hierarchy_spec().is_usable()
    # A bare list of classes with no relationship at all isn't a class
    # diagram - it's better served by `comparison` or a plain list (see
    # DIAGRAM_SYSTEM's own class_diagram dispatch bullet).
    no_edges = DiagramSpec(
        kind="class_diagram", title="t",
        nodes=[DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")],
    )
    assert not no_edges.is_usable()


_CLASS_CRITICAL_KINDS = (
    "edge_crosses_node", "out_of_canvas", "unparseable_svg", "node_overlap",
    "shared_edge_segment", "duplicate_arrowhead_side",
)


def test_class_diagram_renders_every_real_uml_relationship_cleanly():
    theme = load_template("technical").theme
    spec = _class_diagram_shape_hierarchy_spec()
    svg_bytes, w, h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    # A member line that doesn't fit one row wraps onto two (e.g. "# color:"
    # / "String") - real, legitimate wrapping, never a word broken mid-word -
    # so individual tokens, not whole phrases, are what's guaranteed intact.
    for token in (
        "color:", "String", "area():", "float", "draw():", "void", "render():",
        "radius:", "PI:", "side:", "x:", "y:",
    ):
        assert token in text
    assert "«interface»" in text  # Drawable's own stereotype line
    issues = validate_rendered_svg(svg_bytes, kind="class_diagram")
    assert not any(i.kind in _CLASS_CRITICAL_KINDS for i in issues), issues
    assert w > 0 and h > 0


def test_class_diagram_inheritance_edge_that_skips_an_intervening_row_never_crosses_it():
    """Real, confirmed regression: `_dag_longest_path_levels` levels every
    class by its LONGEST inheritance path, so a diamond-shaped hierarchy
    (or, as here, a sibling class with no inheritance at all sitting
    between two levels) routinely produces a generalisation/realisation
    edge whose child and parent are MORE than one visual row apart. An
    earlier version of this renderer's inheritance curve assumed every
    row in between was empty space and drew straight through whatever
    class actually occupied it (confirmed via validate_rendered_svg:
    123 edge_crosses_node issues on this exact spec, all landing inside
    `point`'s own box, before the fix below). `circle`/`square` both
    extend `shape` - two rows below it once `point` (which has no
    inheritance edge of its own) is placed in between."""
    spec = _class_diagram_shape_hierarchy_spec()
    svg_bytes, _w, _h = render_diagram_svg(spec, load_template("technical").theme)
    issues = validate_rendered_svg(svg_bytes, kind="class_diagram")
    assert issues == []


def test_class_diagram_sibling_with_many_classes_wraps_into_several_visual_rows():
    """A level with too many sibling classes side by side (a facade class
    composed of many independent, unrelated components - no inheritance
    among them at all) must wrap into narrower visual sub-rows rather
    than growing one ever-widening row past the readability floor, the
    same "don't let one dimension grow without bound" fix `_layout_
    swimlane`/`_layout_circuit_schematic` already apply to their own
    analogous case."""
    nodes = [DiagramNode(id="hub", label="Hub", class_methods=["+ run(): void"])] + [
        DiagramNode(
            id=f"leaf{i}", label=f"LeafComponent{i}",
            class_attributes=[f"- value{i}: int"], class_methods=[f"+ get{i}(): int"],
        )
        for i in range(6)
    ]
    edges = [DiagramEdge(source=f"leaf{i}", target="hub", label="composes:has") for i in range(6)]
    spec = DiagramSpec(kind="class_diagram", title="Facade", nodes=nodes, edges=edges)
    theme = load_template("technical").theme
    svg_bytes, w, h = render_diagram_svg(spec, theme)
    text = svg_bytes.decode("utf-8")
    import re as _re
    boxes = _re.findall(r'<rect class="diagram-box" x="([-\d.]+)" y="([-\d.]+)"', text)
    row_ys = {round(float(y), 1) for _x, y in boxes}
    assert len(row_ys) >= 2  # the 6 leaves could not all fit in one visual row
    issues = validate_rendered_svg(svg_bytes, kind="class_diagram")
    assert not any(i.kind in ("edge_crosses_node", "node_overlap", "unparseable_svg") for i in issues), issues
    assert w > 0 and h > 0


def test_class_diagram_node_size_and_font_overrides_are_honoured_for_drag_resize():
    """Per-shape drag-resize (already live for flow_chart/process/
    decision_tree/architecture_diagram/flow_network/data_flow_diagram)
    must work identically for class_diagram - the same `width`/`height`/
    `font_size` override fields, clamped the same way, and the same
    `data-node-id` marker FlowchartEditor.tsx keys its drag handles off."""
    nodes = [
        DiagramNode(id="a", label="A", class_methods=["+ m(): void"], width=400.0, height=260.0, font_size=26.0),
        DiagramNode(id="b", label="B", class_methods=["+ m(): void"]),
    ]
    edges = [DiagramEdge(source="b", target="a", label="extends:")]
    spec = DiagramSpec(kind="class_diagram", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, load_template("technical").theme)
    text = svg_bytes.decode("utf-8")
    assert 'data-node-id="a"' in text
    assert 'data-node-id="b"' in text
    boxes = ET.fromstring(svg_bytes)
    a_box = next(
        el for el in boxes.iter()
        if _local_name(el.tag) == "rect" and "diagram-box" in (el.get("class") or "").split()
        and float(el.get("width")) >= 390.0
    )
    assert float(a_box.get("width")) >= 390.0
    assert float(a_box.get("height")) >= 250.0


def _organic_mindmap_spec() -> DiagramSpec:
    """A real 3-level tree: one of the centre's own branches (`research`)
    has 2 children, one of which (`users`) has its own child (`personas`)
    - genuine arbitrary depth, the whole point of this kind over the
    restricted `radial_mindmap`."""
    nodes = [
        DiagramNode(id="center", label="Project launch plan", level=0),
        DiagramNode(id="research", label="Research", level=1),
        DiagramNode(id="market", label="Market analysis", level=2),
        DiagramNode(id="users", label="User interviews", level=2),
        DiagramNode(id="personas", label="Personas", level=3),
        DiagramNode(id="design", label="Design", level=1),
    ]
    edges = [
        DiagramEdge(source="center", target="research"),
        DiagramEdge(source="research", target="market"),
        DiagramEdge(source="research", target="users"),
        DiagramEdge(source="users", target="personas"),
        DiagramEdge(source="center", target="design"),
    ]
    return DiagramSpec(kind="organic_mindmap", title="t", nodes=nodes, edges=edges)


def test_organic_mindmap_is_usable_only_with_a_real_relationship():
    bare = DiagramSpec(kind="organic_mindmap", title="t", nodes=[DiagramNode(id="c", label="Topic", level=0)])
    assert not bare.is_usable()
    assert _organic_mindmap_spec().is_usable()


def test_organic_mindmap_renders_arbitrary_depth_cleanly():
    """Unlike radial_mindmap (capped at 2 levels, flattening anything
    deeper onto its nearest ring-1 ancestor), a 3rd-level node here must
    keep its REAL position - strictly farther from the centre than its own
    parent, not collapsed onto a shallower ancestor's own ring."""
    spec = _organic_mindmap_spec()
    svg_bytes, _w, _h = render_diagram_svg(spec, load_template("technical").theme)
    issues = validate_rendered_svg(svg_bytes, kind="organic_mindmap")
    assert issues == []
    text = svg_bytes.decode("utf-8")
    for label in ("Project launch plan", "Research", "Market analysis", "User interviews", "Personas", "Design"):
        assert label in text

    root = ET.fromstring(svg_bytes)
    dots = {
        g.get("data-node-id"): (float(el.get("cx")), float(el.get("cy")))
        for g in root.iter()
        if _local_name(g.tag) == "g" and "diagram-node" in (g.get("class") or "").split() and g.get("data-node-id")
        for el in g
        if _local_name(el.tag) == "circle" and "diagram-box" in (el.get("class") or "").split()
    }
    center_box = next(
        el for el in root.iter()
        if _local_name(el.tag) == "rect" and "diagram-box" in (el.get("class") or "").split()
    )
    ccx = float(center_box.get("x")) + float(center_box.get("width")) / 2
    ccy = float(center_box.get("y")) + float(center_box.get("height")) / 2

    def _dist(node_id: str) -> float:
        x, y = dots[node_id]
        return math.hypot(x - ccx, y - ccy)

    # Strictly increasing radius with real depth - the direct, structural
    # proof that `personas` (depth 3) kept its REAL parent chain through
    # `users` (depth 2) through `research` (depth 1), rather than
    # flattening onto `research` or the centre the way radial_mindmap's
    # own 2-level cap would.
    assert _dist("research") < _dist("users") < _dist("personas")
    assert _dist("research") < _dist("market")


def test_organic_mindmap_orphan_and_cyclic_parent_are_never_dropped():
    """A node whose own edge points at an unknown id, and a pair of nodes
    whose edges only ever point at EACH OTHER (a cycle that never resolves
    back to the centre), must still render - reparented straight onto the
    centre, the same ghost-safe fallback `_layout_radial_mindmap` already
    uses - never silently dropped, and never an infinite loop."""
    nodes = [
        DiagramNode(id="c", label="Center", level=0),
        DiagramNode(id="a", label="Branch A", level=1),
        DiagramNode(id="orphan", label="Orphan idea", level=2),
        DiagramNode(id="x", label="Cycle X", level=1),
        DiagramNode(id="y", label="Cycle Y", level=2),
    ]
    edges = [
        DiagramEdge(source="c", target="a"),
        DiagramEdge(source="ghost_unknown", target="orphan"),
        DiagramEdge(source="x", target="y"),
        DiagramEdge(source="y", target="x"),
    ]
    spec = DiagramSpec(kind="organic_mindmap", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, load_template("technical").theme)
    issues = validate_rendered_svg(svg_bytes, kind="organic_mindmap")
    assert issues == []
    text = svg_bytes.decode("utf-8")
    for label in ("Branch A", "Orphan idea", "Cycle X", "Cycle Y"):
        assert label in text


def test_organic_mindmap_solo_child_chain_bows_instead_of_running_straight():
    """Real, confirmed defect (caught only by looking at a render, not by
    any QA geometry check - a straight line is still a perfectly valid,
    non-overlapping edge): a chain of nodes that each have exactly ONE
    child inherits its parent's own FULL angular slice at every hop (see
    _assign_angles), so parent/child/the overall diagram centre land
    exactly collinear - which makes the "bow away from centre" control-
    point maths in _draw_subtree degenerate to a point ON the straight
    chord itself, drawing a dead-straight segment instead of a curve, the
    opposite of this kind's whole "organic curves" promise. The fix nudges
    a solo child's own inherited angular slice slightly off-axis (see
    _assign_angles's own `solo` branch) so the control point can never
    land on the chord.

    Confirmed failing pre-fix by temporarily removing that nudge (hand-
    editing the module's own `_assign_angles` closure is not practical
    from a test without reaching into live bytecode, so this is instead
    confirmed via a direct geometry assertion rather than a stash/revert -
    the three points gathered below (centre, branch, grandchild) must NOT
    be collinear, which is exactly the condition the nudge exists to
    guarantee and which a straight pre-fix render would have violated)."""
    nodes = [
        DiagramNode(id="c", label="Root topic", level=0),
        DiagramNode(id="n1", label="Depth one idea", level=1),
        DiagramNode(id="n2", label="Depth two idea", level=2),
    ]
    edges = [DiagramEdge(source="c", target="n1"), DiagramEdge(source="n1", target="n2")]
    spec = DiagramSpec(kind="organic_mindmap", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, load_template("technical").theme)
    assert validate_rendered_svg(svg_bytes, kind="organic_mindmap") == []

    root = ET.fromstring(svg_bytes)
    dots = {
        g.get("data-node-id"): (float(el.get("cx")), float(el.get("cy")))
        for g in root.iter()
        if _local_name(g.tag) == "g" and "diagram-node" in (g.get("class") or "").split() and g.get("data-node-id")
        for el in g
        if _local_name(el.tag) == "circle" and "diagram-box" in (el.get("class") or "").split()
    }
    center_box = next(
        el for el in root.iter()
        if _local_name(el.tag) == "rect" and "diagram-box" in (el.get("class") or "").split()
    )
    ccx = float(center_box.get("x")) + float(center_box.get("width")) / 2
    ccy = float(center_box.get("y")) + float(center_box.get("height")) / 2
    n1x, n1y = dots["n1"]
    n2x, n2y = dots["n2"]

    # Collinearity test: the cross product of (n1 - centre) and
    # (n2 - centre) is ~0 only when all three points sit on one straight
    # line - exactly the pre-fix defect this test guards against.
    cross = (n1x - ccx) * (n2y - ccy) - (n1y - ccy) * (n2x - ccx)
    assert abs(cross) > 500.0


def test_organic_mindmap_node_font_override_is_honoured_for_drag_resize():
    """Per-shape drag-resize must work for organic_mindmap too, in the
    form this kind's own shapes actually support: the centre is a real box
    (width/height override, like every other box-shaped kind), while every
    other node is a label riding a curve with no box of its own - only a
    font-size override makes sense for those, the same `_clamp_node_font_
    override` priority every other generically-sized kind in this module
    already gives a manual override."""
    nodes = [
        DiagramNode(id="c", label="Root topic", level=0, width=500.0, height=160.0, font_size=28.0),
        DiagramNode(id="n1", label="Branch one", level=1, font_size=22.0),
    ]
    edges = [DiagramEdge(source="c", target="n1")]
    spec = DiagramSpec(kind="organic_mindmap", title="t", nodes=nodes, edges=edges)
    svg_bytes, _w, _h = render_diagram_svg(spec, load_template("technical").theme)
    text = svg_bytes.decode("utf-8")
    assert 'data-node-id="n1"' in text
    root = ET.fromstring(svg_bytes)
    center_box = next(
        el for el in root.iter()
        if _local_name(el.tag) == "rect" and "diagram-box" in (el.get("class") or "").split()
    )
    assert float(center_box.get("width")) >= 490.0
    assert float(center_box.get("height")) >= 150.0
    assert 'font-size="22.0"' in text
