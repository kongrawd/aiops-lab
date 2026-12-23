"""Layer 0 - canonical shapes: the provider-neutral node and edge.

These are the only shapes Layers 3-5 (graph merge, store, queries) ever see. If a
provider concept cannot be expressed here, the abstraction is wrong and the fix
belongs in the mapping tables or this model - never in a downstream layer.

Three things are precomputed on these dataclasses rather than derived at query time,
and each buys a specific capability:

``crosses_tenant`` / ``crosses_region`` / ``crosses_provider``
    Cross-boundary discovery becomes a single-table scan with no joins.
``layers``
    The four views (architecture / network / application / security) become an
    indexed lookup instead of a rule engine re-deciding on every query.
``content_hash``
    Change detection. The hash covers the resource's STATE and deliberately excludes
    provenance and run ids, so re-scanning an unchanged estate produces identical
    hashes and an empty delta. Without that property, every sync would push the whole
    estate to the central sink and "sync on change" would be a lie.

PURE MODULE: no I/O.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from topo.model.identity import GLOBAL_REGION, SourceRef, normalize_region
from topo.model.taxonomy import ROOT_KIND, STRUCTURAL_RELS, ancestry, orient

#: Row columns excluded from the content hash.
#:
#: ``content_hash`` because it is the output. ``adapters`` because it is derived from
#: provenance, which carries a run id and a collection timestamp that differ on every
#: scan — including it would mark every row changed every run.
_UNHASHED_COLUMNS = frozenset({"content_hash", "adapters"})


def _hashable(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in _UNHASHED_COLUMNS}


def _hash(*parts: Any) -> str:
    """Stable short digest over a tuple of values.

    ``sort_keys`` and ``default=str`` matter: dict ordering and non-JSON values
    (datetimes in a provider payload) would otherwise make the hash depend on
    something other than the content, and every run would report spurious changes.
    """
    blob = json.dumps(parts, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class Node:
    """A resource, provider-neutral.

    ``native_type`` / ``native_status`` / ``props`` preserve the provider's own
    truth; ``kind`` / ``kinds`` / ``status`` / ``facets`` / ``layers`` are the
    normalized view layered on top. Both are always present - normalization never
    replaces the original.
    """

    node_id: str
    provider: str
    tenant_id: str
    native_type: str
    kind: str
    kinds: tuple[str, ...] = ()
    facets: frozenset[str] = frozenset()
    #: Layers this node is a PRIMARY citizen of, from ``maps/layers.yaml``. A layer
    #: view also pulls in nodes outside its layers as boundary endpoints, so this
    #: being narrow does not make the node invisible - see ``topo.view``.
    layers: frozenset[str] = frozenset()
    region: str = GLOBAL_REGION
    zone: str | None = None
    name: str | None = None
    status: str | None = None
    native_status: str | None = None
    created_at: str | None = None
    tags: dict[str, str] = field(default_factory=dict)
    #: True when this node was only ever *referenced* by an edge, never collected.
    #: The normal case for a cross-account dependency on an account outside the
    #: scan. Keeping it as a first-class node is what preserves the cross-account
    #: view; dropping it would silently truncate the graph at the org boundary.
    observed_only: bool = False
    props: dict[str, Any] = field(default_factory=dict)
    provenance: tuple[SourceRef, ...] = ()

    @property
    def content_hash(self) -> str:
        """Digest of everything we persist - the change-detection key.

        Derived from :meth:`as_row` rather than a hand-listed field set, so the hash
        covers the stored columns BY CONSTRUCTION. A hand-listed hash silently drifts
        from the row: it omits derived columns, so changing how one is computed leaves
        the stale value in the store with a hash that still matches. That is a real bug
        this design had — ``crosses_region`` kept its old value across a logic change
        because only its inputs were hashed.

        ``adapters`` is excluded because it is provenance-derived and carries a run id,
        which would mark every row changed on every scan and make the delta meaningless.
        """
        return _hash(_hashable(self._core_row()))

    def as_row(self) -> dict[str, Any]:
        """Flat row for the ``nodes`` table, hash included."""
        return {**self._core_row(), "content_hash": self.content_hash}

    def _core_row(self) -> dict[str, Any]:
        """Every stored column except the hash itself.

        Split out so :attr:`content_hash` and :meth:`as_row` share one definition
        without recursing through each other.
        """
        return {
            "node_id": self.node_id,
            "provider": self.provider,
            "tenant_id": self.tenant_id,
            "region": self.region,
            "zone": self.zone,
            "native_type": self.native_type,
            "kind": self.kind,
            "kinds": list(self.kinds),
            "facets": sorted(self.facets),
            "layers": sorted(self.layers),
            "name": self.name,
            "status": self.status,
            "native_status": self.native_status,
            "created_at": self.created_at,
            "observed_only": self.observed_only,
            "tags": self.tags,
            "props": self.props,
            "adapters": sorted({p.adapter for p in self.provenance}),
        }


@dataclass(frozen=True, slots=True)
class Edge:
    """A relationship, provider-neutral, with cross-boundary flags baked in."""

    from_id: str
    to_id: str
    rel: str
    native_rel: str | None = None
    #: Layers in which this relationship is meaningful, from ``maps/layers.yaml``.
    #: A layer view is driven by THESE (not by the endpoints' layers), which is what
    #: keeps a cross-layer edge such as ``Compute -ASSUMES-> Role`` visible in the
    #: security view instead of falling between the two.
    layers: frozenset[str] = frozenset()
    symmetric: bool = False
    #: True when the provider did not state a direction and we imposed one from the
    #: mapping table. Surfaced so a consumer can discount inferred orientation.
    direction_inferred: bool = False
    from_provider: str = ""
    to_provider: str = ""
    from_tenant: str = ""
    to_tenant: str = ""
    from_region: str = GLOBAL_REGION
    to_region: str = GLOBAL_REGION
    provenance: tuple[SourceRef, ...] = ()

    @property
    def edge_id(self) -> str:
        """Stable id derived from the edge's identity, so refreshes do not churn it."""
        return _hash(self.from_id, self.to_id, self.rel)[:24]

    @property
    def content_hash(self) -> str:
        """Digest of everything we persist. See :attr:`Node.content_hash`."""
        return _hash(_hashable(self._core_row()))

    @property
    def structural(self) -> bool:
        """True for grouping edges that terminate on a synthetic node.

        Consumers asking "what crosses an account boundary" must filter these out,
        so the flag ships as a column rather than living in each query's WHERE.
        """
        return self.rel in STRUCTURAL_RELS

    @property
    def crosses_tenant(self) -> bool:
        return self.from_tenant != self.to_tenant

    @property
    def crosses_region(self) -> bool:
        """True only when both ends are in DIFFERENT, genuinely regional places.

        An edge touching a global resource does not cross a region: a global resource
        (IAM role, CloudFront distribution, Route 53 zone) exists in every region, so
        there is no boundary to cross. Comparing ``global`` to a region name is
        technically a difference and practically noise — on a real Control Tower org it
        made 40 of 42 "cross-region" edges be compute assuming a global IAM role, which
        is the single most ordinary relationship in AWS.

        Same reasoning as :attr:`structural`: a dimension that a synthetic or
        omnipresent endpoint always trips reports our own modelling, not topology.
        """
        if GLOBAL_REGION in (self.from_region, self.to_region):
            return False
        return self.from_region != self.to_region

    @property
    def crosses_provider(self) -> bool:
        return self.from_provider != self.to_provider

    def as_row(self) -> dict[str, Any]:
        """Flat row for the ``edges`` table, hash included."""
        return {**self._core_row(), "content_hash": self.content_hash}

    def _core_row(self) -> dict[str, Any]:
        """Every stored column except the hash itself. See :meth:`Node._core_row`."""
        return {
            "edge_id": self.edge_id,
            "from_id": self.from_id,
            "to_id": self.to_id,
            "rel": self.rel,
            "native_rel": self.native_rel,
            "layers": sorted(self.layers),
            "symmetric": self.symmetric,
            "structural": self.structural,
            "direction_inferred": self.direction_inferred,
            "crosses_tenant": self.crosses_tenant,
            "crosses_region": self.crosses_region,
            "crosses_provider": self.crosses_provider,
            "from_provider": self.from_provider,
            "to_provider": self.to_provider,
            "from_tenant": self.from_tenant,
            "to_tenant": self.to_tenant,
            "from_region": self.from_region,
            "to_region": self.to_region,
            "adapters": sorted({p.adapter for p in self.provenance}),
        }


def make_node(
    *,
    node_id: str,
    provider: str,
    tenant_id: str,
    native_type: str,
    kind: str,
    region: str | None = None,
    **kw: Any,
) -> Node:
    """Construct a Node with ``kinds`` ancestry filled in automatically.

    Always use this rather than ``Node(...)`` directly: it guarantees the ancestry
    invariant (``kinds[0] == kind`` and ``ROOT_KIND in kinds``) that the queries
    depend on.
    """
    kinds = ancestry(kind)
    assert kinds[0] == kind and ROOT_KIND in kinds, f"bad ancestry for {kind}: {kinds}"
    return Node(
        node_id=node_id,
        provider=provider,
        tenant_id=tenant_id,
        native_type=native_type,
        kind=kind,
        kinds=kinds,
        region=normalize_region(region),
        **kw,
    )


def make_edge(
    *,
    from_node: Node,
    to_node: Node,
    rel: str,
    native_rel: str | None = None,
    layers: frozenset[str] = frozenset(),
    direction_inferred: bool = False,
    symmetric: bool = False,
    provenance: tuple[SourceRef, ...] = (),
) -> Edge:
    """Construct an Edge from its two endpoint nodes.

    Taking Nodes rather than ids is deliberate: it makes it impossible to emit an
    edge whose ``crosses_*`` flags disagree with its endpoints, and impossible to
    reference a node that was never created.
    """
    a, b = orient(from_node.node_id, to_node.node_id, rel)
    src, dst = (from_node, to_node) if a == from_node.node_id else (to_node, from_node)
    return Edge(
        from_id=a,
        to_id=b,
        rel=rel,
        native_rel=native_rel,
        layers=layers,
        symmetric=symmetric,
        direction_inferred=direction_inferred,
        from_provider=src.provider,
        to_provider=dst.provider,
        from_tenant=src.tenant_id,
        to_tenant=dst.tenant_id,
        from_region=src.region,
        to_region=dst.region,
        provenance=provenance,
    )
