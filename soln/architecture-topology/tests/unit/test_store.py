"""The store: change detection and the delete sweep.

These are the two places where a bug loses real data rather than producing an ugly
diagram, so they get adversarial tests: a partial scan must not delete the accounts it
did not look at, and a failed scope must not be read as "the resources are gone".
"""

from __future__ import annotations

import sqlite3

import pytest

from tests.conftest import apply_to, build_from, without
from topo.model.raw import ScopeResult
from topo.store import open_store

# ---------------------------------------------------------------------------
# change detection
# ---------------------------------------------------------------------------


def test_first_build_is_all_additions(store, graph, fixture_yaml, tmp_path):
    _g, results, tenants, rid = build_from(fixture_yaml, tmp_path, "run1")
    delta = apply_to(store, _g, results, tenants, rid)
    assert delta.added == len(_g.node_rows()) + len(_g.edge_rows())
    assert delta.changed == 0 and delta.removed == 0


def test_rebuilding_an_unchanged_estate_yields_an_empty_delta(store, fixture_yaml, tmp_path):
    """The property the whole sync design rests on.

    If a re-scan of an unchanged estate reported changes, every sync would push the
    entire graph and "send only what changed" would be false.
    """
    g1, r1, t1, _ = build_from(fixture_yaml, tmp_path, "run1")
    apply_to(store, g1, r1, t1, "run1")
    g2, r2, t2, _ = build_from(fixture_yaml, tmp_path, "run2")
    delta = apply_to(store, g2, r2, t2, "run2")

    assert delta.empty, f"spurious delta: +{delta.added} ~{delta.changed} -{delta.removed}"
    assert delta.unchanged_nodes == len(g2.node_rows())
    assert delta.unchanged_edges == len(g2.edge_rows())


def test_unchanged_rows_are_not_requeued_for_the_sink(store, fixture_yaml, tmp_path):
    g1, r1, t1, _ = build_from(fixture_yaml, tmp_path, "run1")
    apply_to(store, g1, r1, t1, "run1")
    store.clear_pending(store.pending(), "run1", "test")
    assert store.pending_count() == 0

    g2, r2, t2, _ = build_from(fixture_yaml, tmp_path, "run2")
    apply_to(store, g2, r2, t2, "run2")
    assert store.pending_count() == 0, "an unchanged estate must queue nothing"


def test_a_changed_property_is_a_change_not_a_re_add(store, fixture_yaml, tmp_path):
    g1, r1, t1, _ = build_from(fixture_yaml, tmp_path, "run1")
    apply_to(store, g1, r1, t1, "run1")

    edited = {**fixture_yaml, "resources": [dict(r) for r in fixture_yaml["resources"]]}
    target = next(r for r in edited["resources"] if r["native_id"] == "i-fx1")
    target["tags"] = {**target["tags"], "owner": "payments-team"}

    g2, r2, t2, _ = build_from(edited, tmp_path, "run2")
    delta = apply_to(store, g2, r2, t2, "run2")
    assert delta.added == 0 and delta.removed == 0
    assert delta.changed == 1, "exactly the retagged node should change"


def test_first_seen_survives_a_change(store, fixture_yaml, tmp_path):
    """History is the reason to keep a store at all; a change must not reset it."""
    g1, r1, t1, _ = build_from(fixture_yaml, tmp_path, "run1")
    apply_to(store, g1, r1, t1, "run1")

    edited = {**fixture_yaml, "resources": [dict(r) for r in fixture_yaml["resources"]]}
    next(r for r in edited["resources"] if r["native_id"] == "i-fx1")["status"] = "stopped"
    g2, r2, t2, _ = build_from(edited, tmp_path, "run2")
    apply_to(store, g2, r2, t2, "run2")

    row = store.con.execute(
        "SELECT first_seen_run, changed_run, last_seen_run FROM nodes WHERE name='checkout-api-1'"
    ).fetchone()
    assert row["first_seen_run"] == "run1"
    assert row["changed_run"] == "run2"
    assert row["last_seen_run"] == "run2"


# ---------------------------------------------------------------------------
# the delete sweep
# ---------------------------------------------------------------------------


def test_a_deleted_unreferenced_resource_is_swept(store, fixture_yaml, tmp_path):
    g1, r1, t1, _ = build_from(fixture_yaml, tmp_path, "run1")
    apply_to(store, g1, r1, t1, "run1")

    trimmed = without(fixture_yaml, "dns-checkout")
    g2, r2, t2, _ = build_from(trimmed, tmp_path, "run2")
    delta = apply_to(store, g2, r2, t2, "run2")

    assert len(delta.removed_nodes) == 1
    assert "dns-checkout" in delta.removed_nodes[0]
    assert delta.removed_edges, "the removed node's edges must go with it"
    assert not store.con.execute(
        "SELECT 1 FROM nodes WHERE name='checkout.example.com'"
    ).fetchone()


def test_removing_a_node_removes_its_layer_and_fts_rows(store, fixture_yaml, tmp_path):
    """Orphans in the side tables would make layer counts and search drift silently."""
    g1, r1, t1, _ = build_from(fixture_yaml, tmp_path, "run1")
    apply_to(store, g1, r1, t1, "run1")
    g2, r2, t2, _ = build_from(without(fixture_yaml, "dns-checkout"), tmp_path, "run2")
    apply_to(store, g2, r2, t2, "run2")

    orphan_layers = store.con.execute(
        "SELECT count(*) FROM node_layers l "
        "WHERE NOT EXISTS (SELECT 1 FROM nodes n WHERE n.node_id = l.node_id)"
    ).fetchone()[0]
    orphan_fts = store.con.execute(
        "SELECT count(*) FROM nodes_fts f "
        "WHERE NOT EXISTS (SELECT 1 FROM nodes n WHERE n.node_id = f.node_id)"
    ).fetchone()[0]
    assert orphan_layers == 0
    assert orphan_fts == 0


def test_a_partial_scan_does_not_delete_the_accounts_it_never_looked_at(
    store, fixture_yaml, tmp_path
):
    """THE reliability property. Scan one account, keep the other twenty.

    A global "delete anything not seen this run" sweep — the obvious implementation —
    empties the graph the first time somebody scans a single account.
    """
    g1, r1, t1, _ = build_from(fixture_yaml, tmp_path, "run1")
    apply_to(store, g1, r1, t1, "run1")
    before = _by_tenant(store)

    one_account = {
        **fixture_yaml,
        "tenants": [t for t in fixture_yaml["tenants"] if t["tenant_id"] == "100000000002"],
    }
    g2, r2, t2, _ = build_from(one_account, tmp_path, "run2")
    delta = apply_to(store, g2, r2, t2, "run2")

    after = _by_tenant(store)
    assert delta.removed == 0, "nothing in the scanned scope was actually deleted"
    for tenant in ("100000000001", "sub-aaaa-bbbb", "proj-analytics"):
        assert after[tenant] == before[tenant], f"{tenant} was swept by a scan of another account"


def test_a_failed_scope_is_never_swept(store, fixture_yaml, tmp_path):
    """An API error must not be read as "the resources are gone".

    This is the failure that turns a missing IAM permission into data loss.
    """
    g1, r1, t1, _ = build_from(fixture_yaml, tmp_path, "run1")
    apply_to(store, g1, r1, t1, "run1")
    before = _by_tenant(store)

    # Same scopes as run 1, but one of them errored and returned nothing.
    failed = "fixture/100000000001/eu-west-1"
    partial = [r for r in r1 if r.scope != failed]
    partial.append(ScopeResult(scope=failed, error="AccessDenied"))
    g2 = _rebuild(partial, t1)
    delta = apply_to(
        store, g2, partial, t1, "run2",
        scopes=[r.scope for r in partial], failed_scopes=[failed],
    )

    after = _by_tenant(store)
    assert delta.removed == 0, "a failed scope's rows must be kept"
    assert after["100000000001"] == before["100000000001"]


def test_a_resource_still_referenced_degrades_to_a_placeholder_rather_than_vanishing(
    store, fixture_yaml, tmp_path
):
    """A cross-account reference outlives the resource it points at.

    Deleting the node would truncate the graph at the account boundary — the exact
    thing observed_only exists to prevent — so it must stay, flagged.
    """
    g1, r1, t1, _ = build_from(fixture_yaml, tmp_path, "run1")
    apply_to(store, g1, r1, t1, "run1")

    # sec-db-pw lives in account ...0002 but is referenced from ...0001.
    g2, r2, t2, _ = build_from(without(fixture_yaml, "sec-db-pw"), tmp_path, "run2")
    delta = apply_to(store, g2, r2, t2, "run2")

    row = store.con.execute(
        "SELECT observed_only FROM nodes WHERE node_id LIKE '%sec-db-pw'"
    ).fetchone()
    assert row is not None, "the referenced node was deleted, truncating the graph"
    assert row["observed_only"] == 1
    assert delta.changed >= 1, "the downgrade to a placeholder is a change"


# ---------------------------------------------------------------------------
# queue, search, schema guard
# ---------------------------------------------------------------------------


def test_pending_collapses_repeated_changes_to_one_row(store, fixture_yaml, tmp_path):
    """The queue must be bounded by the estate, not by how often you scanned it."""
    for i, status in enumerate(("running", "stopped", "pending"), start=1):
        edited = {**fixture_yaml, "resources": [dict(r) for r in fixture_yaml["resources"]]}
        next(r for r in edited["resources"] if r["native_id"] == "i-fx1")["status"] = status
        g, r, t, _ = build_from(edited, tmp_path, f"run{i}")
        apply_to(store, g, r, t, f"run{i}")

    ids = [p["id"] for p in store.pending() if p["id"].endswith(":i-fx1")]
    assert len(ids) == 1, "three edits to one resource queued three times"


def test_clear_pending_only_drops_confirmed_items(store, fixture_yaml, tmp_path):
    """A partial push must leave the unacknowledged remainder queued."""
    g, r, t, _ = build_from(fixture_yaml, tmp_path, "run1")
    apply_to(store, g, r, t, "run1")
    all_items = store.pending()
    half = all_items[: len(all_items) // 2]

    store.clear_pending(half, "run1", "test")
    assert store.pending_count() == len(all_items) - len(half)


def test_search_handles_punctuation_that_fts5_treats_as_syntax(store, fixture_yaml, tmp_path):
    """The most obvious thing to type is an ARN or a resource id, full of ':' and '-'.

    Passed raw, FTS5 reads those as operators and raises a syntax error.
    """
    g, r, t, _ = build_from(fixture_yaml, tmp_path, "run1")
    apply_to(store, g, r, t, "run1")

    for text in ("checkout-api-1", "checkout.example.com", "Fixture::Net::Network", "203.0.113.10"):
        hits = store.search(text)
        assert hits, f"no result for {text!r}"


def test_a_rebuild_that_produces_fewer_rows_removes_the_surplus(store, fixture_yaml, tmp_path):
    """Rebuilding is how you iterate on the mapping tables, so it must be able to DELETE.

    The bug: `build` reused the scan's run id, so rows written by the previous build of
    that same scan already had `last_seen_run == run_id` and the sweep's
    `last_seen_run <> run_id` never matched them. A mapping change that dropped 51 edges
    left all 51 in the store while the run record correctly said there were fewer.
    """
    g1, r1, t1, _ = build_from(fixture_yaml, tmp_path, "scanA")
    apply_to(store, g1, r1, t1, "build1")
    before = store.stats()["edges"]

    # Same scan, rebuilt from data that yields fewer edges.
    trimmed = without(fixture_yaml, "dns-checkout")
    g2, r2, t2, _ = build_from(trimmed, tmp_path, "scanA")
    delta = apply_to(store, g2, r2, t2, "build2")

    assert delta.removed > 0, "the rebuild could not delete anything"
    assert store.stats()["edges"] < before
    assert store.stats()["edges"] == len(g2.edge_rows())


def test_the_store_row_count_matches_the_run_record(store, fixture_yaml, tmp_path):
    """They disagreeing is how the sweep bug surfaced: runs said 907, the table had 958."""
    g, r, t, _ = build_from(fixture_yaml, tmp_path, "scanA")
    apply_to(store, g, r, t, "build1")
    run = store.last_run()
    assert run["nodes"] == store.stats()["nodes"]
    assert run["edges"] == store.stats()["edges"]


def test_the_scan_id_is_recorded_separately_from_the_build_id(store, fixture_yaml, tmp_path):
    """Builds get their own id, so provenance back to the scan needs its own column."""
    g, r, t, _ = build_from(fixture_yaml, tmp_path, "scanA")
    store.record_tenants(t)
    store.apply(
        g.node_rows(), g.edge_rows(), run_id="build1", started_at="now",
        scopes=[x.scope for x in r], scan_run_id="scanA",
    )
    run = store.last_run()
    assert run["run_id"] == "build1"
    assert run["scan_run_id"] == "scanA"


def test_an_older_workspace_gains_the_new_column(tmp_path):
    """A v1 database must keep working rather than failing every insert."""
    import sqlite3

    path = str(tmp_path / "old.db")
    with open_store(path) as s:
        s.con.execute("ALTER TABLE runs DROP COLUMN scan_run_id")
        s.con.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
        s.con.commit()
        assert "scan_run_id" not in {r[1] for r in s.con.execute("PRAGMA table_info(runs)")}

    with open_store(path) as s:  # reopening migrates
        assert "scan_run_id" in {r[1] for r in s.con.execute("PRAGMA table_info(runs)")}
        s.con.execute(
            "INSERT INTO runs (run_id, scan_run_id, started_at) VALUES ('r','s','now')"
        )
        assert s.con.execute("SELECT scan_run_id FROM runs").fetchone()[0] == "s"
        assert int(s.con.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]) == 2
    assert sqlite3  # imported for the ALTER above


def test_row_reads_restore_real_booleans(store, fixture_yaml, tmp_path):
    """SQLite stores them as INTEGER. Handing 0/1 to a renderer prints "0", and to a
    Parquet writer declares BIGINT — which contradicts the Athena DDL we print."""
    g, r, t, _ = build_from(fixture_yaml, tmp_path, "run1")
    apply_to(store, g, r, t, "run1")

    node = next(n for n in store.node_rows() if n["observed_only"])
    assert node["observed_only"] is True
    for edge in store.edge_rows():
        for col in ("symmetric", "structural", "crosses_tenant", "crosses_provider"):
            assert isinstance(edge[col], bool), col


def test_layer_stats_reports_all_four_layers_even_when_empty(store):
    stats = store.layer_stats()
    assert set(stats) == {"architecture", "network", "application", "security"}
    assert all(v == {"nodes": 0, "edges": 0} for v in stats.values())


def test_a_newer_schema_is_refused_rather_than_misread(tmp_path):
    """A wrong answer from an inventory tool is worse than a refusal to answer."""
    path = str(tmp_path / "future.db")
    with open_store(path) as s:
        s.con.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
        s.con.commit()
    with pytest.raises(SystemExit, match="schema v999"):
        open_store(path)


def test_a_half_applied_run_is_never_visible(store, fixture_yaml, tmp_path, monkeypatch):
    """apply() is one transaction: a crash mid-write must leave the store untouched."""
    g, r, t, _ = build_from(fixture_yaml, tmp_path, "run1")
    apply_to(store, g, r, t, "run1")
    before = store.stats()["nodes"]

    g2, r2, t2, _ = build_from(without(fixture_yaml, "dns-checkout"), tmp_path, "run2")
    monkeypatch.setattr(
        store, "_sweep", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("boom"))
    )
    with pytest.raises(sqlite3.OperationalError):
        apply_to(store, g2, r2, t2, "run2")
    assert store.stats()["nodes"] == before


def _by_tenant(store) -> dict[str, int]:
    return dict(
        store.con.execute("SELECT tenant_id, count(*) FROM nodes GROUP BY tenant_id").fetchall()
    )


def _rebuild(results, tenants):
    from topo import pipeline
    from topo.workload import TagStrategy

    return pipeline.build_graph(results, tenants, TagStrategy())
