"""Multi-hop traversal: paths must be dependency chains, not co-location.

The bug these exist for was found on a real estate: an NLB "traced back to" a Lambda
function three hops away, and every hop was a containment edge — the NLB is in a VPC, the
VPC contains a security group, the Lambda uses that security group. Nothing reaches
anything. A VPC with ~100 CONTAINS edges makes every resource in it two hops from every
other, which turned 4-hop reachability from 51 nodes into 159.
"""

from __future__ import annotations

import pytest

from topo import view
from topo.model.taxonomy import CONTAINER_KINDS, is_transitable


def build(nodes: list[tuple[str, str]], links: list[tuple[str, str, str]]):
    """(id, kind) nodes and (from, rel, to) edges, in row form."""
    ns = [{"node_id": i, "kind": k, "name": i, "layers": ["network"]} for i, k in nodes]
    es = [
        {
            "edge_id": f"e{n}", "from_id": a, "to_id": b, "rel": rel, "layers": ["network"],
            "structural": rel == "PART_OF", "symmetric": False,
            "crosses_tenant": False, "crosses_region": False, "crosses_provider": False,
        }
        for n, (a, rel, b) in enumerate(links)
    ]
    return ns, es


#: The shape of the real finding: two unrelated resources sharing a VPC.
CO_LOCATED = build(
    [("nlb", "LoadBalancer"), ("vpc", "Network"), ("sg", "Firewall"), ("fn", "ServerlessFunction")],
    [("vpc", "CONTAINS", "nlb"), ("vpc", "CONTAINS", "sg"), ("fn", "PROTECTED_BY", "sg")],
)


# ---------------------------------------------------------------------------
# the rule
# ---------------------------------------------------------------------------


def test_container_kinds_are_not_transitable():
    for kind in CONTAINER_KINDS:
        assert not is_transitable(kind)
    for kind in ("ComputeInstance", "ServerlessFunction", "Firewall", "Database"):
        assert is_transitable(kind)


def test_co_located_resources_are_not_reported_as_a_path():
    """THE regression. An NLB and a Lambda sharing a VPC are not connected."""
    nodes, edges = CO_LOCATED
    assert view.paths(nodes, edges, "nlb", "fn") == []


def test_co_location_is_findable_when_explicitly_asked_for():
    """The looser question is legitimate — it just has to be asked for."""
    nodes, edges = CO_LOCATED
    found = view.paths(nodes, edges, "nlb", "fn", through_containers=True)
    assert found and len(found[0]) == 3
    assert [h.edge["rel"] for h in found[0]] == ["CONTAINS", "CONTAINS", "PROTECTED_BY"]


def test_a_real_chain_is_found_even_though_it_is_longer():
    """Not transiting containers must not break genuine multi-hop dependency chains."""
    nodes, edges = build(
        [("alb", "LoadBalancer"), ("ec2", "ComputeInstance"), ("role", "PermissionRole"),
         ("key", "EncryptionKey"), ("vpc", "Network")],
        [("alb", "ROUTES_TO", "ec2"), ("ec2", "ASSUMES", "role"),
         ("role", "ENCRYPTED_BY", "key"), ("vpc", "CONTAINS", "alb")],
    )
    found = view.paths(nodes, edges, "alb", "key")
    assert found, "a genuine 3-hop chain was lost"
    assert len(found[0]) == 3
    assert [h.edge["rel"] for h in found[0]] == ["ROUTES_TO", "ASSUMES", "ENCRYPTED_BY"]


def test_a_container_may_still_be_a_path_ENDPOINT():
    """You must be able to ask "what reaches this VPC" — only transit is barred."""
    nodes, edges = CO_LOCATED
    assert view.paths(nodes, edges, "nlb", "vpc")
    assert view.paths(nodes, edges, "vpc", "sg")


def test_neighbourhood_does_not_expand_through_a_container():
    nodes, edges = CO_LOCATED
    sg = view.neighbourhood(nodes, edges, "nlb", depth=3)
    assert "vpc" in sg.nodes, "the container itself is a neighbour"
    assert "fn" not in sg.nodes, "expanded through the container"


def test_neighbourhood_of_a_container_still_shows_its_contents():
    """The root is always expandable, or `show <vpc>` would render an empty box."""
    nodes, edges = CO_LOCATED
    sg = view.neighbourhood(nodes, edges, "vpc", depth=1)
    assert {"nlb", "sg"} <= set(sg.nodes)


# ---------------------------------------------------------------------------
# reliability of the search itself
# ---------------------------------------------------------------------------


def test_paths_are_returned_shortest_first():
    nodes, edges = build(
        [("a", "ComputeInstance"), ("b", "ComputeInstance"), ("c", "ComputeInstance"),
         ("d", "ComputeInstance")],
        [("a", "INVOKES", "d"), ("a", "INVOKES", "b"), ("b", "INVOKES", "c"),
         ("c", "INVOKES", "d")],
    )
    found = view.paths(nodes, edges, "a", "d", limit=5)
    assert [len(p) for p in found] == sorted(len(p) for p in found)
    assert len(found[0]) == 1


def test_a_cycle_terminates():
    """Real topology is cyclic; an unbounded walk would never return."""
    nodes, edges = build(
        [(f"n{i}", "ComputeInstance") for i in range(6)],
        [(f"n{i}", "INVOKES", f"n{(i + 1) % 6}") for i in range(6)],
    )
    found = view.paths(nodes, edges, "n0", "n3", max_hops=10)
    assert found and len(found[0]) == 3


def test_no_path_revisits_a_node():
    nodes, edges = build(
        [(f"n{i}", "ComputeInstance") for i in range(5)],
        [("n0", "INVOKES", "n1"), ("n1", "INVOKES", "n2"), ("n2", "INVOKES", "n1"),
         ("n2", "INVOKES", "n3"), ("n3", "INVOKES", "n4")],
    )
    for path in view.paths(nodes, edges, "n0", "n4"):
        visited = [path[0].from_node["node_id"]] + [h.to_node["node_id"] for h in path]
        assert len(visited) == len(set(visited)), f"revisited a node: {visited}"


def test_distinct_paths_are_found_not_just_the_first():
    """A single shared visited set finds one path then claims the others do not exist."""
    nodes, edges = build(
        [("s", "ComputeInstance"), ("m1", "ComputeInstance"), ("m2", "ComputeInstance"),
         ("t", "Database")],
        [("s", "INVOKES", "m1"), ("m1", "READS_FROM", "t"),
         ("s", "INVOKES", "m2"), ("m2", "READS_FROM", "t")],
    )
    found = view.paths(nodes, edges, "s", "t", limit=5)
    assert len(found) == 2
    middles = {p[0].to_node["node_id"] for p in found}
    assert middles == {"m1", "m2"}


def test_max_hops_is_honoured():
    nodes, edges = build(
        [(f"n{i}", "ComputeInstance") for i in range(6)],
        [(f"n{i}", "INVOKES", f"n{i + 1}") for i in range(5)],
    )
    assert view.paths(nodes, edges, "n0", "n5", max_hops=4) == []
    assert view.paths(nodes, edges, "n0", "n5", max_hops=5)


def test_limit_is_honoured():
    nodes, edges = build(
        [("s", "ComputeInstance"), ("t", "Database")]
        + [(f"m{i}", "ComputeInstance") for i in range(8)],
        [(x, "INVOKES", y) for i in range(8) for x, y in (("s", f"m{i}"), (f"m{i}", "t"))],
    )
    assert len(view.paths(nodes, edges, "s", "t", limit=3)) == 3


def test_self_loops_are_ignored_by_traversal():
    nodes, edges = build(
        [("a", "LoadBalancer"), ("b", "ComputeInstance")],
        [("a", "ROUTES_TO", "a"), ("a", "ROUTES_TO", "b")],
    )
    found = view.paths(nodes, edges, "a", "b")
    assert len(found) == 1 and len(found[0]) == 1


def test_structural_edges_are_not_used_as_a_shortcut():
    """PART_OF terminates on a Workload that belongs to nothing; routing through it
    connects every member to every other."""
    nodes, edges = build(
        [("a", "ComputeInstance"), ("b", "Database"), ("w", "Workload")],
        [("a", "PART_OF", "w"), ("b", "PART_OF", "w")],
    )
    assert view.paths(nodes, edges, "a", "b") == []


def test_direction_of_each_hop_is_recorded():
    """A path that turns around mid-way is a weaker claim and must say so."""
    nodes, edges = build(
        [("a", "ComputeInstance"), ("b", "Database"), ("c", "ComputeInstance")],
        [("a", "READS_FROM", "b"), ("c", "READS_FROM", "b")],
    )
    path = view.paths(nodes, edges, "a", "c")[0]
    assert [h.forward for h in path] == [True, False]
    assert "against its direction" in view.render_paths([path], nodes[0], nodes[2])


def test_a_missing_endpoint_returns_no_paths_rather_than_raising():
    nodes, edges = CO_LOCATED
    assert view.paths(nodes, edges, "nlb", "nope") == []
    assert view.paths(nodes, edges, "nope", "nlb") == []


def test_layer_filter_restricts_the_hops_considered():
    nodes, edges = build(
        [("a", "ComputeInstance"), ("b", "Database")], [("a", "READS_FROM", "b")]
    )
    for e in edges:
        e["layers"] = ["application"]
    assert view.paths(nodes, edges, "a", "b", layer="application")
    assert view.paths(nodes, edges, "a", "b", layer="security") == []


def test_render_explains_an_empty_result_rather_than_printing_nothing():
    """"No path" is a real answer here, and needs saying — otherwise it reads as a bug."""
    nodes, _e = CO_LOCATED
    out = view.render_paths([], nodes[0], nodes[3])
    assert "no path found" in out
    assert "--through-containers" in out


@pytest.mark.parametrize("hops", [1, 2, 3, 4, 5])
def test_a_chain_of_any_length_is_traversed(hops):
    nodes, edges = build(
        [(f"n{i}", "ComputeInstance") for i in range(hops + 1)],
        [(f"n{i}", "INVOKES", f"n{i + 1}") for i in range(hops)],
    )
    found = view.paths(nodes, edges, "n0", f"n{hops}", max_hops=hops)
    assert found and len(found[0]) == hops


def test_search_is_bounded_on_a_dense_graph():
    """A complete graph has factorially many paths; the search must still return."""
    import time

    n = 40
    nodes, edges = build(
        [(f"n{i}", "ComputeInstance") for i in range(n)],
        [(f"n{a}", "INVOKES", f"n{b}") for a in range(n) for b in range(n) if a != b],
    )
    start = time.perf_counter()
    found = view.paths(nodes, edges, "n0", f"n{n - 1}", max_hops=4, limit=5)
    assert len(found) == 5
    assert time.perf_counter() - start < 2.0
