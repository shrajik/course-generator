"""`apply_sentence_case` mutates a DiagramSpec's own short labels in place -
the single shared pass both the `diagram` and `concept_experience`
pipelines call on their final spec (see diagram_service.py and
concept_visual_service.py)."""

from __future__ import annotations

from app.schemas.diagram import (
    DecisionCriterion,
    DiagramEdge,
    DiagramNode,
    DiagramSpec,
    InteractionSpec,
    VisualEntity,
)
from app.services.diagram_label_casing import apply_sentence_case


def test_node_and_edge_labels_are_cased_and_report_a_change():
    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[DiagramNode(id="a", label="AdminPolicy"), DiagramNode(id="b", label="Already correct")],
        edges=[DiagramEdge(source="a", target="b", label="Apply Security Policies")],
    )
    assert apply_sentence_case(spec) is True
    assert spec.nodes[0].label == "Admin policy"
    assert spec.nodes[1].label == "Already correct"
    assert spec.edges[0].label == "Apply security policies"


def test_the_title_and_axis_labels_are_cased_too():
    spec = DiagramSpec(kind="graph", title="Manage User Credentials", x_label="Time", y_label="CPU Usage")
    assert apply_sentence_case(spec) is True
    assert spec.title == "Manage user credentials"
    assert spec.y_label == "CPU usage"


def test_a_detail_field_is_never_touched():
    """detail/description are free-text prose, out of scope - see
    app.course.text_case's own module docstring on why."""
    spec = DiagramSpec(
        kind="flow_chart",
        nodes=[DiagramNode(id="a", label="Review Access", detail="Alice reviews each Request Carefully.")],
    )
    apply_sentence_case(spec)
    assert spec.nodes[0].detail == "Alice reviews each Request Carefully."


def test_a_node_id_shape_role_and_icon_are_never_touched():
    spec = DiagramSpec(
        kind="data_flow_diagram",
        nodes=[DiagramNode(id="AdminPolicy", label="AdminPolicy", shape_role="Store", icon="database", color="Blue")],
    )
    apply_sentence_case(spec)
    node = spec.nodes[0]
    assert node.id == "AdminPolicy" and node.shape_role == "Store"
    assert node.icon == "database" and node.color == "Blue"


def test_entities_decision_criteria_and_interactions_are_cased():
    spec = DiagramSpec(
        kind="concept_experience",
        entities=[VisualEntity(id="e1", label="DevOpsPolicy")],
        decision_criteria=[DecisionCriterion(name="Review Access Permissions")],
        interactions=[InteractionSpec(trigger_label="Apply Security Policies")],
    )
    assert apply_sentence_case(spec) is True
    assert spec.entities[0].label == "DevOps policy"
    assert spec.decision_criteria[0].name == "Review access permissions"
    assert spec.interactions[0].trigger_label == "Apply security policies"


def test_nothing_needing_a_change_reports_false():
    spec = DiagramSpec(
        kind="flow_chart", title="Already correct",
        nodes=[DiagramNode(id="a", label="Already correct")],
    )
    assert apply_sentence_case(spec) is False
