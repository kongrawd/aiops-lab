"""The offline pipeline: raw provider output -> a complete, queryable graph.

Everything from here to the store runs without credentials, so iterating on the
mapping tables means re-running ``topo build`` against cached raw data — seconds,
offline. Only :mod:`topo.providers` touches a cloud.

The scan/build split is the load-bearing decision. Raw output is written once and
treated as immutable provenance, so a mapping tweak costs a rebuild rather than a full
cloud re-scan. Fusing collection and transformation (as most inventory tools do) makes
every mapping fix a fresh sweep of every account.
"""

from __future__ import annotations

import json
import os
from typing import Any

from topo import jsonl
from topo.canonicalize import canonicalize
from topo.graph import Graph
from topo.maps.loader import load_maps
from topo.model.canonical import make_node
from topo.model.identity import Tenant, node_id
from topo.model.raw import RawEdge, RawResource, ScopeResult
from topo.workload import GroupingStrategy, TagStrategy, apply

#: Native type for the synthetic node representing a tenant. Prefixed ``Topo::``
#: so it is obvious in the tables that no cloud reported it.
TENANT_NATIVE_TYPE = "Topo::Tenant"


# ---------------------------------------------------------------------------
# raw layer persistence
# ---------------------------------------------------------------------------


def scope_path(root: str, scope: str) -> str:
    """``provider/tenant/region`` -> hive-style partition dir.

    Hive layout rather than a flat filename so the raw tier is readable directly by
    DuckDB/Athena with partition pruning, and so a per-account re-scan overwrites
    exactly its own partition.
    """
    parts = scope.split("/")
    while len(parts) < 3:
        parts.append("unknown")
    return os.path.join(root, f"provider={parts[0]}", f"tenant={parts[1]}", f"region={parts[2]}")


def write_raw(root: str, results: list[ScopeResult], tenants: list[Tenant], run_id: str) -> None:
    for r in results:
        d = scope_path(root, r.scope)
        os.makedirs(d, exist_ok=True)
        jsonl.write(os.path.join(d, "resources.jsonl"), [x.as_dict() for x in r.resources])
        jsonl.write(os.path.join(d, "edges.jsonl"), [x.as_dict() for x in r.edges])
        with open(os.path.join(d, "_scope.json"), "w", encoding="utf-8") as fh:
            json.dump({"scope": r.scope, "error": r.error, "run_id": run_id}, fh, indent=2)

    jsonl.write(
        os.path.join(root, "_tenants.jsonl"),
        [
            {
                "provider": t.provider,
                "tenant_id": t.tenant_id,
                "name": t.name,
                "parent_path": list(t.parent_path),
                "status": t.status,
            }
            for t in tenants
        ],
    )
    with open(os.path.join(root, "_manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(
            {
                "run_id": run_id,
                "scopes": [r.scope for r in results],
                "failed_scopes": [r.scope for r in results if not r.ok],
                "resources": sum(len(r.resources) for r in results),
                "edges": sum(len(r.edges) for r in results),
            },
            fh,
            indent=2,
        )


def read_raw(root: str) -> tuple[list[ScopeResult], list[Tenant]]:
    """Replay the raw tier. Deterministic order, independent of filesystem walk."""
    results: list[ScopeResult] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        if "_scope.json" not in filenames:
            continue
        with open(os.path.join(dirpath, "_scope.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
        results.append(
            ScopeResult(
                scope=meta["scope"],
                error=meta.get("error"),
                resources=[
                    RawResource.from_dict(d)
                    for d in jsonl.read(os.path.join(dirpath, "resources.jsonl"))
                ],
                edges=[
                    RawEdge.from_dict(d) for d in jsonl.read(os.path.join(dirpath, "edges.jsonl"))
                ],
            )
        )
    tenants = [
        Tenant(
            provider=d["provider"],
            tenant_id=d["tenant_id"],
            name=d.get("name"),
            parent_path=tuple(d.get("parent_path") or ()),
            status=d.get("status", "ACTIVE"),
        )
        for d in jsonl.read(os.path.join(root, "_tenants.jsonl"))
    ]
    results.sort(key=lambda r: r.scope)
    return results, tenants


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------


def add_tenant_nodes(graph: Graph, tenants: list[Tenant]) -> int:
    """Add one node per enumerated tenant, carrying its organizational path.

    Resources already have a ``tenant_id`` column, so these nodes are not needed to
    know which account owns what. They exist to make the ORG HIERARCHY queryable:
    without them, "does this dependency leave its OU?" is a question a human answers
    by recognising account numbers.

    Only tenants we actually enumerated get a node. A tenant discovered solely
    through a dangling reference has a genuinely unknown org path, and inventing one
    would be worse than leaving the cross-org query blind to it — that gap surfaces
    in ``topo query dangling`` instead.
    """
    maps = load_maps()
    for tenant in tenants:
        graph.add_node(
            make_node(
                node_id=node_id(
                    tenant.provider, tenant.tenant_id, None, TENANT_NATIVE_TYPE, tenant.tenant_id
                ),
                provider=tenant.provider,
                tenant_id=tenant.tenant_id,
                native_type=TENANT_NATIVE_TYPE,
                kind="Tenant",
                region=None,
                layers=maps.layers_for_kind("Tenant"),
                name=tenant.name,
                native_status=tenant.status,
                props={"org_path": list(tenant.parent_path), "org_root": tenant.org_root},
            )
        )
    return len(tenants)


def build_graph(
    results: list[ScopeResult],
    tenants: list[Tenant] | None = None,
    grouping: GroupingStrategy | None = None,
) -> Graph:
    """Canonicalize, attach the org hierarchy, and group into workloads.

    ``grouping=None`` skips workload grouping entirely; pass a strategy to enable it.
    The default used by the CLI is :class:`~topo.workload.TagStrategy`.
    """
    graph = Graph.from_canonical(canonicalize(results))
    add_tenant_nodes(graph, tenants or [])
    if grouping is not None:
        apply(graph, grouping)
    return graph


def resolve_grouping(name: str, keys: str | None = None) -> GroupingStrategy | None:
    """Turn config/CLI grouping options into a strategy. ``"none"`` disables grouping.

    Kept here rather than in the CLI so the set of supported strategies has one
    definition that tests can enumerate.
    """
    from topo.workload import PropStrategy

    if name == "none":
        return None
    if name == "tag":
        if keys:
            return TagStrategy(tag_keys=tuple(k.strip() for k in keys.split(",") if k.strip()))
        return TagStrategy()
    if name == "prop":
        return PropStrategy(prop_key=keys or "StackName")
    raise ValueError(f"unknown grouping strategy '{name}' (choose: tag, prop, none)")


def manifest(root: str) -> dict[str, Any]:
    """The last scan's manifest, or an empty one when nothing has been scanned."""
    path = os.path.join(root, "_manifest.json")
    if not os.path.exists(path):
        return {"run_id": None, "scopes": [], "failed_scopes": []}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)
