"""The whole pipeline on the fixture estate, and the CLI stage contracts.

The fixture deliberately contains every awkward case (a peering reported from both
sides, a reference into an unscanned account, an unmapped type, a region-less resource,
cross-cloud edges, a cross-LAYER edge), so a passing suite demonstrates behaviour
rather than merely the absence of crashes.
"""

from __future__ import annotations

import json

import pytest

from tests.conftest import build_from
from topo import jsonl, pipeline
from topo.canonicalize import canonicalize
from topo.model.taxonomy import LAYERS

# ---------------------------------------------------------------------------
# the awkward cases, one test each
# ---------------------------------------------------------------------------


def test_a_peering_reported_from_both_sides_becomes_one_edge(graph):
    peerings = [e for e in graph.edges.values() if e.rel == "PEERED_WITH"]
    assert len(peerings) == 1, "symmetric dedupe failed"
    e = peerings[0]
    assert e.from_id < e.to_id, "symmetric endpoints must be canonically ordered"
    assert e.symmetric and e.crosses_tenant


def test_a_reference_into_an_unscanned_account_becomes_a_flagged_placeholder(graph):
    """Dropping it would silently truncate the graph at exactly the boundary this
    project exists to see across."""
    ghosts = [n for n in graph.nodes.values() if n.observed_only]
    assert len(ghosts) == 1
    ghost = ghosts[0]
    assert ghost.tenant_id == "999999999999"
    assert any(e.to_id == ghost.node_id for e in graph.edges.values())


def test_an_unmapped_type_is_loud_not_lost(graph):
    unknown = [n for n in graph.nodes.values() if n.kind == "Unknown" and not n.observed_only]
    assert len(unknown) == 1
    assert graph.coverage.unmapped_types, "the gap must be counted, not just tolerated"
    # Still queryable at the native level, and still in a layer.
    assert unknown[0].native_type == "Fixture::Weird::Thing"
    assert unknown[0].layers


def test_an_unmapped_relationship_still_produces_an_edge(graph):
    """The EXISTENCE of a dependency is the valuable part; only its label is uncertain."""
    assert any(e.native_rel == "does-something-weird" for e in graph.edges.values())
    assert graph.coverage.unmapped_rels


def test_an_unmapped_status_becomes_null_never_a_guess(graph):
    weird = next(n for n in graph.nodes.values() if n.native_status == "humming")
    assert weird.status is None
    assert weird.native_status == "humming", "the provider's own truth must survive"


def test_a_region_less_resource_lands_in_global_not_empty(graph):
    role = next(n for n in graph.nodes.values() if n.name == "checkout-task-role")
    assert role.region == "global"


def test_normalization_is_additive_never_destructive(graph):
    vm = next(n for n in graph.nodes.values() if n.name == "report-vm")
    assert (vm.kind, vm.status) == ("ComputeInstance", "RUNNING")
    assert (vm.native_type, vm.native_status) == ("Microsoft.Compute/virtualMachines", "Succeeded")


def test_an_azure_fqri_and_a_gcp_resource_name_become_the_node_id(graph):
    """OTel cloud.resource_id: the value every other system already uses."""
    assert any(n.node_id.startswith("/subscriptions/") for n in graph.nodes.values())
    assert any(n.node_id.startswith("//compute.googleapis.com/") for n in graph.nodes.values())


# ---------------------------------------------------------------------------
# the objective: cross-boundary discovery
# ---------------------------------------------------------------------------


def test_the_estate_spans_three_clouds(graph):
    providers = {n.provider for n in graph.nodes.values() if n.provider != "topo"}
    assert providers == {"fixture", "azure", "gcp"}


@pytest.mark.parametrize("flag", ["crosses_tenant", "crosses_region", "crosses_provider"])
def test_every_boundary_dimension_is_exercised(graph, flag):
    real = [e for e in graph.edges.values() if not e.structural]
    assert any(getattr(e, flag) for e in real), f"no edge exercises {flag}"


def test_cross_boundary_counts_exclude_our_own_grouping(graph):
    """A Workload belongs to no account, so counting PART_OF would inflate every
    number with artefacts of our own modelling."""
    stats = graph.stats()
    naive = sum(1 for e in graph.edges.values() if e.crosses_tenant)
    assert stats["cross_tenant_edges"] < naive
    assert stats["cross_tenant_edges"] == sum(
        1 for e in graph.edges.values() if e.crosses_tenant and not e.structural
    )


def test_a_shared_resource_connects_the_accounts_that_use_it(graph):
    """No explicit "link accounts" step exists: identical node_ids merge and the
    accounts become connected through the shared node."""
    bucket = next(n for n in graph.nodes.values() if n.name == "checkout-logs")
    readers = {
        e.from_tenant
        for e in graph.edges.values()
        if e.to_id == bucket.node_id and e.rel == "READS_FROM"
    }
    assert len(readers) >= 3, f"expected fan-in from several accounts, got {readers}"


def test_workloads_span_accounts(graph):
    workloads = {n.name for n in graph.nodes.values() if n.kind == "Workload"}
    assert {"checkout", "analytics", "reporting"} <= workloads


# ---------------------------------------------------------------------------
# layers, end to end
# ---------------------------------------------------------------------------


def test_every_node_and_edge_lands_in_at_least_one_layer(graph):
    """A row in no layer is invisible in every view — worse than being wrong."""
    for n in graph.nodes.values():
        assert n.layers, f"{n.node_id} is in no layer"
    for e in graph.edges.values():
        assert e.layers, f"{e.rel} edge is in no layer"


def test_all_four_layers_are_populated(graph):
    census = graph.layer_census()
    assert set(census) == set(LAYERS)
    for layer, counts in census.items():
        assert counts["nodes"] and counts["edges"], f"{layer} is empty"


def test_layer_assignment_is_stable_across_rebuilds(fixture_yaml, tmp_path):
    a, _r, _t, _ = build_from(fixture_yaml, tmp_path, "a")
    b, _r2, _t2, _ = build_from(fixture_yaml, tmp_path, "b")
    assert {n.node_id: sorted(n.layers) for n in a.nodes.values()} == {
        n.node_id: sorted(n.layers) for n in b.nodes.values()
    }


# ---------------------------------------------------------------------------
# determinism, which everything downstream relies on
# ---------------------------------------------------------------------------


def test_output_is_byte_identical_across_runs(fixture_yaml, tmp_path):
    """Content hashing, the empty delta, and diffable exports all rest on this."""
    a, _r, _t, _ = build_from(fixture_yaml, tmp_path, "a")
    b, _r2, _t2, _ = build_from(fixture_yaml, tmp_path, "b")
    assert json.dumps(a.node_rows(), sort_keys=True, default=str) == json.dumps(
        b.node_rows(), sort_keys=True, default=str
    )
    assert json.dumps(a.edge_rows(), sort_keys=True, default=str) == json.dumps(
        b.edge_rows(), sort_keys=True, default=str
    )


def test_canonicalization_does_not_depend_on_scope_order(fixture_yaml, tmp_path):
    """An edge may reference a resource collected in a different scope, so a
    single-pass order-dependent implementation would produce a different graph."""
    _g, results, _t, _ = build_from(fixture_yaml, tmp_path, "x")
    forward = canonicalize(list(results))
    backward = canonicalize(list(reversed(results)))
    assert {n.node_id for n in forward.nodes} == {n.node_id for n in backward.nodes}
    assert {(e.from_id, e.to_id, e.rel) for e in forward.edges} == {
        (e.from_id, e.to_id, e.rel) for e in backward.edges
    }


def test_the_raw_tier_round_trips_losslessly(fixture_yaml, tmp_path):
    """`build` replays raw output, so a serialization gap silently thins the graph."""
    g1, results, tenants, rid = build_from(fixture_yaml, tmp_path, "run1")
    raw = tmp_path / "raw"
    pipeline.write_raw(str(raw), results, tenants, rid)

    replayed, replayed_tenants = pipeline.read_raw(str(raw))
    g2 = pipeline.build_graph(replayed, replayed_tenants, _tag_strategy())

    assert len(g2.nodes) == len(g1.nodes)
    assert len(g2.edges) == len(g1.edges)
    assert g2.node_rows() == g1.node_rows()


def test_the_raw_tier_is_partitioned_for_partial_rescan(fixture_yaml, tmp_path):
    """Hive layout so a per-account re-scan overwrites exactly its own partition."""
    _g, results, tenants, rid = build_from(fixture_yaml, tmp_path, "run1")
    raw = tmp_path / "raw"
    pipeline.write_raw(str(raw), results, tenants, rid)
    dirs = {p.name for p in raw.rglob("*") if p.is_dir()}
    assert any(d.startswith("provider=") for d in dirs)
    assert any(d.startswith("tenant=") for d in dirs)
    assert any(d.startswith("region=") for d in dirs)


def test_jsonl_is_stable_and_absence_is_not_an_error(tmp_path):
    path = str(tmp_path / "x.jsonl")
    rows = [{"b": 2, "a": 1}, {"a": 3, "b": 4}]
    jsonl.write(path, rows)
    first = open(path, encoding="utf-8").read()
    jsonl.write(path, rows)
    assert open(path, encoding="utf-8").read() == first
    assert jsonl.read(path) == rows
    assert jsonl.read(str(tmp_path / "missing.jsonl")) == []


def _tag_strategy():
    from topo.workload import TagStrategy

    return TagStrategy()
