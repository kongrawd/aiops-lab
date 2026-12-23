"""The layer dimension: the feature, so it gets the most direct tests.

The load-bearing claim is the boundary-node rule. If a cross-layer edge such as
``Compute -ASSUMES-> Role`` were invisible in the security view, the whole layer
feature would quietly answer the wrong question, and no other test would notice.
"""

from __future__ import annotations

import pytest

from topo import view
from topo.maps.loader import MapError, _parse_layers
from topo.model.taxonomy import KIND_PARENTS, LAYERS, RELS


def test_every_rel_has_a_layer(maps):
    """An edge in no layer is invisible in every view. Caught at load time."""
    for rel in RELS:
        assert maps.layers_for_rel(rel), f"{rel} has no layer"


def test_every_kind_resolves_to_a_layer_through_ancestry(maps):
    """A kind with no explicit entry must inherit, not fall out of every view."""
    for kind in KIND_PARENTS:
        assert maps.layers_for_kind(kind), f"{kind} resolves to no layer"


def test_kind_layers_are_a_subset_of_the_closed_set(maps):
    for kind in KIND_PARENTS:
        assert maps.layers_for_kind(kind) <= set(LAYERS)


def test_unknown_kind_still_lands_in_architecture(maps):
    """An unmapped resource type must stay visible somewhere, or coverage lies."""
    assert "architecture" in maps.layers_for_kind("SomeTypeInventedTomorrow")


def test_facet_promotes_into_security(maps):
    """internet_exposed is a security concern whatever the resource is."""
    plain = maps.layers_for_kind("LoadBalancer")
    exposed = maps.layers_for_kind("LoadBalancer", frozenset({"internet_exposed"}))
    assert "security" not in plain
    assert "security" in exposed
    assert plain <= exposed, "a facet must ADD layers, never remove them"


def test_firewall_is_both_network_and_security(maps):
    """The overlap that justifies multi-membership existing at all."""
    assert maps.layers_for_kind("Firewall") >= {"network", "security"}


@pytest.mark.parametrize(
    "block,bad",
    [
        ("kinds", {"kinds": {"Resource": ["architecture"], "Compute": ["nonsense"]}}),
        ("rels", {"kinds": {"Resource": ["architecture"]}, "rels": {"CONTAINS": ["nope"]}}),
        ("empty", {"kinds": {"Resource": []}}),
    ],
)
def test_bad_layers_yaml_fails_at_load(block, bad):
    """Eager validation: a typo'd layer must fail here, not three layers downstream."""
    with pytest.raises(MapError):
        _parse_layers(bad)


def test_missing_rel_assignment_fails_at_load():
    with pytest.raises(MapError, match="invisible in every view"):
        _parse_layers({"kinds": {"Resource": ["architecture"]}, "rels": {"CONTAINS": ["network"]}})


def test_missing_resource_backstop_fails_at_load():
    all_rels = {r: ["architecture"] for r in RELS}
    with pytest.raises(MapError, match="ancestry backstop"):
        _parse_layers({"kinds": {"Compute": ["application"]}, "rels": all_rels})


# ---------------------------------------------------------------------------
# the boundary-node rule
# ---------------------------------------------------------------------------


def test_cross_layer_edge_is_visible_with_its_endpoint_as_boundary(nodes_edges):
    """Compute -ASSUMES-> Role must appear in the SECURITY view.

    Compute is an application citizen, not a security one. Intersecting node layers —
    the design that looks correct — would drop this edge from every view and hide
    exactly the fact a security reviewer opens the view to find.
    """
    nodes, edges = nodes_edges
    sg = view.by_layer(nodes, edges, "security")

    assumes = [e for e in sg.edges if e["rel"] == "ASSUMES"]
    assert assumes, "ASSUMES edges missing from the security view"

    instance = next(n for n in sg.nodes.values() if n["name"] == "checkout-api-1")
    assert "security" not in instance["layers"], "fixture no longer exercises the rule"
    assert instance["node_id"] in sg.boundary, "endpoint should be flagged as boundary"
    assert instance not in sg.primary


def test_layer_citizens_are_not_flagged_boundary(nodes_edges):
    nodes, edges = nodes_edges
    sg = view.by_layer(nodes, edges, "security")
    role = next(n for n in sg.nodes.values() if n["name"] == "checkout-task-role")
    assert "security" in role["layers"]
    assert role["node_id"] not in sg.boundary


def test_layer_views_partition_edges_by_rel_not_by_endpoint(nodes_edges):
    """Every edge in a view must declare that layer. No implicit inclusion."""
    nodes, edges = nodes_edges
    for layer in LAYERS:
        sg = view.by_layer(nodes, edges, layer)
        for e in sg.edges:
            assert layer in e["layers"], f"{e['rel']} leaked into the {layer} view"


def test_every_layer_is_non_empty_on_the_fixture(nodes_edges):
    """The fixture is meant to exercise all four. If one is empty, it stopped doing so."""
    nodes, edges = nodes_edges
    for layer in LAYERS:
        sg = view.by_layer(nodes, edges, layer)
        assert sg.primary, f"{layer} has no citizens in the fixture estate"
        assert sg.edges, f"{layer} has no relationships in the fixture estate"


def test_tenant_filter_keeps_the_edges_that_leave_the_tenant(nodes_edges):
    """Filtering to one account must not hide its cross-account dependencies.

    That would invert the tool's purpose: you narrow to an account precisely to see
    what it reaches outside itself.
    """
    nodes, edges = nodes_edges
    sg = view.by_layer(nodes, edges, "security", tenant="100000000001")
    crossing = [e for e in sg.edges if e["crosses_tenant"]]
    assert crossing, "cross-account security edges vanished under a tenant filter"
    for e in crossing:
        far = e["to_id"] if e["from_tenant"] == "100000000001" else e["from_id"]
        assert far in sg.nodes, "the far end of a crossing edge must be pulled in"


def test_edge_layer_census_matches_the_views(graph, nodes_edges):
    nodes, edges = nodes_edges
    census = graph.layer_census()
    for layer, counts in census.items():
        in_layer = [e for e in edges if layer in e["layers"]]
        assert counts["edges"] == len(in_layer)
