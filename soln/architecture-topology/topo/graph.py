"""Layer 3 - the graph container: idempotent merge plus census.

Thin by design. All judgement already happened in Layer 2; this layer's only job is
to hold nodes and edges under a merge that is commutative and associative, so the
output never depends on the order accounts happened to be scanned.

That merge is also the mechanism that manufactures cross-account topology: two
accounts describing the same shared KMS key produce the same ``node_id``, so their
observations collapse into one node and the two accounts become connected through
it. No explicit "link accounts" step exists, or is needed.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

from topo.canonicalize import Canonical, merge_edges, merge_nodes
from topo.model.canonical import Edge, Node
from topo.model.identity import Coverage
from topo.model.taxonomy import LAYERS, SYNTHETIC_PROVIDERS


@dataclass(slots=True)
class Graph:
    """Nodes and edges keyed for idempotent merge, plus the run's coverage report.

    Edges are keyed by ``(from_id, to_id, rel)`` rather than by ``edge_id`` so that
    two reports of the same relationship collide and merge instead of duplicating.
    """

    nodes: dict[str, Node] = field(default_factory=dict)
    edges: dict[tuple[str, str, str], Edge] = field(default_factory=dict)
    coverage: Coverage = field(default_factory=Coverage)

    # -- construction -------------------------------------------------------

    def add_node(self, n: Node) -> Node:
        """Insert or merge, returning the node now in the graph (not necessarily ``n``)."""
        cur = self.nodes.get(n.node_id)
        self.nodes[n.node_id] = merge_nodes(cur, n) if cur else n
        return self.nodes[n.node_id]

    def add_edge(self, e: Edge) -> Edge:
        """Insert or merge, returning the edge now in the graph (not necessarily ``e``)."""
        key = (e.from_id, e.to_id, e.rel)
        cur = self.edges.get(key)
        self.edges[key] = merge_edges(cur, e) if cur else e
        return self.edges[key]

    @staticmethod
    def from_canonical(c: Canonical) -> Graph:
        """Load canonicalization output, carrying its coverage report along."""
        g = Graph(coverage=c.coverage)
        for n in c.nodes:
            g.add_node(n)
        for e in c.edges:
            g.add_edge(e)
        return g

    # -- output -------------------------------------------------------------

    def node_rows(self) -> list[dict]:
        """Table rows in id order, so an unchanged estate produces identical output."""
        return [self.nodes[k].as_row() for k in sorted(self.nodes)]

    def edge_rows(self) -> list[dict]:
        """Table rows in key order, so an unchanged estate produces identical output."""
        return [self.edges[k].as_row() for k in sorted(self.edges)]

    # -- census -------------------------------------------------------------

    def stats(self) -> dict[str, object]:
        """Census of the graph, including the numbers that answer the objective.

        The cross-boundary counts deliberately exclude structural edges and
        synthetic nodes. A ``PART_OF`` edge always "crosses" an account boundary
        because a Workload belongs to no account -- counting it would report our own
        modelling as if it were a discovered cross-account dependency. Reporting a
        real number matters more here than reporting a big one.
        """
        nodes = list(self.nodes.values())
        edges = list(self.edges.values())
        real_nodes = [n for n in nodes if n.provider not in SYNTHETIC_PROVIDERS]
        dependency_edges = [e for e in edges if not e.structural]

        by_kind = _tally(n.kind for n in nodes)
        by_provider = _tally(n.provider for n in real_nodes)
        by_rel = _tally(e.rel for e in edges)

        # A node with no relationships is inventory, not topology. Counting them is a
        # completeness signal: a high share means the provider reported resources but
        # not how they connect, so the graph is thinner than its node count suggests.
        connected = {e.from_id for e in edges} | {e.to_id for e in edges}
        isolated = [n for n in nodes if n.node_id not in connected]

        return {
            "nodes": len(nodes),
            "edges": len(edges),
            "synthetic_nodes": len(nodes) - len(real_nodes),
            "structural_edges": len(edges) - len(dependency_edges),
            "dependency_edges": len(dependency_edges),
            "observed_only_nodes": sum(1 for n in nodes if n.observed_only),
            "isolated_nodes": len(isolated),
            "isolated_by_kind": _tally(n.kind for n in isolated),
            "providers": len(by_provider),
            "tenants": len({n.tenant_id for n in real_nodes}),
            "regions": len({n.region for n in real_nodes}),
            "cross_tenant_edges": sum(1 for e in dependency_edges if e.crosses_tenant),
            "cross_region_edges": sum(1 for e in dependency_edges if e.crosses_region),
            "cross_provider_edges": sum(1 for e in dependency_edges if e.crosses_provider),
            "inferred_direction_edges": sum(1 for e in dependency_edges if e.direction_inferred),
            "by_kind": by_kind,
            "by_rel": by_rel,
            "by_provider": dict(sorted(by_provider.items())),
            "by_layer": self.layer_census(),
        }

    def layer_census(self) -> dict[str, dict[str, int]]:
        """Per-layer node/edge counts, in declared layer order.

        Counts are of PRIMARY citizens only - the boundary nodes a view pulls in are
        not counted here, because they belong to another layer and counting them
        would make the four numbers sum to more than the graph in a way nobody can
        reconcile.
        """
        nodes = list(self.nodes.values())
        edges = list(self.edges.values())
        return {
            layer: {
                "nodes": sum(1 for n in nodes if layer in n.layers),
                "edges": sum(1 for e in edges if layer in e.layers),
            }
            for layer in LAYERS
        }


def _tally(values: Iterable[str]) -> dict[str, int]:
    """Frequency count ordered by descending count, then name for stable output."""
    counts = Counter(values)
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
