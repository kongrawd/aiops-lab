"""Layer 3 - workload grouping: the answer to "what is a workload?" as config.

Cross-account topology is easy to collect and meaningless without a grouping key.
"Which resources belong to the checkout system" has no cloud-native answer - every
organization encodes it differently: a tag, a CloudFormation stack, an AppRegistry
application, a Kubernetes namespace, a Crossplane composite label.

So the strategy is pluggable and the choice is configuration, not code. A ``Workload``
node is one of the few genuinely abstract nodes in the model (Cartography's
"canonical node" pattern rather than its "semantic label" pattern) because it must
merge members observed across many accounts and providers into a single entity.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from topo.graph import Graph
from topo.maps.loader import load_maps
from topo.model.canonical import Node, make_edge, make_node
from topo.model.identity import node_id

#: Tag keys tried in order by the default strategy. First non-empty wins.
DEFAULT_TAG_KEYS = ("workload", "Workload", "app", "App", "Application", "service")


class GroupingStrategy(Protocol):
    """Decides which workload, if any, a node belongs to."""

    name: str

    def workload_for(self, node: Node) -> str | None: ...


@dataclass(frozen=True, slots=True)
class TagStrategy:
    """Group by the first matching tag key. The common case in practice."""

    tag_keys: tuple[str, ...] = DEFAULT_TAG_KEYS
    name: str = "tag"

    def workload_for(self, node: Node) -> str | None:
        for key in self.tag_keys:
            val = node.tags.get(key)
            if val:
                return val.strip()
        return None


@dataclass(frozen=True, slots=True)
class PropStrategy:
    """Group by a top-level key in the raw provider payload.

    Covers CloudFormation stack name, AppRegistry application, K8s namespace and
    ``crossplane.io/composite`` without needing a bespoke strategy for each.
    """

    prop_key: str
    name: str = "prop"

    def workload_for(self, node: Node) -> str | None:
        val = node.props.get(self.prop_key)
        return str(val).strip() if val else None



def apply(graph: Graph, strategy: GroupingStrategy | None = None) -> int:
    """Mint ``Workload`` nodes and ``PART_OF`` edges in place. Returns count added.

    Workload nodes are provider-neutral by construction: ``provider="topo"`` and
    ``tenant_id="_workload"`` because a workload spanning three accounts in two
    clouds belongs to none of them. That is precisely what makes
    ``crosses_tenant`` / ``crosses_provider`` light up on its ``PART_OF`` edges and
    a workload's real blast radius become visible.
    """
    strategy = strategy or TagStrategy()
    maps = load_maps()
    created: dict[str, Node] = {}

    # Snapshot first: we mutate graph.nodes inside the loop.
    for node in list(graph.nodes.values()):
        if node.kind == "Workload":
            continue
        name = strategy.workload_for(node)
        if not name:
            continue

        wid = node_id("topo", "_workload", None, "Topo::Workload", name)
        if wid not in created:
            created[wid] = graph.add_node(
                make_node(
                    node_id=wid,
                    provider="topo",
                    tenant_id="_workload",
                    native_type="Topo::Workload",
                    kind="Workload",
                    region=None,
                    layers=maps.layers_for_kind("Workload"),
                    name=name,
                    props={"grouping_strategy": strategy.name},
                )
            )

        graph.add_edge(
            make_edge(
                from_node=node,
                to_node=created[wid],
                rel="PART_OF",
                native_rel=f"grouped_by:{strategy.name}",
                layers=maps.layers_for_rel("PART_OF"),
            )
        )

    return len(created)
