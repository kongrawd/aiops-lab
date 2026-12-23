"""The contract every cloud adapter must satisfy.

Written against the Protocol rather than any one adapter, so a new cloud inherits the
whole suite by being added to :data:`ADAPTERS`. That is the mechanism behind the
"adding a cloud is cheap" claim — cheap means the tests already exist.

The AWS adapter is exercised here through a stubbed boto3 session, so this runs with
no credentials and no network.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from topo.model.identity import Scope, Tenant
from topo.model.raw import RawEdge, RawResource
from topo.providers.base import ResourceProvider, collect, new_run_id

# ---------------------------------------------------------------------------
# a fake boto3 session, so the AWS adapter is testable offline
# ---------------------------------------------------------------------------

_ITEM = {
    "accountId": "111111111111",
    "awsRegion": "eu-west-1",
    "resourceType": "AWS::EC2::Instance",
    "resourceId": "i-1",
    "resourceName": "web-1",
    "arn": "arn:aws:ec2:eu-west-1:111111111111:instance/i-1",
    "configurationItemStatus": "OK",
    "tags": {"app": "web"},
    "relationships": [
        {"relationshipName": "Is contained in Vpc", "resourceId": "vpc-1",
         "resourceType": "AWS::EC2::VPC"},
    ],
    "configuration": {"subnetId": "sn-1", "securityGroups": [{"groupId": "sg-1"}]},
}


class _Paginator:
    def __init__(self, pages: list[dict[str, Any]]) -> None:
        self._pages = pages

    def paginate(self, **_kw: Any):
        return iter(self._pages)


class _Client:
    def __init__(self, kind: str) -> None:
        self.kind = kind

    def get_paginator(self, name: str):
        if name in ("select_aggregate_resource_config", "select_resource_config"):
            return _Paginator([{"Results": [json.dumps(_ITEM)]}])
        if name == "list_accounts":
            return _Paginator(
                [{"Accounts": [
                    {"Id": "111111111111", "Name": "prod", "Status": "ACTIVE"},
                    {"Id": "222222222222", "Name": "closed", "Status": "SUSPENDED"},
                ]}]
            )
        raise AssertionError(f"unexpected paginator {name}")

    def get_caller_identity(self):
        return {"Account": "111111111111"}

    def list_parents(self, ChildId: str):  # noqa: N803 - boto3's own casing
        return {"Parents": [{"Id": "r-root", "Type": "ROOT"}]}


class _Session:
    def __init__(self, profile_name=None, region_name=None, **_kw: Any) -> None:
        self.region_name = region_name or "eu-west-1"

    def client(self, name: str):
        return _Client(name)


@pytest.fixture
def aws_adapter(monkeypatch):
    import types

    fake = types.ModuleType("boto3")
    fake.Session = _Session
    monkeypatch.setitem(__import__("sys").modules, "boto3", fake)

    from topo.providers.aws_config import AwsConfigProvider

    return AwsConfigProvider(run_id="test", aggregator="agg")


@pytest.fixture
def fixture_adapter():
    from topo.providers.fixture import FixtureProvider

    return FixtureProvider(run_id="test")


ADAPTERS = ("fixture_adapter", "aws_adapter")


@pytest.fixture(params=ADAPTERS)
def adapter(request):
    return request.getfixturevalue(request.param)


# ---------------------------------------------------------------------------
# the contract
# ---------------------------------------------------------------------------


def test_satisfies_the_protocol(adapter):
    assert isinstance(adapter, ResourceProvider)
    assert isinstance(adapter.provider, str) and adapter.provider
    assert isinstance(adapter.adapter, str) and adapter.adapter


def test_tenants_are_well_formed(adapter):
    tenants = list(adapter.tenants())
    assert tenants
    for t in tenants:
        assert isinstance(t, Tenant)
        assert t.tenant_id and isinstance(t.tenant_id, str)
        assert t.provider
        assert isinstance(t.parent_path, tuple)


def test_inactive_tenants_are_excluded(aws_adapter):
    """A closed account still appears in ListAccounts; scanning it wastes a scope."""
    assert [t.tenant_id for t in aws_adapter.tenants()] == ["111111111111"]


def test_scopes_are_well_formed(adapter):
    for tenant in adapter.tenants():
        for scope in adapter.scopes(tenant):
            assert isinstance(scope, Scope)
            assert scope.tenant_id == tenant.tenant_id
            assert str(scope).count("/") == 2, "scope must render as provider/tenant/region"


def test_resources_carry_enough_identity_to_be_placed(adapter):
    for tenant in adapter.tenants():
        for scope in adapter.scopes(tenant):
            for raw in adapter.resources(scope):
                assert isinstance(raw, RawResource)
                assert raw.provider and raw.tenant_id and raw.native_type and raw.native_id
                assert isinstance(raw.tags, dict)
                assert isinstance(raw.payload, dict)


def test_resources_carry_provenance(adapter):
    """Every collected fact must be traceable to the API call that produced it."""
    for tenant in adapter.tenants():
        for scope in adapter.scopes(tenant):
            for raw in adapter.resources(scope):
                assert raw.source is not None
                assert raw.source.run_id and raw.source.api
                assert raw.source.provider == adapter.provider


def test_the_payload_is_never_trimmed(adapter):
    """An abstraction that discards data is a trap. The raw record must survive."""
    for tenant in adapter.tenants():
        for scope in adapter.scopes(tenant):
            for raw in adapter.resources(scope):
                assert raw.payload, f"{raw.native_id} lost its payload"


def test_relations_use_refs_not_ids(adapter):
    """Providers under-specify their relationships, so an endpoint is a ref that
    Layer 2 resolves — an adapter emitting ids has guessed at identity."""
    for tenant in adapter.tenants():
        for scope in adapter.scopes(tenant):
            for raw in adapter.resources(scope):
                for edge in adapter.relations(raw):
                    assert isinstance(edge, RawEdge)
                    assert edge.from_ref.provider and edge.to_ref.provider
                    assert edge.native_rel
                    assert edge.to_ref.native_id or edge.to_ref.arn


def test_relations_are_deduplicated_per_resource(aws_adapter):
    """Config reports the same relationship twice for some types (once as a
    relationship, once derivable from a configuration attribute)."""
    scope = next(aws_adapter.scopes(next(aws_adapter.tenants())))
    raw = next(iter(aws_adapter.resources(scope)))
    edges = list(aws_adapter.relations(raw))
    keys = [(e.to_ref.native_type, e.to_ref.native_id, e.native_rel) for e in edges]
    assert len(keys) == len(set(keys))


def test_derives_edges_from_configuration_attributes(aws_adapter):
    """Config under-reports relationships, so the adapter recovers known attributes."""
    scope = next(aws_adapter.scopes(next(aws_adapter.tenants())))
    raw = next(iter(aws_adapter.resources(scope)))
    rels = {e.native_rel for e in aws_adapter.relations(raw)}
    assert "attr:subnetId" in rels
    assert "attr:securityGroup" in rels


def test_collect_is_deterministic(adapter):
    a = collect(adapter, "run1")
    b = collect(adapter, "run1")
    assert [r.scope for r in a] == [r.scope for r in b]
    assert [len(r.resources) for r in a] == [len(r.resources) for r in b]


def test_collect_reports_scopes_rather_than_raising(adapter):
    results = collect(adapter, new_run_id())
    assert results
    assert all(r.scope for r in results)


def test_one_failing_scope_does_not_cost_the_others(monkeypatch, fixture_adapter):
    """Per-scope error isolation is a contract, not a nicety: one account with a
    missing permission must never cost you the accounts that succeeded."""
    real = fixture_adapter.resources
    boom = "fixture/100000000001/eu-west-1"

    def flaky(scope):
        if str(scope) == boom:
            raise PermissionError("AccessDenied")
        return real(scope)

    monkeypatch.setattr(fixture_adapter, "resources", flaky)
    results = collect(fixture_adapter, "run1")

    failed = [r for r in results if not r.ok]
    assert len(failed) == 1 and failed[0].scope == boom
    assert "AccessDenied" in failed[0].error
    assert sum(len(r.resources) for r in results if r.ok) > 0


def test_a_failed_tenant_listing_is_a_reportable_outcome(monkeypatch, fixture_adapter):
    monkeypatch.setattr(
        fixture_adapter, "tenants", lambda: (_ for _ in ()).throw(PermissionError("denied"))
    )
    results = collect(fixture_adapter, "run1")
    assert len(results) == 1 and not results[0].ok
    assert "<tenants>" in results[0].scope


def test_a_bad_relations_payload_costs_one_resource_not_the_scope(
    monkeypatch, fixture_adapter
):
    monkeypatch.setattr(
        fixture_adapter, "relations", lambda r: (_ for _ in ()).throw(ValueError("bad shape"))
    )
    results = collect(fixture_adapter, "run1")
    assert any(r.resources for r in results), "resources were lost with the relations"


def test_the_fixture_adapter_spans_more_than_one_cloud(fixture_adapter):
    """The fixture exists to prove Layers 2-5 are provider-neutral. If it collapses
    to one provider, it stops proving anything."""
    providers = {
        raw.provider
        for tenant in fixture_adapter.tenants()
        for scope in fixture_adapter.scopes(tenant)
        for raw in fixture_adapter.resources(scope)
    }
    assert len(providers) >= 3, f"only {providers} — the multi-cloud claim is untested"
