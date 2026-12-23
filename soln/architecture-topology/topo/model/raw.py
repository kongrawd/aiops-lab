"""Layer 0 - raw shapes: what a provider adapter emits.

Deliberately dumb. An adapter's only job is to hand back what the provider said,
tagged with enough identity to place it, plus the verbatim payload. All judgement -
what kind is this, what does this relationship mean, is it cross-account - happens
in Layer 2. That split is what lets a new cloud be added without touching the
canonicalizer.

``payload`` is never trimmed. An abstraction that discards data is a trap; an
abstraction that adds a normalized view *alongside* the raw record is safe.

PURE MODULE: no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from topo.model.identity import ResourceRef, SourceRef


@dataclass(frozen=True, slots=True)
class RawResource:
    """One resource exactly as a provider described it."""

    provider: str
    tenant_id: str
    native_type: str
    native_id: str
    region: str | None = None
    zone: str | None = None
    arn: str | None = None
    name: str | None = None
    status: str | None = None
    created_at: str | None = None  # ISO-8601
    tags: dict[str, str] = field(default_factory=dict)
    payload: dict[str, Any] = field(default_factory=dict)
    source: SourceRef | None = None

    def self_ref(self) -> ResourceRef:
        return ResourceRef(
            provider=self.provider,
            tenant_id=self.tenant_id,
            region=self.region,
            native_type=self.native_type,
            native_id=self.native_id,
            arn=self.arn,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "tenant_id": self.tenant_id,
            "native_type": self.native_type,
            "native_id": self.native_id,
            "region": self.region,
            "zone": self.zone,
            "arn": self.arn,
            "name": self.name,
            "status": self.status,
            "created_at": self.created_at,
            "tags": self.tags,
            "payload": self.payload,
            "source": self.source.as_dict() if self.source else None,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> RawResource:
        src = d.get("source")
        return RawResource(
            provider=d["provider"],
            tenant_id=d["tenant_id"],
            native_type=d["native_type"],
            native_id=d["native_id"],
            region=d.get("region"),
            zone=d.get("zone"),
            arn=d.get("arn"),
            name=d.get("name"),
            status=d.get("status"),
            created_at=d.get("created_at"),
            tags=dict(d.get("tags") or {}),
            payload=dict(d.get("payload") or {}),
            source=SourceRef(**src) if src else None,
        )


@dataclass(frozen=True, slots=True)
class RawEdge:
    """One relationship exactly as a provider described it.

    Both endpoints are :class:`ResourceRef` rather than ids, because providers
    under-specify: AWS Config reports ``"Is associated with Vpc"`` -> ``vpc-0abc``
    with no account and no region. Turning that into a node id needs the full
    resource index, which only Layer 2 has.
    """

    provider: str
    from_ref: ResourceRef
    to_ref: ResourceRef
    native_rel: str
    payload: dict[str, Any] = field(default_factory=dict)
    source: SourceRef | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "from_ref": _ref_dict(self.from_ref),
            "to_ref": _ref_dict(self.to_ref),
            "native_rel": self.native_rel,
            "payload": self.payload,
            "source": self.source.as_dict() if self.source else None,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> RawEdge:
        src = d.get("source")
        return RawEdge(
            provider=d["provider"],
            from_ref=ResourceRef(**d["from_ref"]),
            to_ref=ResourceRef(**d["to_ref"]),
            native_rel=d["native_rel"],
            payload=dict(d.get("payload") or {}),
            source=SourceRef(**src) if src else None,
        )


def _ref_dict(r: ResourceRef) -> dict[str, Any]:
    return {
        "provider": r.provider,
        "tenant_id": r.tenant_id,
        "region": r.region,
        "native_type": r.native_type,
        "native_id": r.native_id,
        "arn": r.arn,
    }


@dataclass(slots=True)
class ScopeResult:
    """Everything one adapter produced for one scope, plus how it went.

    Per-scope error isolation is a contract, not a nicety: one account with a
    missing permission must never cost you the accounts that succeeded. A failure
    is recorded here and surfaced in coverage, and collection continues.
    """

    scope: str
    resources: list[RawResource] = field(default_factory=list)
    edges: list[RawEdge] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None
