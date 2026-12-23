"""Layer 1 - the provider adapter contract.

An adapter is the ONLY per-cloud code in the system. It answers four questions and
nothing else:

    tenants()   what isolation boundaries exist?      (accounts | subscriptions | projects)
    scopes()    what units of work per tenant?        (tenant x region)
    resources() what is in this scope?                -> RawResource
    relations() what does this resource point at?     -> RawEdge

It must not classify, normalize, or decide anything. That is Layer 2's job, and
keeping the line clean is what lets a new cloud be added without editing the
canonicalizer, the sinks, or the queries.

Adapters are also forbidden from raising out of ``collect``: a scope that fails is
recorded and the run continues. One account with a missing permission must never
cost you the accounts that succeeded.
"""

from __future__ import annotations

import datetime as dt
import time
import uuid
from collections.abc import Callable, Iterable
from typing import Protocol, TypeVar, runtime_checkable

from topo.model.identity import Scope, SourceRef, Tenant
from topo.model.raw import RawEdge, RawResource, ScopeResult

T = TypeVar("T")

#: Substrings that identify a retryable cloud API failure. Matched on the exception's
#: text rather than its type so this works across SDKs without importing any of them —
#: the collector must stay usable with no provider SDK installed.
RETRYABLE = (
    "Throttling",
    "TooManyRequests",
    "RequestLimitExceeded",
    "ProvisionedThroughputExceeded",
    "SlowDown",
    "ServiceUnavailable",
    "InternalError",
    "InternalServerError",
    "RequestTimeout",
    "ConnectionError",
    "EndpointConnectionError",
    "429",
    "503",
)


def new_run_id() -> str:
    return uuid.uuid4().hex[:12]


def utc_now() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


def is_retryable(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}"
    return any(marker in text for marker in RETRYABLE)


def with_retry(fn: Callable[[], T], *, attempts: int = 4, base_delay: float = 0.5) -> T:
    """Run ``fn``, retrying throttles and transient server errors with backoff.

    Only transient failures retry. AccessDenied and ValidationException will not fix
    themselves, and retrying them turns a clear error message into a slow one — so
    they propagate immediately and land in the scope's error field.

    A full org sweep issues thousands of calls, and Config throttles well before the
    end of a large organization; without this, a run against a real org fails
    part-way and reports the accounts it never reached as empty.
    """
    last: BaseException | None = None
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 - classified immediately below
            if not is_retryable(e):
                raise
            last = e
            if attempt < attempts - 1:
                time.sleep(base_delay * (2**attempt))
    assert last is not None
    raise last


@runtime_checkable
class ResourceProvider(Protocol):
    """What every cloud adapter implements. Verified by tests/conformance."""

    provider: str
    adapter: str

    def tenants(self) -> Iterable[Tenant]: ...

    def scopes(self, tenant: Tenant) -> Iterable[Scope]: ...

    def resources(self, scope: Scope) -> Iterable[RawResource]: ...

    def relations(self, resource: RawResource) -> Iterable[RawEdge]: ...


def source_for(provider: ResourceProvider, api: str, run_id: str, scope: str | None) -> SourceRef:
    return SourceRef(
        provider=provider.provider,
        adapter=provider.adapter,
        api=api,
        run_id=run_id,
        collected_at=utc_now(),
        scope=scope,
    )


def collect(provider: ResourceProvider, run_id: str) -> list[ScopeResult]:
    """Drive an adapter over every scope, isolating failures per scope.

    Returns one :class:`ScopeResult` per scope attempted - including the ones that
    blew up, each carrying its error. Nothing is raised, nothing is lost.
    """
    results: list[ScopeResult] = []

    try:
        tenants = with_retry(lambda: list(provider.tenants()))
    except Exception as e:  # noqa: BLE001 - a failed org listing is a reportable outcome
        return [
            ScopeResult(
                scope=f"{provider.provider}/<tenants>",
                error=f"{type(e).__name__}: {e}",
            )
        ]

    for tenant in tenants:
        try:
            scopes = with_retry(lambda t=tenant: list(provider.scopes(t)))
        except Exception as e:  # noqa: BLE001
            results.append(
                ScopeResult(
                    scope=f"{provider.provider}/{tenant.tenant_id}/<scopes>",
                    error=f"{type(e).__name__}: {e}",
                )
            )
            continue

        for scope in scopes:
            res = ScopeResult(scope=str(scope))
            try:
                # Resource enumeration is a generator that pages internally, so the
                # retry wraps the whole drain rather than each page: a throttle
                # mid-pagination restarts the scope, which is correct because a
                # half-drained page cursor cannot be resumed.
                for raw in with_retry(lambda s=scope: list(provider.resources(s))):
                    res.resources.append(raw)
                    # Relationship extraction is per-resource and best-effort: one
                    # resource with an odd payload must not lose the whole scope.
                    try:
                        res.edges.extend(provider.relations(raw))
                    except Exception as e:  # noqa: BLE001
                        res.error = f"relations({raw.native_id}): {type(e).__name__}: {e}"
            except Exception as e:  # noqa: BLE001
                res.error = f"{type(e).__name__}: {e}"
            results.append(res)

    return results
