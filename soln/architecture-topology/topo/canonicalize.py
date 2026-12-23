"""Layer 2 - raw provider records -> canonical, provider-neutral nodes and edges.

Everything here is pure with respect to the cloud: it reads RawResource/RawEdge and
the mapping tables, and writes Node/Edge. No provider SDK, no network. That is what
makes the mapping tables cheap to iterate on - re-running canonicalization against
cached raw data takes seconds and needs no credentials.

Two problems get solved here, and they are the reason this layer exists at all:

**Reference resolution.** Providers describe relationships with partial pointers -
AWS Config hands you ``vpc-0abc`` with no account, no region, no ARN. Turning that
into a node id needs an index over every resource collected in the run, which only
this layer has.

**Dangling references.** A cross-account edge routinely points at a resource in an
account outside your scan. Dropping such an edge would silently truncate the graph
at exactly the boundary the whole project cares about, so instead we synthesize an
``observed_only`` placeholder node. The dependency stays visible; its opacity is
recorded rather than hidden.
"""

from __future__ import annotations

from dataclasses import dataclass

from topo.maps.loader import Maps, load_maps
from topo.model.canonical import Edge, Node, make_edge, make_node
from topo.model.identity import (
    Coverage,
    ResourceRef,
    SourceRef,
    native_key,
    node_id,
    normalize_region,
)
from topo.model.raw import RawEdge, RawResource, ScopeResult
from topo.model.taxonomy import UNKNOWN_KIND

#: Marks an alias key that matches more than one resource. Resolving through it
#: would fabricate an edge to an arbitrary one of them, so we refuse: better a
#: recorded dangling reference than a confident lie about topology.
_AMBIGUOUS = "\x00ambiguous"


class Resolver:
    """Maps a partial :class:`ResourceRef` onto a concrete ``node_id``.

    Built in a first pass over every collected resource, so that a reference given
    at any level of precision can still be matched. Widening is explicit and
    ambiguity is fatal to the match, never resolved by guessing.
    """

    def __init__(self) -> None:
        self._alias: dict[str, str] = {}

    def index(self, raw: RawResource, nid: str) -> None:
        """Register one resource under every key a reference might arrive as.

        Lossier keys are registered too, so an under-specified reference can still
        match. When two distinct resources collide on a lossy key that key is
        poisoned rather than resolved to whichever was seen first.
        """
        # Exact ARN / native id is unambiguous by construction.
        if raw.arn:
            self._alias[f"arn:{raw.arn}"] = nid

        # Progressively lossier keys so an under-specified ref can still land.
        keys = (
            native_key(raw.provider, raw.tenant_id, raw.region, raw.native_type, raw.native_id),
            native_key(raw.provider, raw.tenant_id, None, raw.native_type, raw.native_id),
            native_key(raw.provider, None, None, raw.native_type, raw.native_id),
            native_key(raw.provider, None, None, None, raw.native_id),
        )
        for i, key in enumerate(keys):
            existing = self._alias.get(key)
            if existing is None:
                self._alias[key] = nid
            elif existing != nid and i > 0:
                # Two different resources share this lossy key (e.g. a "default"
                # VPC id pattern in two accounts). Poison it rather than pick one.
                self._alias[key] = _AMBIGUOUS

    def resolve(self, ref: ResourceRef) -> str | None:
        """Best node id for ``ref``, or None when it cannot be resolved safely.

        None means the caller should create an ``observed_only`` placeholder. It is
        returned both when nothing matched and when the only matches were ambiguous:
        a recorded dangling reference beats a confident lie about topology.
        """
        if ref.arn:
            hit = self._alias.get(f"arn:{ref.arn}")
            if hit and hit != _AMBIGUOUS:
                return hit
        for key in ref.candidate_keys():
            hit = self._alias.get(key)
            if hit and hit != _AMBIGUOUS:
                return hit
        return None


@dataclass(slots=True)
class Canonical:
    """Output of canonicalization: nodes, edges, and what we could not map."""

    nodes: list[Node]
    edges: list[Edge]
    coverage: Coverage


def resource_node_id(raw: RawResource) -> str:
    """Canonical id for a collected resource."""
    return node_id(
        raw.provider, raw.tenant_id, raw.region, raw.native_type, raw.native_id, raw.arn
    )


def to_node(raw: RawResource, maps: Maps, coverage: Coverage) -> Node:
    """One RawResource -> one canonical Node.

    Normalization is additive: ``kind``/``status`` are the normalized view while
    ``native_type``/``native_status``/``props`` keep the provider's own truth. Both
    always survive, because an abstraction that discards data is a trap.
    """
    kind, facets, mapped = maps.kind_for(raw.provider, raw.native_type)
    if not mapped:
        coverage.note("unmapped_types", f"{raw.provider}:{raw.native_type}")

    status, status_mapped = maps.status_for(kind, raw.status)
    if not status_mapped:
        coverage.note("unmapped_status", f"{kind}:{raw.status}")

    return make_node(
        node_id=resource_node_id(raw),
        provider=raw.provider,
        tenant_id=raw.tenant_id,
        native_type=raw.native_type,
        kind=kind,
        region=raw.region,
        zone=raw.zone,
        facets=facets,
        layers=maps.layers_for_kind(kind, facets),
        name=raw.name,
        status=status,
        native_status=raw.status,
        created_at=raw.created_at,
        tags=dict(raw.tags),
        observed_only=False,
        props=dict(raw.payload),
        provenance=(raw.source,) if raw.source else (),
    )


def to_placeholder(ref: ResourceRef, maps: Maps, source: SourceRef | None) -> Node:
    """Synthesize a node for a reference we never actually collected.

    This is the normal representation of a cross-account or cross-provider
    dependency reaching outside the scanned estate. It is flagged
    ``observed_only=True`` so no consumer mistakes it for a first-hand observation.
    """
    native_type = ref.native_type or UNKNOWN_KIND
    kind, facets, _ = maps.kind_for(ref.provider, native_type)
    return make_node(
        node_id=node_id(
            ref.provider,
            ref.tenant_id or "unknown",
            ref.region,
            native_type,
            ref.native_id or "unknown",
            ref.arn,
        ),
        provider=ref.provider,
        tenant_id=ref.tenant_id or "unknown",
        native_type=native_type,
        kind=kind,
        region=ref.region,
        facets=facets,
        layers=maps.layers_for_kind(kind, facets),
        name=ref.native_id,
        observed_only=True,
        props={},
        provenance=(source,) if source else (),
    )


def to_edge(
    raw: RawEdge,
    nodes: dict[str, Node],
    resolver: Resolver,
    maps: Maps,
    coverage: Coverage,
) -> Edge | None:
    """One RawEdge -> one canonical Edge, creating placeholders as needed.

    Returns None only when both endpoints are unusable, which cannot happen for a
    well-formed adapter and is therefore recorded rather than tolerated silently.
    """
    rule, mapped = maps.rel_for(raw.provider, raw.native_rel)
    if not mapped:
        coverage.note("unmapped_rels", f"{raw.provider}:{raw.native_rel}")

    endpoints: list[Node] = []
    for ref in (raw.from_ref, raw.to_ref):
        nid = resolver.resolve(ref)
        if nid is not None and nid in nodes:
            endpoints.append(nodes[nid])
            continue
        # Unresolvable: keep the dependency, mark the far end opaque.
        ph = to_placeholder(ref, maps, raw.source)
        coverage.note(
            "dangling_refs",
            f"{ref.provider}:{ref.tenant_id or 'unknown'}:{ref.native_type or '?'}",
        )
        nodes.setdefault(ph.node_id, ph)
        endpoints.append(nodes[ph.node_id])

    if len(endpoints) != 2:
        return None

    src, dst = endpoints
    if src.node_id == dst.node_id:
        # A resource related to itself. Observed for real: CONFIG_ATTR_EDGES reads
        # `loadBalancerArn` out of a load balancer's own configuration, so the ARN it
        # finds is its own and the derived edge is a self-loop. "Routes to itself" is not
        # a fact about topology, and a self-loop inflates every degree count and every
        # reachability walk that uses one.
        coverage.note("self_edges", f"{raw.provider}:{raw.native_rel}")
        return None
    # `flip` means the provider states the relationship in the opposite direction
    # to our canonical vocabulary (Config: instance "contains" volume; we model
    # BlockStorage -ATTACHED_TO-> Compute).
    if rule.flip:
        src, dst = dst, src

    return make_edge(
        from_node=src,
        to_node=dst,
        rel=rule.rel,
        native_rel=raw.native_rel,
        layers=maps.layers_for_rel(rule.rel),
        direction_inferred=rule.inferred,
        symmetric=rule.symmetric,
        provenance=(raw.source,) if raw.source else (),
    )


def canonicalize(
    results: list[ScopeResult], maps: Maps | None = None, coverage: Coverage | None = None
) -> Canonical:
    """Two-pass canonicalization over every scope result.

    Pass 1 builds nodes and the alias index; pass 2 resolves edges against it. Two
    passes are required, not merely convenient: an edge may reference a resource
    collected in a different scope, so no single-pass order is correct.
    """
    maps = maps or load_maps()
    coverage = coverage or Coverage()

    for r in results:
        if not r.ok:
            coverage.failed_scopes[r.scope] = r.error or "unknown error"

    # ---- pass 1: nodes + alias index -------------------------------------
    nodes: dict[str, Node] = {}
    resolver = Resolver()
    for r in results:
        for raw in r.resources:
            n = to_node(raw, maps, coverage)
            resolver.index(raw, n.node_id)
            if n.node_id in nodes:
                nodes[n.node_id] = merge_nodes(nodes[n.node_id], n)
            else:
                nodes[n.node_id] = n

    # ---- pass 2: edges ---------------------------------------------------
    edges: dict[tuple[str, str, str], Edge] = {}
    for r in results:
        for raw_edge in r.edges:
            e = to_edge(raw_edge, nodes, resolver, maps, coverage)
            if e is None:
                continue
            key = (e.from_id, e.to_id, e.rel)
            if key in edges:
                edges[key] = merge_edges(edges[key], e)
            else:
                edges[key] = e

    return Canonical(nodes=list(nodes.values()), edges=list(edges.values()), coverage=coverage)


# ---------------------------------------------------------------------------
# Merge rules - the mechanism that manufactures cross-account links
# ---------------------------------------------------------------------------
# Two accounts describing the same shared resource produce the same node_id, so
# their observations merge into one node and the two accounts become connected
# through it. Merge must therefore be commutative and associative, or the graph
# would depend on the order accounts happened to be scanned. Proved by
# tests/unit/test_merge_properties.py.


def merge_nodes(a: Node, b: Node) -> Node:
    """Combine two observations of the same node.

    A first-hand observation always beats a placeholder; otherwise fields are
    filled in where missing and set-valued fields are unioned.
    """
    if a.observed_only and not b.observed_only:
        a, b = b, a  # prefer the real observation as the base

    return Node(
        node_id=a.node_id,
        provider=a.provider or b.provider,
        tenant_id=a.tenant_id if a.tenant_id != "unknown" else b.tenant_id,
        native_type=a.native_type if a.native_type != UNKNOWN_KIND else b.native_type,
        kind=a.kind if a.kind != UNKNOWN_KIND else b.kind,
        kinds=a.kinds if a.kind != UNKNOWN_KIND else b.kinds,
        facets=a.facets | b.facets,
        # Union, not "take the base's": a facet contributed by only one observation
        # can add a layer (internet_exposed -> security), and merging must not lose
        # the layer that facet earned.
        layers=a.layers | b.layers,
        region=a.region if a.region != "global" else b.region,
        zone=a.zone or b.zone,
        name=a.name or b.name,
        status=a.status or b.status,
        native_status=a.native_status or b.native_status,
        created_at=a.created_at or b.created_at,
        tags={**b.tags, **a.tags},
        observed_only=a.observed_only and b.observed_only,
        props={**b.props, **a.props},
        provenance=_dedupe(a.provenance + b.provenance),
    )


def merge_edges(a: Edge, b: Edge) -> Edge:
    """Combine two reports of the same relationship.

    The common case is a symmetric peering reported independently by both accounts;
    :func:`topo.model.taxonomy.orient` already gave them identical endpoints, so
    this just unions provenance and keeps the more confident direction claim.
    """
    return Edge(
        from_id=a.from_id,
        to_id=a.to_id,
        rel=a.rel,
        native_rel=a.native_rel or b.native_rel,
        layers=a.layers | b.layers,
        symmetric=a.symmetric or b.symmetric,
        # If either source stated a real direction, stop calling it inferred.
        direction_inferred=a.direction_inferred and b.direction_inferred,
        from_provider=a.from_provider,
        to_provider=a.to_provider,
        from_tenant=a.from_tenant,
        to_tenant=a.to_tenant,
        from_region=a.from_region,
        to_region=a.to_region,
        provenance=_dedupe(a.provenance + b.provenance),
    )


def _dedupe(refs: tuple[SourceRef, ...]) -> tuple[SourceRef, ...]:
    """Stable de-duplication ignoring collection timestamps.

    Timestamps differ between two observations of the same fact, so including them
    would make provenance grow without bound across refreshes and break merge
    idempotency.
    """
    seen: dict[tuple[str, str, str, str], SourceRef] = {}
    for r in refs:
        seen.setdefault((r.provider, r.adapter, r.api, r.run_id), r)
    return tuple(seen.values())


__all__ = [
    "Canonical",
    "Resolver",
    "canonicalize",
    "merge_edges",
    "merge_nodes",
    "normalize_region",
    "to_edge",
    "to_node",
    "to_placeholder",
]
