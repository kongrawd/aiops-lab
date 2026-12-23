"""Layer 0 - identity primitives.

Vocabulary follows the OpenTelemetry ``cloud.*`` resource semantic conventions so
that a node's identity reconciles with telemetry emitted by the same workload:

    provider   -> cloud.provider        (aws | azure | gcp | ...)
    tenant_id  -> cloud.account.id      (AWS account | Azure subscription | GCP project)
    region     -> cloud.region
    zone       -> cloud.availability_zone
    node_id    -> cloud.resource_id     (ARN | Azure FQRI | GCP full resource name)

PURE MODULE: no I/O, no boto3, no provider SDKs. Enforced by
``tests/unit/test_import_boundary.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: Canonical stand-in for "this resource is not regional" (IAM roles, S3 buckets,
#: Azure subscription-level objects). Never use None or "" in an id: an empty
#: segment makes two different resources collide.
GLOBAL_REGION = "global"

#: Well-known OTel cloud.provider values we care about. Not an enum - a custom
#: provider is explicitly allowed by the OTel spec, and rejecting one here would
#: make the model less abstract than the standard it borrows from.
KNOWN_PROVIDERS = frozenset({"aws", "azure", "gcp", "oracle_cloud", "ibm_cloud", "fixture"})


def normalize_region(region: str | None) -> str:
    """Map a possibly-absent region to its canonical form."""
    if region is None:
        return GLOBAL_REGION
    region = region.strip()
    return region or GLOBAL_REGION


@dataclass(frozen=True, slots=True)
class Tenant:
    """A billing/isolation boundary: AWS account, Azure subscription, GCP project.

    ``parent_path`` is the ancestry inside the provider's organization hierarchy,
    outermost first - AWS OU path, Azure management-group chain, GCP folder chain.
    It is what makes "cross-org" a queryable dimension rather than a flat list of
    account ids.
    """

    provider: str
    tenant_id: str
    name: str | None = None
    parent_path: tuple[str, ...] = ()
    status: str = "ACTIVE"

    @property
    def org_root(self) -> str | None:
        """Outermost ancestor - the organization/tenant root, when known."""
        return self.parent_path[0] if self.parent_path else None


@dataclass(frozen=True, slots=True)
class Scope:
    """The unit of collection work: one tenant in one region.

    ``region=None`` means a global/partition-scoped sweep (IAM, S3 listing, ...).
    """

    tenant: Tenant
    region: str | None = None

    @property
    def provider(self) -> str:
        return self.tenant.provider

    @property
    def tenant_id(self) -> str:
        return self.tenant.tenant_id

    def __str__(self) -> str:
        return f"{self.provider}/{self.tenant_id}/{normalize_region(self.region)}"


def node_id(
    provider: str,
    tenant_id: str,
    region: str | None,
    native_type: str,
    native_id: str,
    arn: str | None = None,
) -> str:
    """THE canonical node identity function - single source of truth.

    Prefers the provider's own globally-unique resource id (OTel
    ``cloud.resource_id``: an ARN on AWS, a Fully Qualified Resource ID on Azure, a
    full resource name on GCP) because that is the value every other system - IaC,
    tags, traces, cost reports - already uses to name this resource.

    Falls back to a synthetic URN when no such id exists. The URN is deterministic
    and total: the same inputs always yield the same id, so two independent
    observations of one resource merge instead of duplicating.

    Note the asymmetry this creates: a resource observed WITH an arn and the same
    resource observed WITHOUT one produce different ids. That is resolved by
    :class:`~topo.model.raw.ResourceRef` resolution against an alias index, not
    here - this function stays pure and stateless on purpose.
    """
    if arn:
        arn = arn.strip()
        if arn:
            return arn
    return (
        f"urn:topo:{provider}:{tenant_id}:{normalize_region(region)}"
        f":{native_type}:{native_id}"
    )


def native_key(
    provider: str,
    tenant_id: str | None,
    region: str | None,
    native_type: str | None,
    native_id: str | None,
) -> str:
    """Alias key for resolving a partial reference to a node.

    Providers routinely describe a relationship using only a bare native id - AWS
    Config hands you ``vpc-0abc`` with no account, no region, no ARN. This key is
    the lookup handle for that: it is intentionally lossy and tolerates None so a
    reference can be matched at whatever precision the provider gave us.
    """
    return "|".join(
        [
            provider,
            tenant_id or "*",
            normalize_region(region),
            native_type or "*",
            native_id or "*",
        ]
    )


@dataclass(frozen=True, slots=True)
class SourceRef:
    """Provenance for a single collected fact.

    Carried through to canonical nodes/edges so any row in the output tables can be
    traced back to the API call that produced it - and so a real observation can
    out-rank a placeholder during merge.
    """

    provider: str
    adapter: str
    api: str
    run_id: str
    collected_at: str  # ISO-8601 UTC; str keeps the model trivially serializable
    scope: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        return {
            "provider": self.provider,
            "adapter": self.adapter,
            "api": self.api,
            "run_id": self.run_id,
            "collected_at": self.collected_at,
            "scope": self.scope,
        }


@dataclass(frozen=True, slots=True)
class ResourceRef:
    """A possibly-partial pointer at a resource, as found inside a relationship.

    Every field except ``provider`` is optional because providers under-specify
    their own relationships. Resolution to a concrete node id happens in
    :class:`topo.canonicalize.Resolver`.
    """

    provider: str
    tenant_id: str | None = None
    region: str | None = None
    native_type: str | None = None
    native_id: str | None = None
    arn: str | None = None

    def candidate_keys(self) -> tuple[str, ...]:
        """Alias keys to try, most specific first.

        Widening order matters: a same-tenant/same-region match must win over a
        cross-tenant guess, otherwise a shared resource name (``default`` VPC,
        ``AWSServiceRoleFor*``) would fabricate bogus cross-account edges.
        """
        keys = []
        if self.native_id:
            keys.append(
                native_key(
                    self.provider, self.tenant_id, self.region, self.native_type, self.native_id
                )
            )
            # Drop region, then tenant, then type - each step is a deliberate
            # widening of the search, never an implicit one.
            keys.append(
                native_key(self.provider, self.tenant_id, None, self.native_type, self.native_id)
            )
            keys.append(native_key(self.provider, None, None, self.native_type, self.native_id))
            keys.append(native_key(self.provider, None, None, None, self.native_id))
        return tuple(dict.fromkeys(keys))  # dedupe, preserve order


@dataclass(frozen=True, slots=True)
class Coverage:
    """What the pipeline could NOT map, counted rather than swallowed.

    An abstraction that silently drops what it does not understand reports false
    completeness. Every unmapped type, unmapped relationship and unresolved
    reference lands here and is surfaced by ``topo coverage``.
    """

    unmapped_types: dict[str, int] = field(default_factory=dict)
    unmapped_rels: dict[str, int] = field(default_factory=dict)
    unmapped_status: dict[str, int] = field(default_factory=dict)
    dangling_refs: dict[str, int] = field(default_factory=dict)
    #: Relationships a resource declared to ITSELF, dropped rather than stored. Counted
    #: because a provider emitting them is a mapping signal, not an error.
    self_edges: dict[str, int] = field(default_factory=dict)
    failed_scopes: dict[str, str] = field(default_factory=dict)

    def note(self, bucket: str, key: str) -> None:
        """Increment a counter. ``bucket`` names one of this class's dict fields."""
        d: dict[str, int] = getattr(self, bucket)
        d[key] = d.get(key, 0) + 1

    def as_dict(self) -> dict[str, object]:
        return {
            "unmapped_types": dict(sorted(self.unmapped_types.items(), key=_by_count)),
            "unmapped_rels": dict(sorted(self.unmapped_rels.items(), key=_by_count)),
            "unmapped_status": dict(sorted(self.unmapped_status.items(), key=_by_count)),
            "dangling_refs": dict(sorted(self.dangling_refs.items(), key=_by_count)),
            "self_edges": dict(sorted(self.self_edges.items(), key=_by_count)),
            "failed_scopes": dict(self.failed_scopes),
            "totals": {
                "unmapped_types": len(self.unmapped_types),
                "unmapped_rels": len(self.unmapped_rels),
                "unmapped_status": len(self.unmapped_status),
                "dangling_refs": sum(self.dangling_refs.values()),
                "self_edges": sum(self.self_edges.values()),
                "failed_scopes": len(self.failed_scopes),
            },
        }

    def is_clean(self) -> bool:
        return not (
            self.unmapped_types or self.unmapped_rels or self.dangling_refs or self.failed_scopes
        )


def _by_count(item: tuple[str, int]) -> tuple[int, str]:
    return (-item[1], item[0])
