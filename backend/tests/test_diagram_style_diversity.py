"""Course-level STYLE diversity for flow_chart/process and smart_art -
app.services.diagram_style_diversity, and its wiring into
app.services.diagram_service._apply_style_diversity. Mirrors
test_visual_consistency.py's own shape (a pure registry, tested directly,
plus the one function that actually mutates a spec using it) - the
identical, already-proven pattern this module deliberately follows."""

from __future__ import annotations

from app.render.diagram_renderer import (
    _FLOW_CHART_STYLES,
    _flow_chart_style,
    _smart_art_eligible_styles,
    _smart_art_style,
    flow_chart_allow_standard_only,
    render_diagram_svg,
)
from app.schemas.diagram import DiagramEdge, DiagramNode, DiagramSpec
from app.schemas.template import TemplateTheme
from app.services.diagram_render_qa import validate_rendered_svg
from app.services.diagram_service import _apply_style_diversity
from app.services.diagram_style_diversity import (
    FLOW_CHART_GROUP,
    SMART_ART_GROUP,
    DiagramStyleDiversityRegistry,
)

# Two real titles whose own flow_chart `_flow_chart_style` hash, with a
# fixed set of 4 linear labels, both naturally land on "zigzag" - found by
# brute-force search (guaranteed to exist by pure pigeonhole, since there
# are only 9 possible style outputs). Re-found after adding the new
# "spiral" style shifted every title's own hash-modulo pick (the style
# tuple it divides against grew from 8 to 9 items) - the previous pair
# ("Procedure 3"/"Procedure 4", both "step_cards") no longer collide
# post-change, confirmed by _assert_fixtures_still_collide below, which
# exists for exactly this "this file's own fixtures silently went stale"
# scenario.
_FLOW_LABELS = ["Start", "Step A", "Step B", "End"]
_FLOW_TITLE_A = "Procedure 2"
_FLOW_TITLE_B = "Procedure 14"

# Two real titles whose own smart_art `_smart_art_style` hash, with a
# fixed set of 5 labels, both naturally land on "arrow_ring" - same
# brute-force guarantee (13 eligible styles at node_count=5, found well
# within 50 tries). Re-found because the previous pair ("Concepts 0"/
# "Concepts 45") had already gone stale from adding the new "arrow_ring"
# style to the rotation (the style tuple it divides against grew from 12
# to 13 items) - confirmed by _assert_fixtures_still_collide below, which
# exists for exactly this "this file's own fixtures silently went stale"
# scenario.
_SMART_ART_LABELS = ["A", "B", "C", "D", "E"]
_SMART_ART_TITLE_A = "Concepts 9"
_SMART_ART_TITLE_B = "Concepts 29"


def _assert_fixtures_still_collide() -> None:
    """Guards every test below against the renderer's own hash inputs
    (`_FLOW_CHART_STYLES`'s order, `_smart_art_eligible_styles`'s list)
    ever changing in a way that silently breaks this file's hand-picked
    collision fixtures - a clear assertion failure here instead of every
    test in this file failing for a confusing, unrelated-looking reason."""
    key_a = _FLOW_TITLE_A + "|" + "|".join(_FLOW_LABELS)
    key_b = _FLOW_TITLE_B + "|" + "|".join(_FLOW_LABELS)
    assert _flow_chart_style(key_a, allow_standard_only=False) == "zigzag"
    assert _flow_chart_style(key_b, allow_standard_only=False) == "zigzag"
    key_a2 = _SMART_ART_TITLE_A + "|" + "|".join(_SMART_ART_LABELS)
    key_b2 = _SMART_ART_TITLE_B + "|" + "|".join(_SMART_ART_LABELS)
    assert _smart_art_style(key_a2, node_count=5) == "arrow_ring"
    assert _smart_art_style(key_b2, node_count=5) == "arrow_ring"


def _linear_flow_spec(title: str) -> DiagramSpec:
    nodes = [DiagramNode(id=f"n{i}", label=label) for i, label in enumerate(_FLOW_LABELS)]
    edges = [
        DiagramEdge(source=nodes[i].id, target=nodes[i + 1].id) for i in range(len(nodes) - 1)
    ]
    return DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)


def _branching_flow_spec(title: str) -> DiagramSpec:
    """A genuine decision/branch - `flow_chart_allow_standard_only` must
    return True for this, the one case this whole feature must never
    touch."""
    nodes = [DiagramNode(id=f"n{i}", label=label) for i, label in enumerate(_FLOW_LABELS)]
    edges = [
        DiagramEdge(source=nodes[0].id, target=nodes[1].id),
        DiagramEdge(source=nodes[0].id, target=nodes[2].id),
        DiagramEdge(source=nodes[1].id, target=nodes[3].id),
        DiagramEdge(source=nodes[2].id, target=nodes[3].id),
    ]
    return DiagramSpec(kind="flow_chart", title=title, nodes=nodes, edges=edges)


def _smart_art_spec(title: str) -> DiagramSpec:
    nodes = [DiagramNode(id=f"n{i}", label=label) for i, label in enumerate(_SMART_ART_LABELS)]
    return DiagramSpec(kind="smart_art", title=title, nodes=nodes)


def test_fixtures_actually_collide():
    _assert_fixtures_still_collide()


# --- DiagramStyleDiversityRegistry (pure, no spec/rendering involved) ---


def test_first_claim_in_a_bucket_gets_its_own_natural_style():
    registry = DiagramStyleDiversityRegistry()
    assert registry.claim_style(FLOW_CHART_GROUP, "course_1", "ribbon", _FLOW_CHART_STYLES) == "ribbon"


def test_a_colliding_second_claim_gets_reassigned_to_an_unused_eligible_style():
    registry = DiagramStyleDiversityRegistry()
    first = registry.claim_style(FLOW_CHART_GROUP, "course_1", "ribbon", _FLOW_CHART_STYLES)
    second = registry.claim_style(FLOW_CHART_GROUP, "course_1", "ribbon", _FLOW_CHART_STYLES)
    assert first == "ribbon"
    assert second != "ribbon"
    assert second in _FLOW_CHART_STYLES


def test_a_non_colliding_claim_keeps_its_own_natural_style_even_after_others_claimed():
    registry = DiagramStyleDiversityRegistry()
    registry.claim_style(FLOW_CHART_GROUP, "course_1", "ribbon", _FLOW_CHART_STYLES)
    claimed = registry.claim_style(FLOW_CHART_GROUP, "course_1", "zigzag", _FLOW_CHART_STYLES)
    assert claimed == "zigzag"


def test_claims_cycle_rather_than_degenerate_once_every_style_is_used():
    registry = DiagramStyleDiversityRegistry()
    claimed = [
        registry.claim_style(FLOW_CHART_GROUP, "course_1", "ribbon", _FLOW_CHART_STYLES)
        for _ in range(len(_FLOW_CHART_STYLES))
    ]
    # Every one of the 8 real diagrams so far got a genuinely distinct style.
    assert sorted(claimed) == sorted(_FLOW_CHART_STYLES)
    # The 9th diagram in this course+group: every style has now been used
    # once, so this starts a fresh cycle from the natural pick, instead of
    # being stuck forever returning whatever the inner loop happened to
    # land on last.
    ninth = registry.claim_style(FLOW_CHART_GROUP, "course_1", "ribbon", _FLOW_CHART_STYLES)
    assert ninth == "ribbon"
    tenth = registry.claim_style(FLOW_CHART_GROUP, "course_1", "ribbon", _FLOW_CHART_STYLES)
    assert tenth != "ribbon"


def test_a_single_eligible_style_group_always_returns_the_natural_style_unchanged():
    registry = DiagramStyleDiversityRegistry()
    first = registry.claim_style(SMART_ART_GROUP, "course_1", "list", ["list"])
    second = registry.claim_style(SMART_ART_GROUP, "course_1", "list", ["list"])
    assert first == "list"
    assert second == "list"


def test_different_courses_never_share_claimed_styles():
    registry = DiagramStyleDiversityRegistry()
    registry.claim_style(FLOW_CHART_GROUP, "course_1", "ribbon", _FLOW_CHART_STYLES)
    claimed = registry.claim_style(FLOW_CHART_GROUP, "course_2", "ribbon", _FLOW_CHART_STYLES)
    assert claimed == "ribbon"  # a fresh course's bucket has never seen "ribbon" before


def test_different_groups_in_the_same_course_never_share_claimed_styles():
    registry = DiagramStyleDiversityRegistry()
    registry.claim_style(FLOW_CHART_GROUP, "course_1", "list", _FLOW_CHART_STYLES)
    claimed = registry.claim_style(SMART_ART_GROUP, "course_1", "list", _smart_art_eligible_styles(5))
    assert claimed == "list"  # flow_chart's own "list"-named claim never touches smart_art's bucket


def test_registry_evicts_the_least_recently_used_bucket_once_over_its_bound():
    registry = DiagramStyleDiversityRegistry(max_buckets=2)
    registry.claim_style(FLOW_CHART_GROUP, "course_a", "ribbon", _FLOW_CHART_STYLES)
    registry.claim_style(FLOW_CHART_GROUP, "course_b", "ribbon", _FLOW_CHART_STYLES)
    registry.claim_style(FLOW_CHART_GROUP, "course_c", "ribbon", _FLOW_CHART_STYLES)  # pushes course_a out
    # course_a's bucket was evicted - its own first claim is forgotten, so "ribbon" is
    # claimable again there as if it were brand new.
    assert registry.claim_style(FLOW_CHART_GROUP, "course_a", "ribbon", _FLOW_CHART_STYLES) == "ribbon"


# --- _apply_style_diversity (the actual spec-mutating integration point) ---


def test_apply_style_diversity_leaves_the_first_diagram_of_a_course_untouched():
    spec = _linear_flow_spec(_FLOW_TITLE_A)
    changed = _apply_style_diversity("course_1", spec)
    assert changed is False
    assert spec.style_override == ""


def test_apply_style_diversity_reassigns_a_colliding_second_flow_chart():
    spec_a = _linear_flow_spec(_FLOW_TITLE_A)
    spec_b = _linear_flow_spec(_FLOW_TITLE_B)
    _apply_style_diversity("course_x", spec_a)
    changed = _apply_style_diversity("course_x", spec_b)
    assert changed is True
    assert spec_b.style_override != ""
    assert spec_b.style_override != "zigzag"
    # The override actually takes effect in the renderer's own dispatch -
    # not just a field that sits there unused.
    key_b = spec_b.title + "|" + "|".join(n.label for n in spec_b.nodes)
    rendered_style = _flow_chart_style(
        key_b, allow_standard_only=flow_chart_allow_standard_only(spec_b.nodes, spec_b.edges),
        override=spec_b.style_override,
    )
    assert rendered_style == spec_b.style_override


def test_apply_style_diversity_never_touches_a_genuine_branching_flow_chart():
    spec = _branching_flow_spec(_FLOW_TITLE_A)
    assert flow_chart_allow_standard_only(spec.nodes, spec.edges) is True
    changed = _apply_style_diversity("course_y", spec)
    assert changed is False
    assert spec.style_override == ""


def test_a_forced_standard_flow_chart_never_consumes_a_style_slot_from_a_free_sibling():
    # A branching diagram "uses" standard for correctness, not choice - a
    # LATER, non-forced diagram that would also naturally land on
    # "standard" must still be allowed to keep it.
    branching = _branching_flow_spec("Some branching procedure")
    _apply_style_diversity("course_z", branching)
    key = "Procedure 1|" + "|".join(_FLOW_LABELS)  # known from the earlier collision search: -> "standard"
    assert _flow_chart_style(key, allow_standard_only=False) == "standard"
    linear = _linear_flow_spec("Procedure 1")
    changed = _apply_style_diversity("course_z", linear)
    assert changed is False
    assert linear.style_override == ""


def test_apply_style_diversity_reassigns_a_colliding_second_smart_art():
    spec_a = _smart_art_spec(_SMART_ART_TITLE_A)
    spec_b = _smart_art_spec(_SMART_ART_TITLE_B)
    _apply_style_diversity("course_sa", spec_a)
    changed = _apply_style_diversity("course_sa", spec_b)
    assert changed is True
    assert spec_b.style_override != ""
    assert spec_b.style_override != "arrow_ring"
    key_b = spec_b.title + "|" + "|".join(n.label for n in spec_b.nodes)
    rendered_style = _smart_art_style(key_b, node_count=len(spec_b.nodes), override=spec_b.style_override)
    assert rendered_style == spec_b.style_override


def test_apply_style_diversity_never_touches_a_sparse_smart_art_under_four_nodes():
    nodes = [DiagramNode(id="a", label="One"), DiagramNode(id="b", label="Two")]
    spec = DiagramSpec(kind="smart_art", title="Sparse", nodes=nodes)
    changed = _apply_style_diversity("course_sparse", spec)
    assert changed is False
    assert spec.style_override == ""


def test_apply_style_diversity_ignores_an_unrelated_diagram_kind():
    nodes = [DiagramNode(id=f"n{i}", label=f"Concept {i}") for i in range(6)]
    spec = DiagramSpec(kind="cycle", title="A cycle", nodes=nodes)
    changed = _apply_style_diversity("course_cycle", spec)
    assert changed is False
    assert spec.style_override == ""


def test_the_reassigned_second_flow_chart_still_renders_with_no_qa_issues():
    spec_a = _linear_flow_spec(_FLOW_TITLE_A)
    spec_b = _linear_flow_spec(_FLOW_TITLE_B)
    _apply_style_diversity("course_render", spec_a)
    _apply_style_diversity("course_render", spec_b)
    svg_bytes, _, _ = render_diagram_svg(spec_b, TemplateTheme())
    assert validate_rendered_svg(svg_bytes, kind="flow_chart") == []
