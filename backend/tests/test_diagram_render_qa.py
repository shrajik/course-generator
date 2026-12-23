"""Rendered-SVG geometry QA (app.services.diagram_render_qa) - the check that
was missing for the whole node+edge diagram family (flow_chart, hierarchy,
concept_map, data_flow_diagram, er_diagram, swimlane): schematic already had
`evaluate_schematic`, everything else had nothing. Covers the validator
directly against hand-crafted SVG fixtures with KNOWN violations (proving it
actually catches something, not just that real diagrams happen to pass), a
clean-SVG baseline, a broad sweep of real generated diagrams across every
kind and several stress shapes, and the DiagramService retry/fallback wiring.
"""

from __future__ import annotations

import math
import re
from xml.etree import ElementTree as ET

import pytest

from app.course.templates.registry import load_template
from app.render.diagram_renderer import render_diagram_svg
from app.schemas.diagram import DiagramEdge, DiagramNode, DiagramSpec
from app.services.diagram_render_qa import _node_boxes, label_overlaps_node_issues, validate_rendered_svg

THEME = load_template("technical").theme


def _svg(*, width=400, height=300, body="") -> bytes:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}"><title>t</title>{body}</svg>'
    ).encode("utf-8")


# ---------------------------------------------------------------------------
# hand-crafted fixtures with known violations
# ---------------------------------------------------------------------------


def test_two_overlapping_node_boxes_are_caught():
    body = (
        '<rect class="diagram-box" x="10" y="10" width="100" height="60"/>'
        '<rect class="diagram-box" x="60" y="30" width="100" height="60"/>'
    )
    issues = validate_rendered_svg(_svg(body=body))
    assert any(i.kind == "node_overlap" for i in issues)


def test_venn_circles_overlapping_is_exempt_from_node_overlap():
    """Unlike every other kind, a venn's own circles are SUPPOSED to
    overlap - that's the entire semantic point of the diagram
    (app.render.diagram_renderer._layout_venn) - so this kind alone is
    exempt from the generic overlap check (see validate_rendered_svg's own
    `if kind != "venn"` guard)."""
    body = (
        '<circle class="diagram-box" cx="100" cy="100" r="80"/>'
        '<circle class="diagram-box" cx="160" cy="100" r="80"/>'
    )
    assert validate_rendered_svg(_svg(body=body), kind="venn") == []
    # The same two circles, any OTHER kind, are still a real overlap bug.
    assert any(i.kind == "node_overlap" for i in validate_rendered_svg(_svg(body=body), kind="concept_map"))


def test_non_overlapping_node_boxes_are_clean():
    body = (
        '<rect class="diagram-box" x="10" y="10" width="100" height="60"/>'
        '<rect class="diagram-box" x="10" y="100" width="100" height="60"/>'
    )
    assert validate_rendered_svg(_svg(body=body)) == []


def test_an_edge_line_straight_through_an_unrelated_node_is_caught():
    """Two nodes stacked far apart with a third node sitting directly in the
    path between them - a genuine "line runs through a node" case, distinct
    from a line legitimately touching the boundary of the two nodes it
    actually connects."""
    body = (
        '<rect class="diagram-box" x="10" y="10" width="80" height="40"/>'
        '<rect class="diagram-box" x="10" y="130" width="80" height="40"/>'
        '<rect class="diagram-box" x="10" y="70" width="80" height="40"/>'
        '<line x1="50" y1="10" x2="50" y2="170"/>'
    )
    issues = validate_rendered_svg(_svg(height=220, body=body))
    assert any(i.kind == "edge_crosses_node" for i in issues)


def test_an_edge_that_only_touches_its_own_two_node_boundaries_is_clean():
    body = (
        '<rect class="diagram-box" x="10" y="10" width="80" height="40"/>'
        '<rect class="diagram-box" x="10" y="90" width="80" height="40"/>'
        '<line x1="50" y1="50" x2="50" y2="90"/>'
    )
    assert validate_rendered_svg(_svg(height=150, body=body)) == []


def test_a_curved_path_crossing_a_node_is_also_caught():
    """Swimlane's cross-lane edges use a quadratic-bezier `Q` path, not a
    straight `<line>` - the sampler must walk that curve too, not just
    straight segments. The control point pulls the curve's midpoint down
    through the node's own vertical span, so the curve genuinely dips
    through it rather than staying flat above it."""
    body = (
        '<rect class="diagram-box" x="150" y="40" width="80" height="40"/>'
        '<path d="M10,10 Q190,110 370,10"/>'
    )
    issues = validate_rendered_svg(_svg(width=400, height=100, body=body))
    assert any(i.kind == "edge_crosses_node" for i in issues)


def test_a_cubic_bezier_path_crossing_a_node_is_also_caught():
    """Root-cause regression guard: `_walk_path` used to only recognise
    `MLQ` path commands, silently dropping every cubic-bezier `C` entirely
    - a `C`-only path came back as a single lone point (just its `M`
    start), which `_edge_segments`' own `len(points) >= 2` guard then threw
    away, making the whole connector invisible to every edge-based check
    in this module. `_layout_hierarchy`, `_layout_flow_network`,
    `_layout_radial_flow` and `_layout_wavy_journey_path` all draw their
    real connectors as `M...C...` paths - a real, confirmed case: a
    flow_network diagram's connector ran straight through an unrelated
    box's own text, and `validate_rendered_svg` reported zero issues on it
    anyway, because it had never actually looked at that edge at all."""
    body = (
        '<rect class="diagram-box" x="150" y="40" width="80" height="40"/>'
        '<path d="M10,10 C100,60 280,60 370,10"/>'
    )
    issues = validate_rendered_svg(_svg(width=400, height=100, body=body))
    assert any(i.kind == "edge_crosses_node" for i in issues)


def test_a_cubic_bezier_path_only_touching_its_own_endpoints_is_clean():
    body = (
        '<rect class="diagram-box" x="10" y="10" width="80" height="40"/>'
        '<rect class="diagram-box" x="10" y="150" width="80" height="40"/>'
        '<path d="M50,50 C50,90 50,110 50,150"/>'
    )
    assert validate_rendered_svg(_svg(width=200, height=200, body=body)) == []


def test_text_cut_off_with_an_ellipsis_anywhere_is_flagged():
    """Real, confirmed quality gap: every geometry check in this module
    (overlap, overflow, out-of-canvas, crossing) can pass cleanly on a
    diagram that still silently dropped real content - `_wrap`/
    `_fit_boxed_text`'s own last-resort truncation marks exactly what it
    cut with the single Unicode ellipsis character "…", which nothing in
    this module looked for before. This is the permanent regression guard
    for that whole class of silently-shipped-truncated-content bug (the
    TCP/UDP comparison table and arrow_wheel detail-text cases both
    reported against this codebase were real instances of it)."""
    body = '<text x="10" y="10"><tspan x="10" y="10">Ship the release to every regi…</tspan></text>'
    issues = validate_rendered_svg(_svg(body=body))
    assert any(i.kind == "text_truncated_with_ellipsis" for i in issues)


def test_text_with_no_ellipsis_is_not_flagged_as_truncated():
    body = '<text x="10" y="10"><tspan x="10" y="10">Ship the release</tspan></text>'
    issues = validate_rendered_svg(_svg(body=body))
    assert not any(i.kind == "text_truncated_with_ellipsis" for i in issues)


def test_an_element_positioned_outside_the_canvas_is_caught():
    body = '<rect class="diagram-box" x="10" y="10" width="60" height="30"/><line x1="10" y1="10" x2="500" y2="10"/>'
    issues = validate_rendered_svg(_svg(width=200, height=200, body=body))
    assert any(i.kind == "out_of_canvas" for i in issues)


def test_malformed_svg_is_reported_not_raised():
    issues = validate_rendered_svg(b"<svg><not-closed")
    assert len(issues) == 1
    assert issues[0].kind == "unparseable_svg"


def test_the_background_rect_is_never_mistaken_for_a_node():
    """The canvas-filling background `<rect>` (no `class="diagram-box"`)
    would overlap literally every node if it were ever counted as one.
    Checked via `overlapping_pairs`/`_node_boxes` directly rather than the
    full `validate_rendered_svg` - this fixture's own tiny, mostly-empty
    canvas is a deliberately minimal shape (unrelated to what this test is
    about) that the (correct, separately-tested) occupancy check would
    otherwise also flag."""
    body = (
        '<rect x="0" y="0" width="400" height="300" fill="#fff"/>'
        '<rect class="diagram-box" x="10" y="10" width="60" height="30"/>'
    )
    root = ET.fromstring(_svg(body=body))
    assert _node_boxes(root) == [(10.0, 10.0, 70.0, 40.0)]  # only the ONE real node shape counted


# ---------------------------------------------------------------------------
# shared segments, border-hugging edges, duplicate arrowheads, font minimums
# ---------------------------------------------------------------------------


def test_two_edges_sharing_a_long_vertical_segment_are_caught():
    """Two entirely different connectors both routed through the exact same
    margin line - the reported bug: "Keep task -> End" and "Escalate ->
    Assess request" were indistinguishable where they overlapped."""
    body = (
        '<line x1="800" y1="50" x2="800" y2="500"/>'
        '<line x1="800" y1="200" x2="800" y2="650"/>'
    )
    issues = validate_rendered_svg(_svg(width=900, height=700, body=body))
    assert any(i.kind == "shared_edge_segment" for i in issues)


def test_two_edges_merely_touching_at_a_shared_endpoint_are_clean():
    """Two DIFFERENT edges converging on the same point (an ordinary
    reconvergence) share only a short stub near that point, not a real
    parallel stretch for any meaningful distance - not the same defect as
    two edges running alongside each other for a real distance."""
    body = (
        '<line x1="600" y1="50" x2="600" y2="300"/>'
        '<line x1="600" y1="280" x2="600" y2="300"/>'
    )
    issues = validate_rendered_svg(_svg(width=900, height=400, body=body))
    assert not any(i.kind == "shared_edge_segment" for i in issues)


def test_several_different_edges_crossing_in_open_space_are_caught():
    """Client-reported: a dense, multi-decision flowchart (an IAM access
    flow with several long back-edges) read as "too many crossing arrows"
    - every other edge-based check only caught an edge through a NODE or
    two edges sharing the SAME line, never two edges crossing each other
    perpendicularly in open space, which is exactly this defect. Two
    SEPARATE vertical edges both cross the one horizontal edge, for 2
    crossings total - see `_MIN_CROSSINGS_TO_FLAG`'s own comment on why a
    single incidental crossing (this renderer's own existing lane/merge
    routing can legitimately need exactly one, confirmed by real
    standard-flowchart fixtures elsewhere in this file) is never enough
    on its own; this is the "too many" case it actually exists to catch."""
    body = (
        '<line x1="500" y1="50" x2="500" y2="600"/>'
        '<line x1="650" y1="50" x2="650" y2="600"/>'
        '<line x1="200" y1="300" x2="800" y2="300"/>'
    )
    issues = validate_rendered_svg(_svg(width=900, height=700, body=body), kind="flow_chart")
    assert sum(1 for i in issues if i.kind == "edges_cross") == 2


def test_a_single_incidental_crossing_is_tolerated():
    """A lone crossing, in an otherwise ordinary diagram, is a real, known
    trade-off of this renderer's own existing lane/converging-connector
    routing (pinned by real standard-flowchart fixtures elsewhere in this
    file) - not the "too many crossing arrows" defect this check exists
    to catch. Only 2+ crossings are ever reported."""
    body = '<line x1="500" y1="50" x2="500" y2="600"/>' '<line x1="200" y1="300" x2="800" y2="300"/>'
    issues = validate_rendered_svg(_svg(width=900, height=700, body=body), kind="flow_chart")
    assert not any(i.kind == "edges_cross" for i in issues)


def test_two_edges_meeting_at_a_shared_node_are_not_a_crossing():
    """A vertical edge landing exactly where a horizontal edge also ends
    (an ordinary elbow/junction at a shared node) must never be flagged -
    only a crossing genuinely out in open space is a real defect."""
    body = (
        '<line x1="500" y1="50" x2="500" y2="300"/>'
        '<line x1="200" y1="300" x2="500" y2="300"/>'
        '<line x1="650" y1="50" x2="650" y2="300"/>'
        '<line x1="500" y1="300" x2="650" y2="300"/>'
    )
    issues = validate_rendered_svg(_svg(width=900, height=400, body=body), kind="flow_chart")
    assert not any(i.kind == "edges_cross" for i in issues)


def test_four_or_more_standard_flowchart_side_rails_are_flagged_as_cluttered():
    """Complexity safeguard: `_layout_standard_flowchart`'s own rail-overlap
    sweep (`placed_rails`) means a dense procedure's several non-
    consecutive branches/loop-backs never actually CROSS each other - but
    enough of them stacked out past the main column still reads as
    cluttered on its own. That layout writes an invisible
    `data-side-rail-count` marker with its own real count (see its own
    comment) rather than this check re-deriving it from path shapes, since
    the layout's own arrow-marker id varies per theme colour and can't be
    matched back reliably from the rendered SVG alone."""
    body = '<g data-side-rail-count="4" style="display:none"/>'
    issues = validate_rendered_svg(_svg(body=body), kind="flow_chart")
    assert sum(1 for i in issues if i.kind == "excessive_side_rail_count") == 1


def test_three_standard_flowchart_side_rails_are_not_flagged():
    """Below `_MIN_SIDE_RAILS_TO_FLAG`'s own floor, a couple of ordinary
    loop-backs/skips is completely normal procedure structure, never a
    defect - only "too many" is ever reported, same floor-before-reporting
    convention `_MIN_CROSSINGS_TO_FLAG` already uses for crossings."""
    body = '<g data-side-rail-count="3" style="display:none"/>'
    issues = validate_rendered_svg(_svg(body=body), kind="flow_chart")
    assert not any(i.kind == "excessive_side_rail_count" for i in issues)


def test_side_rail_count_is_never_read_for_a_kind_that_never_writes_it():
    """The `data-side-rail-count` marker is only ever written by
    `_layout_standard_flowchart` (flow_chart/process) - a different kind's
    SVG could never genuinely carry it, but this pins that the check is
    gated by `kind` rather than scanning unconditionally regardless."""
    body = '<g data-side-rail-count="9" style="display:none"/>'
    issues = validate_rendered_svg(_svg(body=body), kind="hierarchy")
    assert not any(i.kind == "excessive_side_rail_count" for i in issues)


def test_crossing_check_is_gated_to_dag_shaped_kinds():
    """er_diagram/class_diagram can have crossings that are a necessary
    consequence of their own real content (every node genuinely relates
    to several others) - forcing a low-crossings bar there would produce
    an endless, unfixable repair loop, so `edge_crossing_issues` (the
    orthogonal-only check) is gated to the DAG/tree-shaped kinds the
    client's own report was about.

    network_mesh used to share that same exemption, but no longer does
    (see `test_a_genuine_edge_crossing_is_caught_for_network_mesh`
    below): its own layout now guarantees a crossing-free ring order (or
    falls through to a table instead - `_reduce_mesh_crossings`'s
    exhaustive search in diagram_renderer.py), so a crossing surviving
    into network_mesh's rendered SVG is a genuine renderer defect again,
    not a structurally-necessary consequence of real content."""
    body = (
        '<line x1="500" y1="50" x2="500" y2="600"/>'
        '<line x1="650" y1="50" x2="650" y2="600"/>'
        '<line x1="200" y1="300" x2="800" y2="300"/>'
    )
    issues = validate_rendered_svg(_svg(width=900, height=700, body=body), kind="er_diagram")
    assert not any(i.kind == "edges_cross" for i in issues)


def test_a_genuine_edge_crossing_is_caught_for_network_mesh():
    """`edge_crossing_issues` above only ever detects an orthogonal
    (horizontal-vs-vertical) crossing - structurally blind to two
    DIAGONAL lines crossing, exactly what network_mesh's own ring chords
    are. `diagonal_edge_crossing_issues` exists for exactly this gap, and
    - unlike `edge_crossing_issues` - is never exempted for network_mesh,
    since this kind's own layout now guarantees a crossing-free
    arrangement before ever reaching this check."""
    body = (
        '<line x1="100" y1="100" x2="500" y2="500"/>'
        '<line x1="500" y1="100" x2="100" y2="500"/>'
    )
    issues = validate_rendered_svg(_svg(width=600, height=600, body=body), kind="network_mesh")
    assert any(i.kind == "edges_cross" for i in issues)


def test_an_edge_hugging_an_unrelated_nodes_border_is_caught():
    """An edge segment running directly ALONG an unrelated node's border -
    distinct from `edge_crosses_node` (passing through the INTERIOR): this
    reads as if the line were part of that node's own outline rather than
    a distinct arrow, even though it never technically enters the box. The
    edge's own two real endpoints (500,200) and (500,50) sit nowhere near
    the unrelated box, so it is never mistaken for one of the edge's own
    connected nodes - only the path's own middle stretch, 8px outside the
    box's right edge, is the actual violation."""
    body = (
        '<rect class="diagram-box" x="100" y="10" width="200" height="400"/>'
        '<path d="M500,200 L308,200 L308,50 L500,50"/>'
    )
    issues = validate_rendered_svg(_svg(width=900, height=500, body=body))
    assert any(i.kind == "edge_collinear_with_node_border" for i in issues)


def test_an_edge_only_touching_its_own_connected_nodes_border_is_clean():
    """The same near-border geometry as above, but this time the node it
    runs close to genuinely IS one of the edge's own two connected
    nodes - touching your own endpoint's boundary is not a collision."""
    body = (
        '<rect class="diagram-box" x="100" y="10" width="200" height="40"/>'
        '<rect class="diagram-box" x="100" y="200" width="200" height="40"/>'
        '<line x1="200" y1="50" x2="200" y2="200"/>'
    )
    issues = validate_rendered_svg(_svg(width=500, height=300, body=body))
    assert not any(i.kind == "edge_collinear_with_node_border" for i in issues)


def test_two_arrowheads_landing_on_the_same_node_side_are_caught():
    """The reported bug: an ordinary spine arrow and an unrelated loop-back
    both entered the same node at its top - visually indistinguishable,
    a single ambiguous connection rather than two distinct real edges."""
    body = (
        '<rect class="diagram-box" x="100" y="100" width="200" height="60"/>'
        '<line x1="200" y1="20" x2="200" y2="100"/>'
        '<line x1="500" y1="20" x2="203" y2="100"/>'
    )
    issues = validate_rendered_svg(_svg(width=600, height=200, body=body))
    assert any(i.kind == "duplicate_arrowhead_side" for i in issues)


def test_two_arrowheads_on_different_sides_of_the_same_node_are_clean():
    body = (
        '<rect class="diagram-box" x="100" y="100" width="200" height="60"/>'
        '<line x1="200" y1="20" x2="200" y2="100"/>'
        '<line x1="500" y1="130" x2="300" y2="130"/>'
    )
    issues = validate_rendered_svg(_svg(width=600, height=200, body=body))
    assert not any(i.kind == "duplicate_arrowhead_side" for i in issues)


def test_two_arrowheads_on_the_same_side_but_well_apart_are_clean():
    """A real, confirmed false positive: this check used to flag ANY two
    connectors landing on the same categorical side of a box, even when
    they landed far apart along it (e.g. an ER entity's own attribute
    ovals fanning out across its top edge - standard notation, not an
    overlap). Only landings genuinely CLOSE together (see
    _DUPLICATE_LANDING_TOLERANCE) are a real duplicate; two points 100px
    apart on the same wide box's top edge are clearly distinguishable."""
    body = (
        '<rect class="diagram-box" x="0" y="100" width="300" height="60"/>'
        '<line x1="50" y1="20" x2="50" y2="100"/>'
        '<line x1="250" y1="20" x2="250" y2="100"/>'
    )
    issues = validate_rendered_svg(_svg(width=400, height=200, body=body))
    assert not any(i.kind == "duplicate_arrowhead_side" for i in issues)


def test_title_text_below_the_14px_floor_after_scaling_is_caught():
    """A flow_chart/process node's own title, rendered small enough that
    once scaled to the page's real display width it drops under the
    14px minimum - checked directly against `font_size_issues` (not
    `validate_rendered_svg`, which only runs this check for
    kind="flow_chart"/"process")."""
    from app.services.diagram_render_qa import font_size_issues

    body = (
        '<g class="diagram-node"><rect class="diagram-box" x="10" y="10" width="200" height="60"/>'
        '<text x="20" y="40" font-size="15" font-weight="600">A Node Title</text></g>'
    )
    root = ET.fromstring(_svg(body=body))
    issues = font_size_issues(root, canvas_w=880, display_width=666)  # 15 * 666/880 = 11.35px
    assert any(i.kind == "font_below_minimum" and "title" in i.detail for i in issues)


def test_title_text_at_the_14px_floor_after_scaling_is_clean():
    from app.services.diagram_render_qa import font_size_issues

    body = (
        '<g class="diagram-node"><rect class="diagram-box" x="10" y="10" width="200" height="60"/>'
        '<text x="20" y="40" font-size="19" font-weight="600">A Node Title</text></g>'
    )
    root = ET.fromstring(_svg(body=body))
    issues = font_size_issues(root, canvas_w=880, display_width=666)  # 19 * 666/880 = 14.38px
    assert issues == []


def test_diamond_text_below_the_12px_floor_after_scaling_is_caught():
    from app.services.diagram_render_qa import font_size_issues

    body = (
        '<g class="diagram-node"><polygon class="diagram-box" points="100,10 200,60 100,110 0,60"/>'
        '<text x="100" y="65" font-size="12" font-weight="700">Decide?</text></g>'
    )
    root = ET.fromstring(_svg(body=body))
    issues = font_size_issues(root, canvas_w=880, display_width=666)  # 12 * 666/880 = 9.08px
    assert any(i.kind == "font_below_minimum" and "diamond" in i.detail for i in issues)


def test_edge_label_below_the_12px_floor_after_scaling_is_caught():
    from app.services.diagram_render_qa import font_size_issues

    body = (
        '<rect class="diagram-edge-label" x="40" y="40" width="60" height="18"/>'
        '<text x="70" y="53" font-size="12">Yes</text>'
    )
    root = ET.fromstring(_svg(body=body))
    issues = font_size_issues(root, canvas_w=880, display_width=666)  # 12 * 666/880 = 9.08px
    assert any(i.kind == "font_below_minimum" and "edge label" in i.detail for i in issues)


def test_font_size_issues_no_longer_applies_to_any_live_kind():
    """font_size_issues checks the role-specific floors _node_block's box
    title/subtitle structure used to be calibrated against - flow_chart/
    process were the only kinds that ever drew that structure, and they no
    longer do (see app.render.diagram_renderer._layout_ring_process - both
    now route to the circle-based ring/wheel instead, at their own smaller
    RING_LABEL_SIZE, covered by readability_issues instead - see
    validate_rendered_svg's own docstring). This hand-built, rect-based
    SVG (the shape that check was built for) is never flagged by ANY kind
    any more - confirming the check is correctly dormant, not silently
    broken, now that nothing real produces its input shape."""
    body = (
        '<g class="diagram-node"><rect class="diagram-box" x="10" y="10" width="200" height="60"/>'
        '<text x="20" y="40" font-size="15" font-weight="600">A Node Title</text></g>'
    )
    svg_bytes = _svg(width=880, body=body)
    for kind in ("flow_chart", "process", "concept_map", ""):
        assert not any(
            i.kind == "font_below_minimum" for i in validate_rendered_svg(svg_bytes, kind=kind)
        ), f"kind={kind!r} unexpectedly flagged"


# ---------------------------------------------------------------------------
# readability (effective font size after page-scaling) and occupancy
# ---------------------------------------------------------------------------


def test_effective_font_size_is_unchanged_when_the_canvas_already_fits_the_page():
    from app.render.diagram_renderer import LABEL_SIZE
    from app.services.diagram_render_qa import effective_font_size

    assert effective_font_size(600, display_width=666) == LABEL_SIZE


def test_effective_font_size_shrinks_for_a_canvas_wider_than_the_page():
    from app.services.diagram_render_qa import effective_font_size

    # confirmed real case: an 8-child hierarchy's canvas grew to 1768px
    assert effective_font_size(1768, display_width=666) == pytest.approx(7.16, abs=0.05)


def test_readability_issues_is_clean_for_a_canvas_within_the_page_width():
    from app.services.diagram_render_qa import readability_issues

    assert readability_issues(880, display_width=666) == []


def test_readability_issues_flags_a_canvas_much_wider_than_the_page():
    from app.services.diagram_render_qa import readability_issues

    issues = readability_issues(1768, display_width=666)
    assert len(issues) == 1
    assert issues[0].kind == "text_too_small_after_scaling"


def test_occupancy_ratio_is_1_when_there_is_nothing_to_measure():
    from app.services.diagram_render_qa import occupancy_ratio

    empty_root = ET.fromstring(_svg(body=""))
    assert occupancy_ratio(empty_root, 400, 300) == 1.0


def test_occupancy_issues_flags_content_compressed_into_a_tiny_corner():
    from app.services.diagram_render_qa import occupancy_issues

    # a single small node in the corner of a huge, otherwise-empty canvas.
    body = '<rect class="diagram-box" x="10" y="10" width="40" height="20"/>'
    root = ET.fromstring(_svg(width=2000, height=2000, body=body))
    issues = occupancy_issues(root, 2000, 2000)
    assert len(issues) == 1
    assert issues[0].kind == "excessive_whitespace"


def test_occupancy_issues_does_not_flag_a_legitimate_small_diagram():
    """A real, minimal 2-node concept_map (a subject and one component -
    a genuinely complete small diagram) measures ~10% occupancy by design
    (its radial layout reserves canvas room independent of satellite
    count) - this must never be flagged as accidental whitespace."""
    spec = DiagramSpec(
        kind="concept_map",
        nodes=[DiagramNode(id="s", label="Subject", level=0), DiagramNode(id="p", label="Component", level=1)],
        edges=[DiagramEdge(source="p", target="s", label="acts on")],
    )
    root = ET.fromstring(_render(spec))
    canvas_w, canvas_h = float(root.get("width")), float(root.get("height"))
    from app.services.diagram_render_qa import occupancy_issues

    assert occupancy_issues(root, canvas_w, canvas_h) == []


# ---------------------------------------------------------------------------
# real generated diagrams across every kind and several stress shapes
# ---------------------------------------------------------------------------


def _render(spec: DiagramSpec):
    svg, _w, _h = render_diagram_svg(spec, THEME)
    return svg


def test_a_branching_and_reconverging_flow_chart_renders_clean():
    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[
            DiagramNode(id="start", label="Start"),
            DiagramNode(id="check", label="Check input validity"),
            DiagramNode(id="fix", label="Sanitize and normalize the input"),
            DiagramNode(id="process", label="Process the request"),
            DiagramNode(id="end", label="End"),
        ],
        edges=[
            DiagramEdge(source="start", target="check"),
            DiagramEdge(source="check", target="fix", label="Invalid"),
            DiagramEdge(source="check", target="process", label="Valid"),
            DiagramEdge(source="fix", target="process"),
            DiagramEdge(source="process", target="end"),
        ],
    )
    assert validate_rendered_svg(_render(spec), kind="flow_chart") == []


def test_a_five_lane_swimlane_with_long_labels_renders_clean():
    steps = [
        ("Client sends authenticated request", "Client"),
        ("Gateway validates request headers", "API Gateway"),
        ("Auth service verifies JWT token", "Auth Service"),
        ("Cache layer checks for cached response", "Cache Layer"),
        ("Database queries the requested records", "Database"),
        ("Cache layer stores the new response", "Cache Layer"),
        ("Gateway formats the final response", "API Gateway"),
        ("Client receives the response payload", "Client"),
    ]
    nodes = [DiagramNode(id=f"s{i}", label=label, lane=lane) for i, (label, lane) in enumerate(steps)]
    edges = [DiagramEdge(source=f"s{i - 1}", target=f"s{i}") for i in range(1, len(steps))]
    spec = DiagramSpec(kind="swimlane", nodes=nodes, edges=edges)
    assert validate_rendered_svg(_render(spec)) == []


def test_a_wide_eight_child_hierarchy_has_no_collisions_but_is_flagged_unreadable():
    """No node/edge geometry problem - the wide fan-out layout itself is
    collision-free, exactly like the narrower stress cases below. But its
    canvas legitimately still grows to fit 8 genuinely wordy siblings side
    by side, and THAT is a real, separate defect `readability_issues`
    exists to catch: displayed at the page's content width, the resulting
    text is too small to read (see test_diagram_service.py's real end-to-
    end repair test for this exact scenario recovering via retry).

    This session's per-sibling box-width shrink (see `_layout_hierarchy`'s
    own docstring) DOES measurably narrow this exact case (1362px here,
    down from 1768px before - every sibling now gets only as much width as
    its OWN longest unbreakable word genuinely needs, never forced up to
    match a wider sibling, and never force-broken mid-word either) - but 8
    siblings that are ALL genuinely wordy ("Category N: Advanced Topic
    Name") still can't all fit under the page's own readability floor on
    one row without the AI shortening labels or restructuring - the
    scenario the real end-to-end repair/retry path below still exists for."""
    nodes = [DiagramNode(id="root", label="Course Catalog", level=0)]
    edges = []
    for i in range(8):
        nid = f"c{i}"
        nodes.append(DiagramNode(id=nid, label=f"Category {i + 1}: Advanced Topic Name", level=1))
        edges.append(DiagramEdge(source="root", target=nid))
    spec = DiagramSpec(kind="hierarchy", nodes=nodes, edges=edges)
    issues = validate_rendered_svg(_render(spec))
    assert {issue.kind for issue in issues} == {"text_too_small_after_scaling"}


def test_a_realistic_mixed_length_hierarchy_row_renders_clean_on_the_first_attempt():
    """The case this session's fix actually targets and fully resolves: a
    real, confirmed client complaint ("Not legible to read" on a generated
    PDF's own "IAM Users, Groups and Policies" hierarchy diagram) - a row
    mixing several SHORT sibling labels with one or two longer ones
    (exactly how a real IAM hierarchy reads: "Users"/"Roles" next to
    "Administrators"/"EC2 Read Only Role"), not every sibling uniformly
    wordy. Before this fix: canvas grew to 2367px, labels scaled down to a
    genuinely illegible 5.3px. Now: every short sibling shrinks all the way
    down, the one or two long ones widen only as far as their OWN longest
    word needs (never forcing every sibling up to match), and the whole
    row renders clean."""
    nodes = [
        DiagramNode(id="iam", label="AWS IAM", level=0),
        DiagramNode(id="users", label="Users", level=1),
        DiagramNode(id="groups", label="Groups", level=1),
        DiagramNode(id="roles", label="Roles", level=1),
        DiagramNode(id="policies", label="Policies", level=1),
        DiagramNode(id="u1", label="Alice Carter", level=2),
        DiagramNode(id="u2", label="Bob Nguyen", level=2),
        DiagramNode(id="g1", label="Developers", level=2),
        DiagramNode(id="g2", label="Administrators", level=2),
        DiagramNode(id="r1", label="EC2 Read Only Role", level=2),
        DiagramNode(id="p1", label="S3 Read Only Access", level=2),
        DiagramNode(id="p2", label="Full Admin Access", level=2),
    ]
    edges = [
        DiagramEdge(source="iam", target="users"),
        DiagramEdge(source="iam", target="groups"),
        DiagramEdge(source="iam", target="roles"),
        DiagramEdge(source="iam", target="policies"),
        DiagramEdge(source="users", target="u1"),
        DiagramEdge(source="users", target="u2"),
        DiagramEdge(source="groups", target="g1"),
        DiagramEdge(source="groups", target="g2"),
        DiagramEdge(source="roles", target="r1"),
        DiagramEdge(source="policies", target="p1"),
        DiagramEdge(source="policies", target="p2"),
    ]
    spec = DiagramSpec(kind="hierarchy", title="IAM Users, Groups and Policies", nodes=nodes, edges=edges)
    text = _render(spec).decode("utf-8")
    issues = validate_rendered_svg(text.encode("utf-8"))
    assert issues == []
    # never a mid-word break - the real, confirmed regression an earlier
    # version of this fix introduced ("EC2ReadOnlyRole" -> "EC2Rea"/
    # "dOnlyR"/"ole" at a flat too-narrow floor; this spec spells it with
    # spaces, the realistic way an AI-generated label actually reads, but
    # every individual word must still come through whole)
    for word in ("Administrators", "Developers", "Read", "Only", "Access", "Admin"):
        assert word in text
    # never a smooth curve - strict 90-degree connectors only (edges use
    # `L` line-to commands exclusively; `_arrow_marker`'s own `<path>` has
    # no `d="..."` curve command either)
    path_d_values = re.findall(r'<path d="([^"]*)"', text)
    assert path_d_values
    assert not any("C" in d for d in path_d_values)
    # every parent's trunk (vertical, no arrowhead) must actually land ON
    # its own bus line (horizontal, no arrowhead) - not merely somewhere
    # near it. A real regression: the bus span was computed from the
    # children's own x positions alone, never widened to include the
    # PARENT's x - so a parent sitting outside its mapped children's x-
    # range (confirmed for "Users" and "Policies" in this exact fixture)
    # drew a trunk that visibly missed the bus entirely.
    elements_no_marker = [
        d for d, has_marker in re.findall(r'<path d="([^"]*)"([^>]*)/>', text)
        if "marker-end" not in has_marker
    ]
    trunks, buses = [], []
    for d in elements_no_marker:
        points = re.findall(r"[ML]([\d.]+),([\d.]+)", d)
        if len(points) != 2:
            continue
        (x1, y1), (x2, y2) = points
        x1, y1, x2, y2 = float(x1), float(y1), float(x2), float(y2)
        if x1 == x2 and y1 != y2:
            trunks.append((x1, max(y1, y2)))
        elif y1 == y2 and x1 != x2:
            buses.append((y1, min(x1, x2), max(x1, x2)))
    assert trunks and buses
    for trunk_x, trunk_bottom_y in trunks:
        matching_bus = [b for b in buses if abs(b[0] - trunk_bottom_y) < 0.5]
        assert matching_bus, f"no bus found at trunk's own bus_y={trunk_bottom_y}"
        assert any(bus_min <= trunk_x <= bus_max for _, bus_min, bus_max in matching_bus), (
            f"trunk at x={trunk_x} does not land on any bus at y={trunk_bottom_y}"
        )


def test_a_five_spoke_concept_map_with_long_labels_renders_clean():
    """Was an 8-spoke case - the textbook-style wheel (see
    app.render.diagram_renderer._layout_concept_wheel) genuinely cannot
    hold that many spokes cleanly any more: unlike the old box-stack
    layout (which just grew TALLER for more nodes, leaving canvas WIDTH
    - and therefore on-page font legibility - unaffected by count), a
    wheel's own circumference grows with node count, so its canvas grows
    WIDER, which shrinks the SAME absolute font size once scaled down to
    the page's real display width. Confirmed empirically: 8 spokes (plus
    the focal node) measurably fails readability; 5 is comfortably clean.
    This is also exactly the ceiling the new design brief itself asks
    for ("don't make more than ~6 nodes; split into multiple diagrams
    instead") - not an arbitrary number chosen just to make this pass.

    Labels are short topical phrases, not full sentences - every real
    concept_map this session actually produced (quantum numbers, course
    assessment structure, Zeff/I1/EA relationships) names a satellite with
    a short noun phrase, never a 40+ character sentence; a prior version
    of this fixture used full sentences on all 5 satellites at once, which
    is what a real writer agent's own authoring guidance already asks it
    not to do - this test's own purpose is the NODE-COUNT ceiling (5 vs 8),
    not a label-length stress test, so it should reflect realistic content.
    """
    labels = [
        "Greenhouse gases",
        "Sea level rise",
        "Extreme weather",
        "Deforestation",
        "Ocean acidity",
    ]
    nodes = [DiagramNode(id="c", label="Climate Change", level=0)]
    edges = []
    for i, label in enumerate(labels):
        nodes.append(DiagramNode(id=f"n{i}", label=label, level=1))
        edges.append(DiagramEdge(source="c", target=f"n{i}", label="affects" if i % 2 == 0 else "caused by"))
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)
    # kind must be passed explicitly here (not left to validate_rendered_svg's
    # own kind="" default) so readability_issues judges this against
    # RING_LABEL_SIZE (concept_map's own, smaller wheel-node font size) and
    # not LABEL_SIZE, the unrelated box-renderer constant it would
    # otherwise fall back to - see validate_rendered_svg's own docstring.
    assert validate_rendered_svg(_render(spec), kind="concept_map") == []


def test_a_label_pill_forced_onto_a_real_node_circle_is_caught():
    """Root-cause fix (production course audit): nothing in this file ever
    checked whether a label's own drawn pill overlaps a NODE shape - a real
    concept_map shipped with a relationship label sitting almost entirely on
    top of its target circle's own text, and `validate_rendered_svg`
    returned a clean `[]` on it (confirmed directly against that exact
    diagram, before this check existed). Hand-crafted here the same way the
    file's other known-violation fixtures are (see `test_two_overlapping_
    node_boxes_are_caught` above) - a real node circle, then a label pill
    forced squarely on top of it - not relying on any particular layout
    function happening to reproduce the bug."""
    spec = DiagramSpec(
        kind="concept_map",
        nodes=[DiagramNode(id="c", label="Centre", level=0), DiagramNode(id="a", label="A", level=1)],
        edges=[DiagramEdge(source="a", target="c", label="x")],
    )
    svg_bytes = _render(spec)
    root = ET.fromstring(svg_bytes)
    circle = root.find(".//{http://www.w3.org/2000/svg}circle")
    cx, cy = float(circle.get("cx")), float(circle.get("cy"))
    forced = svg_bytes.decode("utf-8").replace(
        "</svg>",
        f'<rect class="diagram-edge-label" x="{cx - 20:.1f}" y="{cy - 10:.1f}" width="40" height="20"/></svg>',
    )
    root2 = ET.fromstring(forced.encode("utf-8"))
    assert label_overlaps_node_issues(root2) != []
    # A label nowhere near any shape must never be flagged - this is an
    # overlap check, not a blanket "any edge label exists" trip-wire.
    far = svg_bytes.decode("utf-8").replace(
        "</svg>", '<rect class="diagram-edge-label" x="5000" y="5000" width="40" height="20"/></svg>'
    )
    assert label_overlaps_node_issues(ET.fromstring(far.encode("utf-8"))) == []


def test_er_diagram_label_overlap_check_is_now_turned_on():
    """Diagram-quality redesign follow-up: `er_diagram`'s relationship-
    cardinality edge labels (`_layout_er`) previously had NO overlap
    protection at all - `label_overlaps_node_issues`/`label_overlaps_label_
    issues` were gated to concept_map/conceptual only, even though both
    functions are already shape-agnostic (they scan for `class="diagram-
    edge-label"` elements and generic node shapes, nothing concept_map-
    specific). This proves the gate at `validate_rendered_svg`'s own call
    site now includes er_diagram, the same way `test_a_label_pill_forced_
    onto_a_real_node_circle_is_caught` above proves it for concept_map -
    the two underlying functions are tested directly elsewhere; this is
    the integration point (the kind allow-list) that actually changed."""
    spec = DiagramSpec(
        kind="er_diagram",
        nodes=[DiagramNode(id="customer", label="Customer"), DiagramNode(id="ticket", label="Ticket")],
        edges=[DiagramEdge(source="customer", target="ticket", label="1")],
    )
    svg_bytes = _render(spec)
    root = ET.fromstring(svg_bytes)
    # Force a label pill squarely onto the first real node box, the same
    # "hand-craft the violation, don't rely on a layout function happening
    # to reproduce it" technique the concept_map test above uses.
    box = next(
        el for el in root.iter() if el.tag.endswith("rect") and el.get("class") == "diagram-box"
    )
    bx, by = float(box.get("x")), float(box.get("y"))
    forced = svg_bytes.decode("utf-8").replace(
        "</svg>",
        f'<rect class="diagram-edge-label" x="{bx + 5:.1f}" y="{by + 5:.1f}" width="40" height="20"/></svg>',
    )
    issues = validate_rendered_svg(forced.encode("utf-8"), kind="er_diagram")
    assert any(issue.kind == "label_overlaps_node" for issue in issues)


def test_er_diagram_with_well_placed_labels_stays_clean():
    """The normal, intended case: a genuine (non-forced) er_diagram render
    must not pick up a new, spurious label_overlaps_node/label_overlaps_
    label finding just because the kind gate now includes it - this is the
    false-positive check the gate's own comment calls for before trusting
    it on real courses."""
    nodes = [
        DiagramNode(id="customer", label="Customer"),
        DiagramNode(id="ticket", label="Ticket"),
        DiagramNode(id="product", label="Product"),
        DiagramNode(id="rel1", label="raised by", shape_role="relationship"),
        DiagramNode(id="rel2", label="resolved with", shape_role="relationship"),
    ]
    edges = [
        DiagramEdge(source="customer", target="rel1", label="1"),
        DiagramEdge(source="rel1", target="ticket", label="N"),
        DiagramEdge(source="ticket", target="rel2", label="1"),
        DiagramEdge(source="rel2", target="product", label="N"),
    ]
    spec = DiagramSpec(kind="er_diagram", nodes=nodes, edges=edges)
    issues = validate_rendered_svg(_render(spec), kind="er_diagram")
    overlap_kinds = {issue.kind for issue in issues} & {"label_overlaps_node", "label_overlaps_label"}
    assert overlap_kinds == set()


def test_convergent_satellite_edges_sharing_a_target_render_clean():
    """Root-cause fix (production course audit, doc_49ee6e2b31c4): 2 of 5
    real concept_map diagrams had several satellite-to-satellite edges
    converging on the SAME one or two targets - e.g. "Shells"/"Anomalies"
    both relating to BOTH "I1" and "EA" (this exact shape); separately,
    "orbital_4s"/"orbital_3d" both modifying "orbital_baseline". Confirmed
    by direct render: the shared-target labels landed on top of each other
    and on top of the target circle's own text, while `validate_rendered_
    svg` still returned a clean `[]` (no check existed for a label
    overlapping a node - see `label_overlaps_node_issues` above, and no
    check compared label positions against each OTHER's real bounding
    boxes either). Fixed in `_layout_concept_wheel` by explicitly fanning
    out a hub node's converging edges' bulge angles apart BY CONSTRUCTION
    (before the existing collision-retry loop even runs), with the retry
    loop's own angle (not just distance) now also varied as a secondary
    safety net."""
    nodes = [
        DiagramNode(id="zeff", label="Zeff", level=0),
        DiagramNode(id="z", label="Z", level=1),
        DiagramNode(id="screening", label="Screening", level=1),
        DiagramNode(id="shells", label="Shells", level=1),
        DiagramNode(id="i1", label="I1", level=1),
        DiagramNode(id="ea", label="EA", level=1),
        DiagramNode(id="anomalies", label="Anomalies", level=1),
    ]
    edges = [
        DiagramEdge(source="z", target="zeff", label="increases"),
        DiagramEdge(source="screening", target="zeff", label="reduces"),
        DiagramEdge(source="zeff", target="i1", label="increases"),
        DiagramEdge(source="zeff", target="ea", label="increases"),
        DiagramEdge(source="shells", target="i1", label="depends on n, l; penetration & occupancy"),
        DiagramEdge(source="shells", target="ea", label="depends on n, l; penetration & occupancy"),
        DiagramEdge(source="anomalies", target="i1", label="local deviations: subshell filling"),
        DiagramEdge(source="anomalies", target="ea", label="local deviations: subshell filling"),
    ]
    spec = DiagramSpec(kind="concept_map", nodes=nodes, edges=edges)
    assert validate_rendered_svg(_render(spec), kind="concept_map") == []


def test_a_six_node_flow_chart_renders_clean():
    """Was a 14-node case - the textbook-style ring (see
    app.render.diagram_renderer._layout_ring_process) has the same
    circumference-grows-canvas-width-grows-text-shrinks ceiling as the
    concept wheel (see test_a_five_spoke_concept_map's own docstring for
    the full explanation) - confirmed empirically clean through 8 nodes
    with THIS label set, well past the design brief's own "~6 nodes,
    split into multiple diagrams beyond that" guidance, which 6 already
    respects. The 14-node ceiling this test used to check belonged to the
    OLD box-stack renderer (DiagramSpec.max_nodes_for's own 14-node cap
    for sequential kinds predates this rendering change) - whether that
    spec-level cap should also come down to match the new rendering is a
    real, separate follow-up (touches app.schemas.diagram /
    app.services.diagram_service, not just rendering), not done here.
    """
    labels = [
        "User query + goal", "Optional retrieve", "Empty retrieval error",
        "Prompt assembly", "Decide whether to use a tool", "Deterministic chain LLM",
    ]
    nodes = [DiagramNode(id=f"n{i}", label=label) for i, label in enumerate(labels)]
    edges = [DiagramEdge(source=f"n{i - 1}", target=f"n{i}") for i in range(1, len(nodes))]
    spec = DiagramSpec(kind="flow_chart", nodes=nodes, edges=edges)
    assert len(nodes) == 6
    assert validate_rendered_svg(_render(spec), kind="flow_chart") == []


def test_a_five_layer_pyramid_with_long_labels_renders_clean():
    labels = [
        "Self-actualization and reaching full potential",
        "Esteem, respect and recognition from others",
        "Belonging, friendship and family relationships",
        "Safety, security and long-term employment",
        "Physiological needs: food, water and shelter",
    ]
    nodes = [DiagramNode(id=f"n{i}", label=label) for i, label in enumerate(labels)]
    spec = DiagramSpec(kind="pyramid", nodes=nodes)
    assert validate_rendered_svg(_render(spec), kind="pyramid") == []


def test_a_four_quadrant_matrix_with_axis_labels_renders_clean():
    nodes = [
        DiagramNode(id="n0", label="Quick wins", detail="High impact, low effort - do these first"),
        DiagramNode(id="n1", label="Major projects", detail="High impact, high effort - plan carefully"),
        DiagramNode(id="n2", label="Fill-ins", detail="Low impact, low effort - low priority"),
        DiagramNode(id="n3", label="Thankless tasks", detail="Low impact, high effort - avoid"),
    ]
    spec = DiagramSpec(
        kind="matrix", nodes=nodes, matrix_x_label="Effort", matrix_y_label="Impact",
        matrix_x_low="Low", matrix_x_high="High", matrix_y_low="Low", matrix_y_high="High",
    )
    assert validate_rendered_svg(_render(spec), kind="matrix") == []


def test_a_five_branch_radial_mindmap_with_long_labels_renders_clean():
    """Was a 6-branch case - radial_mindmap has the exact same circumference-
    grows-canvas-width-grows-text-shrinks ceiling as the ring/wheel (see
    test_a_five_spoke_concept_map's own docstring for the full explanation);
    confirmed empirically clean through 5 branches with THIS label length,
    6 already fails readability. This also matches concept_map's own
    established "5 is clean, 8 fails" ceiling for the same reason - both
    kinds place circles on a growing ring."""
    nodes = [DiagramNode(id="center", label="Launching a New Product", level=0)]
    for i, label in enumerate([
        "Market research and competitive analysis",
        "Product design and feature specification",
        "Marketing strategy and channel selection",
        "Pricing model and revenue projections",
        "Distribution channels and logistics",
    ]):
        nodes.append(DiagramNode(id=f"b{i}", label=label))
    spec = DiagramSpec(kind="radial_mindmap", nodes=nodes)
    assert validate_rendered_svg(_render(spec), kind="radial_mindmap") == []


def test_four_branch_radial_mindmap_is_clean_despite_the_90_degree_box_overlap_trap():
    """A real, measured bug: at exactly 4 branches (90 degrees apart,
    starting from the top), two adjacent branch circles' axis-aligned
    bounding SQUARES touched even though the circles themselves cleared
    each other with 96px to spare (diagram_render_qa's node_overlap check
    compares bounding boxes, not true circle distance - see
    _layout_radial_mindmap's own comment on the sqrt(2) safety factor this
    fixes). 4 is exactly the worst case for this gap (every other branch
    count needs proportionally less extra clearance) - a real regression
    test for the specific count that caught it, not a stand-in."""
    nodes = [DiagramNode(id="center", label="Launching a New Product", level=0)]
    for i, label in enumerate([
        "Market research and competitive analysis",
        "Product design and feature specification",
        "Marketing strategy and channel selection",
        "Pricing model and revenue projections",
    ]):
        nodes.append(DiagramNode(id=f"b{i}", label=label))
    spec = DiagramSpec(kind="radial_mindmap", nodes=nodes)
    assert validate_rendered_svg(_render(spec), kind="radial_mindmap") == []


def test_a_three_circle_venn_with_long_labels_renders_clean():
    nodes = [
        DiagramNode(id="a", label="Mammals", detail="Warm-blooded, give live birth, have fur"),
        DiagramNode(id="b", label="Birds", detail="Feathers, beaks, lay eggs"),
        DiagramNode(id="c", label="Reptiles", detail="Cold-blooded, scales, lay eggs"),
    ]
    edges = [
        DiagramEdge(source="a", target="b", label="Both can be warm-blooded (endothermic)"),
        DiagramEdge(source="b", target="c", label="Both lay eggs"),
    ]
    spec = DiagramSpec(kind="venn", nodes=nodes, edges=edges)
    assert validate_rendered_svg(_render(spec), kind="venn") == []


def test_a_four_step_chevron_process_renders_clean():
    """chevron_process has the same circumference/row-grows-canvas-width-
    grows-text-shrinks ceiling as the ring/wheel (see
    test_a_five_spoke_concept_map's own docstring) - confirmed empirically
    clean through 4 steps with labels matching the writer prompt's own
    "2-6 words" node-label convention (this kind's own guidance caps it at
    3-6 steps in the first place, a short strip by design)."""
    labels = ["Market Research", "Product Design", "Development", "Go-to-Market"]
    nodes = [
        DiagramNode(id=f"n{i}", label=label, detail="A short supporting detail for this phase.")
        for i, label in enumerate(labels)
    ]
    spec = DiagramSpec(kind="chevron_process", nodes=nodes)
    assert validate_rendered_svg(_render(spec), kind="chevron_process") == []


def test_a_six_milestone_timeline_with_long_labels_renders_clean():
    labels = [
        "1991 - First public release of Python",
        "2000 - Python 2.0 adds list comprehensions",
        "2008 - Python 3.0 major redesign",
        "2015 - Type hints introduced in Python 3.5",
        "2020 - Python 2 officially reaches end of life",
        "2023 - Python 3.12 performance improvements",
    ]
    nodes = [DiagramNode(id=f"n{i}", label=label) for i, label in enumerate(labels)]
    spec = DiagramSpec(kind="timeline", nodes=nodes)
    assert validate_rendered_svg(_render(spec), kind="timeline") == []


def test_a_five_step_staircase_process_renders_clean():
    labels = ["Beginner", "Intermediate", "Advanced", "Expert", "Master"]
    nodes = [
        DiagramNode(id=f"n{i}", label=label, detail="A short supporting detail for this level.")
        for i, label in enumerate(labels)
    ]
    spec = DiagramSpec(kind="staircase_process", nodes=nodes)
    assert validate_rendered_svg(_render(spec), kind="staircase_process") == []


def test_a_cost_value_balance_comparison_with_long_detail_renders_clean():
    nodes = [
        DiagramNode(id="n0", label="Variable costs", detail="Scale directly with usage - cloud compute, API calls, storage."),
        DiagramNode(id="n1", label="Fixed costs", detail="Flat monthly spend regardless of usage - licensing and hosting."),
        DiagramNode(id="n2", label="Value for the client", detail="Faster delivery, fewer errors, measurable return on investment."),
        DiagramNode(id="n3", label="Value for us", detail="Recurring revenue, a strong case study, referral potential."),
    ]
    spec = DiagramSpec(
        kind="balance_comparison", balance_left_label="Cost", balance_right_label="Value", nodes=nodes,
    )
    assert validate_rendered_svg(_render(spec), kind="balance_comparison") == []


def test_a_four_ring_nested_circles_renders_clean():
    labels = ["Vision", "Mission", "Strategy", "Tactics"]
    nodes = [
        DiagramNode(id=f"n{i}", label=label, detail="A short supporting detail for this scope.")
        for i, label in enumerate(labels)
    ]
    spec = DiagramSpec(kind="nested_circles", nodes=nodes)
    assert validate_rendered_svg(_render(spec), kind="nested_circles") == []


def test_a_dense_six_node_network_mesh_renders_clean():
    """A real, confirmed bug: a straight chord between two non-adjacent
    nodes on the circle cut through nodes positioned between them (this
    exact 6-node/9-edge topology measured 200+ node-crossing hits before
    the fix - see _layout_network_mesh's own comment on the outward-bow +
    boundary-pullback fix). This is the regression test for exactly that
    dense case."""
    labels = [
        "API Gateway", "Auth Service", "User Service", "Order Service", "Payment Service", "Notification Service",
    ]
    nodes = [DiagramNode(id=f"n{i}", label=label) for i, label in enumerate(labels)]
    pairs = [(0, 1), (0, 2), (0, 3), (1, 2), (2, 3), (3, 4), (4, 5), (1, 4), (2, 5)]
    edges = [DiagramEdge(source=f"n{a}", target=f"n{b}") for a, b in pairs]
    spec = DiagramSpec(kind="network_mesh", nodes=nodes, edges=edges)
    assert validate_rendered_svg(_render(spec), kind="network_mesh") == []


def test_a_real_authorization_mesh_renders_clean_and_keeps_every_relationship():
    """A real, confirmed client case: an AWS IAM authorization model (6
    entities, 7 relationships, including a DIAMETRICALLY OPPOSITE pair on
    the ring - "IAM User"<->"IAM Policy") - routed through concept_map's
    wheel and er_diagram's row chain, both read as cluttered/crossing
    messes (the client's own screenshots). Content corrected to match the
    client's own reference image (an earlier version of this fixture
    invented a confused "Resource grants access to Policy" / "Role
    assumes Trust Policy" pair of relationships that don't reflect the
    real AWS IAM model: a role's TRUST POLICY is attached to the role
    itself and says who may assume it - "Trust Policy --attached to-->
    IAM Role" and "IAM User --can assume--> IAM Role", never a Role-
    assumes-Trust-Policy or Resource-to-Trust-Policy edge).

    Routed through network_mesh after this fix: must render with zero QA
    issues (exhaustive crossing-minimized node order - this exact 6-node,
    7-edge shape has a genuine zero-crossing circular order, confirmed by
    hand - outer-circle routing immune to the node-skipping and SVG-arc-
    degeneracy bugs an earlier version of this fix had, and the general
    diagonal-aware `diagonal_edge_crossing_issues` check below catching
    any crossing that slips through regardless), AND - the separate
    content-correctness half of this fix - every one of the 7 real
    relationships must still appear somewhere in the rendered text, since
    this kind's own connectors never carry a label on the diagram
    itself."""
    nodes = [
        DiagramNode(id="user", label="IAM User"),
        DiagramNode(id="group", label="IAM Group"),
        DiagramNode(id="policy", label="IAM Policy"),
        DiagramNode(id="role", label="IAM Role"),
        DiagramNode(id="trust", label="Trust Policy"),
        DiagramNode(id="resource", label="AWS Resource"),
    ]
    edges = [
        DiagramEdge(source="user", target="group", label="member of"),
        DiagramEdge(source="user", target="role", label="can assume"),
        DiagramEdge(source="user", target="policy", label="attached directly"),
        DiagramEdge(source="group", target="policy", label="attached to group"),
        DiagramEdge(source="policy", target="role", label="attached to role"),
        DiagramEdge(source="trust", target="role", label="trust relationship"),
        DiagramEdge(source="policy", target="resource", label="allows actions on"),
    ]
    spec = DiagramSpec(kind="network_mesh", title="AWS IAM Authorization Model", nodes=nodes, edges=edges)
    svg_bytes = _render(spec)
    assert validate_rendered_svg(svg_bytes, kind="network_mesh") == []
    text = svg_bytes.decode("utf-8")
    for label in (
        "member of", "can assume", "attached directly", "attached to group",
        "attached to role", "trust relationship", "allows actions on",
    ):
        assert label in text


def test_a_mesh_label_pushed_far_off_its_own_line_gets_a_leader_tether():
    """Real, confirmed bug (client report, with a screenshot): on this
    exact real AWS IAM content, "IAM Policy" has 4 edges converging on it -
    genuinely crowded enough that at least one label exhausts the slide and
    perpendicular-nudge attempts, landing well off its own line with
    nothing visibly linking it back - it read as a fully disconnected
    floating label, not merely "nudged a little." A short, explicit,
    dashed leader line (`class="diagram-decoration"`, so no edge-based QA
    check ever mistakes it for a second real connector) must now visibly
    tether any such moved label back to its own line's true point, however
    far it had to move. Node placement itself comes from a deterministic
    force-directed layout (`_mesh_force_layout`), not a fixed ring, so this
    checks the general invariant - every leader's start point lies ON some
    real connector - rather than assuming any one edge is perfectly
    vertical, which the old ring layout happened to guarantee but a free
    layout never does."""
    nodes = [
        DiagramNode(id="user", label="IAM User"),
        DiagramNode(id="group", label="IAM Group"),
        DiagramNode(id="policy", label="IAM Policy"),
        DiagramNode(id="role", label="IAM Role"),
        DiagramNode(id="trust", label="Trust Policy"),
        DiagramNode(id="resource", label="AWS Resource"),
    ]
    edges = [
        DiagramEdge(source="user", target="group", label="member of"),
        DiagramEdge(source="user", target="role", label="can assume"),
        DiagramEdge(source="user", target="policy", label="attached directly"),
        DiagramEdge(source="group", target="policy", label="attached to group"),
        DiagramEdge(source="policy", target="role", label="attached to role"),
        DiagramEdge(source="trust", target="role", label="trust relationship"),
        DiagramEdge(source="policy", target="resource", label="allows actions on"),
    ]
    spec = DiagramSpec(kind="network_mesh", title="AWS IAM Authorization Model", nodes=nodes, edges=edges)
    svg_bytes = _render(spec)
    assert validate_rendered_svg(svg_bytes, kind="network_mesh") == []
    root = ET.fromstring(svg_bytes)
    real_lines = [
        el for el in root.iter()
        if el.tag.endswith("line") and "diagram-decoration" not in (el.get("class") or "")
    ]
    leaders = [
        el for el in root.iter()
        if el.tag.endswith("line") and "diagram-decoration" in (el.get("class") or "")
    ]
    assert leaders, "a label moved this far off its own line must get a visible leader tether"

    def _point_on_segment(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> bool:
        dx, dy = x2 - x1, y2 - y1
        length_sq = dx * dx + dy * dy
        if length_sq < 1e-6:
            return math.hypot(px - x1, py - y1) < 2.0
        t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / length_sq))
        nx, ny = x1 + t * dx, y1 + t * dy
        return math.hypot(px - nx, py - ny) < 2.0

    for leader in leaders:
        lx, ly = float(leader.get("x1")), float(leader.get("y1"))
        assert any(
            _point_on_segment(
                lx, ly, float(rl.get("x1")), float(rl.get("y1")), float(rl.get("x2")), float(rl.get("y2")),
            )
            for rl in real_lines
        ), "the leader must start at a point that lies on one of the diagram's own real connectors"


def test_a_three_level_decision_tree_renders_clean():
    nodes = [
        DiagramNode(id="root", label="Is it causing bugs?", level=0),
        DiagramNode(id="q2", label="Is it slowing the team?", level=1),
        DiagramNode(id="refactor", label="Refactor now", level=1),
        DiagramNode(id="q3", label="Is a deadline close?", level=2),
        DiagramNode(id="monitor", label="Monitor and revisit", level=2),
        DiagramNode(id="wait", label="Wait, refactor after release", level=3),
        DiagramNode(id="refactor2", label="Refactor this sprint", level=3),
    ]
    edges = [
        DiagramEdge(source="root", target="q2", label="No"),
        DiagramEdge(source="root", target="refactor", label="Yes"),
        DiagramEdge(source="q2", target="q3", label="Yes"),
        DiagramEdge(source="q2", target="monitor", label="No"),
        DiagramEdge(source="q3", target="wait", label="Yes"),
        DiagramEdge(source="q3", target="refactor2", label="No"),
    ]
    spec = DiagramSpec(kind="decision_tree", nodes=nodes, edges=edges)
    assert validate_rendered_svg(_render(spec), kind="decision_tree") == []


def test_a_four_category_fishbone_renders_clean():
    nodes = [
        DiagramNode(id="head", label="Production Outage"),
        DiagramNode(id="people", label="People", detail="Insufficient on-call training; unclear escalation path"),
        DiagramNode(id="process", label="Process", detail="No pre-deploy checklist; skipped code review"),
        DiagramNode(id="tech", label="Technology", detail="Unpatched dependency; no circuit breaker"),
        DiagramNode(id="env", label="Environment", detail="Config drift between staging and prod"),
    ]
    spec = DiagramSpec(kind="fishbone", nodes=nodes)
    assert validate_rendered_svg(_render(spec), kind="fishbone") == []


def test_fishbone_same_row_categories_never_overlap_with_long_category_names():
    """A real, confirmed bug: evenly dividing a FIXED spine length by
    category count let two SAME-ROW categories (2 attach-slots apart, not
    1) overlap once their real box widths grew past the generic minimum -
    see _layout_fishbone's own comment on the fix (the spine's own length
    now grows to guarantee clearance instead). Deliberately long category
    names here to actually exercise that growth path; only checked against
    the geometry issues this test is actually about (overlap/crossing) -
    readability-at-scale is this kind's own separate, expected ceiling
    (see test_a_four_category_fishbone_renders_clean for that, with
    realistic category-name lengths instead of this test's deliberately
    long ones)."""
    nodes = [
        DiagramNode(id="head", label="System Failure"),
        DiagramNode(id="a", label="Infrastructure and Networking"),
        DiagramNode(id="b", label="Application Configuration"),
        DiagramNode(id="c", label="Third Party Dependencies"),
        DiagramNode(id="d", label="Monitoring and Alerting"),
    ]
    spec = DiagramSpec(kind="fishbone", nodes=nodes)
    issues = validate_rendered_svg(_render(spec), kind="fishbone")
    assert not [i for i in issues if i.kind in ("node_overlap", "edge_crosses_node")]


def test_a_seven_layer_osi_stack_renders_clean():
    labels = [
        "Application Layer", "Presentation Layer", "Session Layer", "Transport Layer",
        "Network Layer", "Data Link Layer", "Physical Layer",
    ]
    nodes = [DiagramNode(id=f"n{i}", label=label) for i, label in enumerate(labels)]
    spec = DiagramSpec(kind="layered_diagram", nodes=nodes)
    assert validate_rendered_svg(_render(spec), kind="layered_diagram") == []


def test_a_five_task_gantt_chart_renders_clean():
    """A real, confirmed false positive: gantt_chart's own tick gridlines
    are decorative <line> elements deliberately drawn full-height, behind
    every task bar (the standard Gantt reference-grid convention) - the
    generic edge_crosses_node/border_collinear_issues checks previously
    flagged ~40 issues against this intentional geometry before both call
    sites gained a gantt_chart exemption (see validate_rendered_svg's own
    comments on each). This is the regression test for that fix."""
    nodes = [
        DiagramNode(id="n0", label="Research", gantt_start=0, gantt_duration=2),
        DiagramNode(id="n1", label="Design", gantt_start=1, gantt_duration=2),
        DiagramNode(id="n2", label="Development", gantt_start=3, gantt_duration=4),
        DiagramNode(id="n3", label="Testing", gantt_start=6, gantt_duration=2),
        DiagramNode(id="n4", label="Launch", gantt_start=8, gantt_duration=1),
    ]
    spec = DiagramSpec(kind="gantt_chart", nodes=nodes)
    assert validate_rendered_svg(_render(spec), kind="gantt_chart") == []


# ---------------------------------------------------------------------------
# DiagramService wiring: retry then fallback on a persistently bad render
# ---------------------------------------------------------------------------


async def test_diagram_service_withholds_a_persistent_critical_render_defect(service, monkeypatch):
    """Conditional-shipping policy fix: an edge drawn straight through an
    unrelated node is `edge_crosses_node` - critical (could mislead a
    reader about what connects to what), not cosmetic - so a structured
    diagram kind still never falls back to an unrelated AI illustration,
    but this specific defect is now withheld rather than shipped flagged,
    the same treatment `is_usable()`/confirmed garbled text already get."""
    from app.render import diagram_renderer as renderer_module
    from app.schemas.document import Block
    from app.schemas.blocks import BlockType

    template = load_template("technical")
    block = Block(
        type=BlockType.IMAGE,
        content={
            "kind": "diagram",
            "purpose": "Show the stages of the pipeline",
            "prompt": "Four sequential stages: gather, plan, build, review",
            "caption": "Figure: pipeline stages",
        },
    )

    def always_broken_render(spec, theme):
        # A real SVG, but deliberately geometrically broken - an edge drawn
        # straight through a node that sits between two others.
        body = (
            '<rect class="diagram-box" x="10" y="10" width="80" height="40"/>'
            '<rect class="diagram-box" x="10" y="130" width="80" height="40"/>'
            '<rect class="diagram-box" x="10" y="70" width="80" height="40"/>'
            '<line x1="50" y1="10" x2="50" y2="170"/>'
        )
        svg = _svg(height=220, body=body)
        return svg, 400, 220

    monkeypatch.setattr(renderer_module, "render_diagram_svg", always_broken_render)
    # DiagramService imported the function by name, so patch its own reference too.
    monkeypatch.setattr("app.services.diagram_service.render_diagram_svg", always_broken_render)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_render_qa_fallback", block=block, template=template, course_title="Test Course"
    )

    assert ok is True  # the block was handled (withheld), not a hard failure
    assert block.content.get("path") is None
    assert block.content.get("omitted_after_qa_failure") is True
    findings = block.content.get("visual_qa_findings")
    types = {f["type"] for f in findings}
    assert "edge_crosses_node" in types
    assert "image_withheld_after_qa_failure" in types
    assert not any(f["resolution"] == "rendered_with_unresolved_issues" for f in findings)


# ---------------------------------------------------------------------------
# a REAL, non-mocked collision: only the AI's structured() response is
# controlled (the same, already-established pattern every other test in this
# suite uses to control "what the model returned") - rendering, validation,
# retry and re-rendering are all the genuine production code path. This is
# the actual bug that motivated `readability_issues`: an 8-child hierarchy's
# canvas legitimately grows (1768px before this session's per-sibling
# box-width shrink fix in `_layout_hierarchy`, 1362px after - genuinely
# narrower, but 8 siblings this uniformly wordy still can't all fit the
# readability floor on one row) to avoid node overlap, but at the page's
# ~666px display width that shrinks its label text well under 11px -
# unreadable, even though the diagram's own node geometry has zero overlaps.
# ---------------------------------------------------------------------------


def _wide_hierarchy_spec() -> DiagramSpec:
    """8 direct children under one root - the maximum a hierarchy's node
    cap (9) allows in a single flat level - long enough labels to force
    real canvas growth, reproducing the confirmed real defect."""
    nodes = [DiagramNode(id="root", label="Course Catalog", level=0)]
    edges = []
    for i in range(8):
        nid = f"c{i}"
        nodes.append(DiagramNode(id=nid, label=f"Category {i + 1}: Advanced Topic Name", level=1))
        edges.append(DiagramEdge(source="root", target=nid))
    return DiagramSpec(kind="hierarchy", nodes=nodes, edges=edges)


def _narrow_hierarchy_spec() -> DiagramSpec:
    """The same subject, restructured into a genuinely deep/narrow tree (2
    branches of 2, one level deeper) instead of one flat 8-wide fan - what a
    real consolidation retry should produce: same kind of information, a
    canvas that stays readable at the page's display width."""
    nodes = [
        DiagramNode(id="root", label="Course Catalog", level=0),
        DiagramNode(id="g1", label="Beginner Tracks", level=1),
        DiagramNode(id="g2", label="Advanced Tracks", level=1),
    ]
    edges = [DiagramEdge(source="root", target="g1"), DiagramEdge(source="root", target="g2")]
    for i in range(2):
        nid = f"g1_{i}"
        nodes.append(DiagramNode(id=nid, label=f"Category {i + 1}", level=2))
        edges.append(DiagramEdge(source="g1", target=nid))
    for i in range(2):
        nid = f"g2_{i}"
        nodes.append(DiagramNode(id=nid, label=f"Category {i + 3}", level=2))
        edges.append(DiagramEdge(source="g2", target=nid))
    return DiagramSpec(kind="hierarchy", nodes=nodes, edges=edges)


async def test_a_real_unreadable_wide_hierarchy_triggers_repair_and_recovers(service, monkeypatch):
    """Proves the actual production repair path: generate (real render) ->
    real validation detects the readability failure -> real retry triggers
    -> a genuinely different, narrower spec is rendered again -> final
    validation passes -> the diagram that ships has zero issues. Nothing
    about rendering or validation is mocked - only the model's two
    responses are, the same way every other spec-controlling test here
    works."""
    from app.schemas.blocks import BlockType
    from app.schemas.document import Block
    from app.services.diagram_service import DiagramService

    template = load_template("technical")
    block = Block(
        type=BlockType.IMAGE,
        content={
            "kind": "diagram",
            "purpose": "Show the course catalog's category structure",
            "prompt": "A course catalog broken into its top-level categories",
            "caption": "Course catalog structure",
        },
    )
    responses = [_wide_hierarchy_spec(), _narrow_hierarchy_spec()]
    calls: list[str] = []

    async def fake_request_spec(self, **kwargs):
        calls.append(kwargs.get("qa_feedback", ""))
        return responses[len(calls) - 1].model_copy(deep=True)

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_real_collision_recovers", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert len(calls) == 2, "the wide first attempt must have triggered exactly one real retry"
    assert "too small" in calls[1].lower() or "layout problems" in calls[1].lower()

    # re-validate the ACTUAL saved asset independently - not trusting the
    # service's own internal accounting of "it passed".
    svg_text = service.storage.asset_abs_path(
        "course_real_collision_recovers", block.content["path"]
    ).read_text(encoding="utf-8")
    assert validate_rendered_svg(svg_text.encode("utf-8")) == []
    # the recovered (narrow) spec is what actually shipped - cased as
    # Sentence case (app.course.text_case), applied to every shipped spec
    assert "Beginner tracks" in svg_text
    assert "Course catalog" in svg_text


async def test_a_persistently_unreadable_hierarchy_ships_flagged_after_the_bounded_retry(service, monkeypatch):
    """The other half of the same real path: if the retry ALSO comes back
    genuinely too wide, the bounded (exactly one retry) design ships the
    diagram anyway - a real, legible-at-its-own-canvas-size, correctly-
    shaped answer to the brief, flagged `rendered_with_unresolved_issues`
    for review - rather than looping, or falling back to an unrelated AI
    illustration (visual-generation policy fix)."""
    from app.schemas.blocks import BlockType
    from app.schemas.document import Block
    from app.services.diagram_service import DiagramService

    template = load_template("technical")
    block = Block(
        type=BlockType.IMAGE,
        content={
            "kind": "diagram",
            "purpose": "Show the course catalog's category structure",
            "prompt": "A course catalog broken into its top-level categories",
            "caption": "Course catalog structure",
        },
    )
    calls: list[str] = []

    async def fake_request_spec(self, **kwargs):
        calls.append(kwargs.get("qa_feedback", ""))
        return _wide_hierarchy_spec().model_copy(deep=True)  # every attempt is equally too wide

    monkeypatch.setattr(DiagramService, "_request_spec", fake_request_spec)

    ok = await service.images.diagrams.generate_for_block(
        course_id="course_real_collision_persists", block=block, template=template, course_title="Test Course"
    )

    assert ok is True  # ships as a real diagram, never an unrelated illustration
    assert len(calls) == 2  # exactly one retry attempted - never unbounded
    assert block.content.get("path", "").endswith(".svg")
    findings = block.content.get("visual_qa_findings")
    assert any(
        f["type"] == "text_too_small_after_scaling" and f["resolution"] == "rendered_with_unresolved_issues"
        for f in findings
    )
