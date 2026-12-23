"""Layer 1 - the fixture adapter: a synthetic multi-cloud estate, no credentials.

This exists for three reasons, in order of importance:

1. **It proves the abstraction.** The fixture emits resources under two different
   ``cloud.provider`` values using real Azure ARM type names alongside synthetic
   ones. If Layers 2-5 need a single edit to handle the second provider, the
   abstraction has leaked and we find out here instead of in Phase 4.
2. **It makes the pipeline testable offline.** Golden tests, property tests and the
   whole CLI run with no AWS account, no Config recorder, no network.
3. **It pins the awkward cases.** See ``fixture_data.yaml`` - every hard case
   (dangling cross-account ref, symmetric peering from both sides, unmapped type,
   region=global) is present deliberately rather than hoped for.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from typing import Any

import yaml

from topo.model.identity import ResourceRef, Scope, Tenant
from topo.model.raw import RawEdge, RawResource
from topo.providers.base import source_for

_DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixture_data.yaml")


def _ref(d: dict[str, Any]) -> ResourceRef:
    return ResourceRef(
        provider=d["provider"],
        tenant_id=d.get("tenant_id"),
        region=d.get("region"),
        native_type=d.get("native_type"),
        native_id=d.get("native_id"),
        arn=d.get("arn"),
    )


class FixtureProvider:
    """Replays ``fixture_data.yaml`` through the ResourceProvider contract."""

    adapter = "fixture"

    def __init__(self, run_id: str, path: str | None = None, provider: str = "fixture") -> None:
        self.run_id = run_id
        #: The adapter's nominal provider. The dataset itself carries a provider per
        #: resource, which is how one fixture run yields a multi-cloud graph.
        self.provider = provider
        with open(path or _DATA, encoding="utf-8") as fh:
            self._data: dict[str, Any] = yaml.safe_load(fh) or {}

    # -- ResourceProvider ---------------------------------------------------

    def tenants(self) -> Iterable[Tenant]:
        for t in self._data.get("tenants", []):
            yield Tenant(
                provider=t["provider"],
                tenant_id=str(t["tenant_id"]),
                name=t.get("name"),
                parent_path=tuple(t.get("parent_path") or ()),
                status=t.get("status", "ACTIVE"),
            )

    def scopes(self, tenant: Tenant) -> Iterable[Scope]:
        for t in self._data.get("tenants", []):
            if str(t["tenant_id"]) != tenant.tenant_id:
                continue
            regions = t.get("regions") or [None]
            for region in regions:
                yield Scope(tenant=tenant, region=region)

    def resources(self, scope: Scope) -> Iterable[RawResource]:
        src = source_for(self, "fixture:resources", self.run_id, str(scope))
        for r in self._data.get("resources", []):
            if r["provider"] != scope.provider:
                continue
            if str(r["tenant_id"]) != scope.tenant_id:
                continue
            if r.get("region") != scope.region:
                continue
            yield RawResource(
                provider=r["provider"],
                tenant_id=str(r["tenant_id"]),
                native_type=r["native_type"],
                native_id=r["native_id"],
                region=r.get("region"),
                zone=r.get("zone"),
                arn=r.get("arn"),
                name=r.get("name"),
                status=r.get("status"),
                created_at=r.get("created_at"),
                tags=dict(r.get("tags") or {}),
                payload=dict(r.get("payload") or {"_fixture": True}),
                source=src,
            )

    def relations(self, resource: RawResource) -> Iterable[RawEdge]:
        """Edges whose ``from`` endpoint is this resource.

        Keying off the source resource (rather than dumping all edges once) mirrors
        how real adapters work - AWS Config hands you ``relationships[]`` attached
        to a configuration item - and it means a malformed edge can only cost you
        one resource, not the scope.
        """
        src = source_for(self, "fixture:relations", self.run_id, resource.native_id)
        for e in self._data.get("edges", []):
            frm = e["from"]
            if (
                frm["provider"] != resource.provider
                or str(frm.get("tenant_id")) != resource.tenant_id
                or frm.get("region") != resource.region
                or frm.get("native_id") != resource.native_id
            ):
                continue
            yield RawEdge(
                provider=e["provider"],
                from_ref=_ref(frm),
                to_ref=_ref(e["to"]),
                native_rel=e["native_rel"],
                payload=dict(e.get("payload") or {}),
                source=src,
            )
