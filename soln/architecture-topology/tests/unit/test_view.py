"""The renderer: bounded, honest about truncation, and readable.

"Readable" is testable in a narrow but useful sense: the tree must not echo every
relationship twice, and it must not present our own grouping as discovered topology.
"""

from __future__ import annotations

import pytest

from topo import view


def test_views_are_capped_and_say_so(nodes_edges):
    """Silently cutting a view off is worse than saying "12 more"."""
    nodes, edges = nodes_edges
    sg = view.by_layer(nodes, edges, "architecture", max_nodes=5)
    assert len(sg.nodes) <= 5
    assert sg.truncated, "a capped view must record what it left out"
    assert "not shown" in view.render_text(sg)


def test_a_capped_view_never_emits_an_edge_with_a_missing_endpoint(nodes_edges):
    """A dangling edge would render as an arrow pointing at nothing."""
    nodes, edges = nodes_edges
    for cap in (1, 3, 7, 20):
        sg = view.by_layer(nodes, edges, "network", max_nodes=cap)
        for e in sg.edges:
            assert e["from_id"] in sg.nodes and e["to_id"] in sg.nodes


def test_neighbourhood_does_not_walk_through_the_workload_hub(nodes_edges):
    """PART_OF makes every workload member two hops from every other one.

    Traversing it puts the whole workload in a depth-2 view of any member and buries
    the actual topology — the same reason the cross-boundary counts exclude these edges.
    """
    nodes, edges = nodes_edges
    root = next(n["node_id"] for n in nodes if n.get("name") == "checkout-api-1")

    bounded = view.neighbourhood(nodes, edges, root, depth=2)
    traversed = view.neighbourhood(nodes, edges, root, depth=2, include_structural=True)

    assert any(e.get("structural") for e in bounded.edges), "membership should be visible"
    # The rule: a structural edge may be entered from the root, never left. So every
    # structural edge in the bounded view must touch the root.
    assert all(
        root in (e["from_id"], e["to_id"]) for e in bounded.edges if e.get("structural")
    ), "the hub was traversed through"
    # Traversing adds the hub's other spokes as edges. (Node counts can coincide on a
    # densely connected estate, so this asserts on edges, which cannot.)
    hub_edges = [e for e in traversed.edges if e.get("structural")]
    assert len(hub_edges) > 1
    assert any(root not in (e["from_id"], e["to_id"]) for e in hub_edges)


def test_a_workload_root_lists_its_members_as_leaves(nodes_edges):
    """A Workload has no non-structural edges, so excluding them outright would render
    it as a lone node. Entering from the hub must not expand each member's subtree."""
    nodes, edges = nodes_edges
    hub = next(n["node_id"] for n in nodes if n.get("kind") == "Workload")
    sg = view.neighbourhood(nodes, edges, hub, depth=2)

    assert len(sg.nodes) > 1, "a workload view must show its members"
    assert all(e.get("structural") for e in sg.edges), "members were expanded"
    members = {n["node_id"] for n in sg.nodes.values()} - {hub}
    assert all(
        any(m in (e["from_id"], e["to_id"]) for e in sg.edges) for m in members
    )


def test_structural_edges_claim_no_boundary_crossing(nodes_edges):
    """A Workload belongs to no account, so PART_OF "crosses" everything.

    Annotating that would report our own modelling as a cross-account dependency.
    """
    nodes, edges = nodes_edges
    part_of = next(e for e in edges if e["rel"] == "PART_OF")
    assert part_of["crosses_tenant"], "fixture no longer exercises this"
    assert view._markers(part_of) == ""


def test_tree_does_not_echo_the_edge_it_arrived_by(nodes_edges):
    """Adjacency is undirected, so a naive walk lists every relationship twice."""
    nodes, edges = nodes_edges
    root = next(n["node_id"] for n in nodes if n.get("name") == "checkout-api-1")
    sg = view.neighbourhood(nodes, edges, root, depth=2)
    text = view.render_tree(sg, root)

    # The role is reached by ASSUMES from the instance; its children must not list the
    # same ASSUMES edge pointing back.
    lines = text.splitlines()
    role_at = next(i for i, ln in enumerate(lines) if "checkout-task-role" in ln)
    child_block = lines[role_at + 1 : role_at + 3]
    assert not any("ASSUMES←" in ln and "checkout-api-1" in ln for ln in child_block)


def test_tree_marks_a_revisited_node_instead_of_looping(nodes_edges):
    """Real topology is cyclic; a tree renderer must say so rather than recurse."""
    nodes, edges = nodes_edges
    root = next(n["node_id"] for n in nodes if n.get("name") == "checkout-api-1")
    sg = view.neighbourhood(nodes, edges, root, depth=4)
    assert "(already shown)" in view.render_tree(sg, root)


def test_tree_marks_references_outside_the_scan(nodes_edges):
    nodes, edges = nodes_edges
    root = next(n["node_id"] for n in nodes if n.get("name") == "checkout-api-1")
    sg = view.neighbourhood(nodes, edges, root, depth=1)
    assert "(outside scan)" in view.render_tree(sg, root)


def test_text_render_marks_boundary_and_placeholder_nodes_distinctly(nodes_edges):
    nodes, edges = nodes_edges
    text = view.render_text(view.by_layer(nodes, edges, "security"))
    assert "~ = boundary node" in text
    assert "* = referenced but never collected" in text


def test_labels_keep_the_distinctive_tail_of_a_long_id():
    """ARNs share long prefixes; head-truncating makes two resources look identical."""
    a = view.label({"node_id": "arn:aws:ec2:eu-west-1:111122223333:volume/vol-aaaaaaaa"})
    b = view.label({"node_id": "arn:aws:ec2:eu-west-1:111122223333:volume/vol-bbbbbbbb"})
    assert a != b
    assert a.endswith("vol-aaaaaaaa")


def test_fit_keeps_the_tail_and_marks_the_cut():
    assert view.fit("short", 20) == "short"
    # The ellipsis is part of the budget, so the result is exactly `limit` long.
    assert view.fit("abcdefghij", 5) == "…ghij"


def test_fit_keeps_prefix_heavy_names_distinguishable():
    """A resource NAME can be prefix-heavy too, not just an id.

    Real example from a Control Tower org: every stack-generated resource shares the
    stack's name, so front-truncation renders a whole account's resources identically.
    """
    a = view.fit("aws-controltower-NotificationForwarder-Primary", 24)
    b = view.fit("aws-controltower-NotificationForwarder-Secondary", 24)
    assert a != b
    assert a.endswith("Primary") and b.endswith("Secondary")


@pytest.mark.parametrize("limit", [8, 16, 28, 44])
def test_fit_never_exceeds_its_budget(limit):
    """The label has to fit the box; an overrun spills outside it."""
    for text in ("x", "x" * limit, "x" * (limit * 3), "arn:aws:iam::111122223333:role/r"):
        assert len(view.fit(text, limit)) <= limit


def test_mermaid_ids_are_positional_not_derived_from_resource_ids(nodes_edges):
    """Mermaid chokes on the punctuation in an ARN, and sanitizing it collides."""
    nodes, edges = nodes_edges
    out = view.render_mermaid(view.by_layer(nodes, edges, "network"))
    assert "flowchart LR" in out
    assert "arn:" not in out.replace("%%", "")
    assert "::" not in out


def test_mermaid_escapes_label_syntax():
    escaped = view._escape('a"b[c]d|e')
    for ch in '"[]|':
        assert ch not in escaped


def test_mermaid_groups_by_account_and_dims_boundary_nodes(nodes_edges):
    nodes, edges = nodes_edges
    out = view.render_mermaid(view.by_layer(nodes, edges, "security"))
    assert "subgraph" in out
    assert "classDef boundary" in out


def test_schema_is_constant_size_regardless_of_estate_size(nodes_edges):
    """The view that stays readable at 100k nodes: bounded by kinds, not resources."""
    nodes, edges = nodes_edges
    triples = view.schema(nodes, edges)
    kinds = {k for a, _r, b, _n in triples for k in (a, b)}
    assert len(triples) <= len(kinds) ** 2
    assert sum(n for _a, _r, _b, n in triples) == len(
        [e for e in edges if e["from_id"] and e["to_id"]]
    )


def test_schema_min_count_hides_rare_patterns(nodes_edges):
    nodes, edges = nodes_edges
    assert len(view.schema(nodes, edges, min_count=3)) < len(view.schema(nodes, edges))


def test_empty_view_renders_a_sentence_not_a_crash():
    sg = view.Subgraph(title="nothing")
    assert "(nothing in this view)" in view.render_text(sg)
    assert "(no relationships" in view.render_schema([])


def test_neighbourhood_of_a_missing_node_is_reported_not_raised(nodes_edges):
    nodes, edges = nodes_edges
    sg = view.neighbourhood(nodes, edges, "does-not-exist")
    assert "not found" in sg.title
    assert not sg.nodes
