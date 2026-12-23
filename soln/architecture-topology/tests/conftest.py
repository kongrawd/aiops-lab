"""Shared fixtures. Everything runs offline against the fixture estate."""

from __future__ import annotations

import copy
from typing import Any

import pytest
import yaml

from topo import config, pipeline
from topo.graph import Graph
from topo.maps.loader import load_maps
from topo.providers.base import collect, new_run_id
from topo.providers.fixture import _DATA, FixtureProvider
from topo.store import Store, open_store
from topo.workload import TagStrategy


@pytest.fixture(scope="session")
def maps():
    return load_maps()


@pytest.fixture(scope="session")
def fixture_yaml() -> dict[str, Any]:
    with open(_DATA, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def build_from(data: dict[str, Any], tmp_path, run_id: str | None = None):
    """Scan + build a graph from an in-memory fixture dataset.

    Written to a temp YAML rather than injected, so the test drives the same code path
    the CLI does — including raw persistence and replay, which is where a
    serialization bug would otherwise hide from every test.
    """
    path = tmp_path / f"fixture-{run_id or 'base'}.yaml"
    path.write_text(yaml.safe_dump(data))
    rid = run_id or new_run_id()
    provider = FixtureProvider(run_id=rid, path=str(path))
    results = collect(provider, rid)
    tenants = list(provider.tenants())
    graph = pipeline.build_graph(results, tenants, TagStrategy())
    return graph, results, tenants, rid


@pytest.fixture
def graph(fixture_yaml, tmp_path) -> Graph:
    g, _r, _t, _rid = build_from(fixture_yaml, tmp_path)
    return g


@pytest.fixture
def nodes_edges(graph) -> tuple[list[dict], list[dict]]:
    """Row form, as the store and the renderers see it."""
    return graph.node_rows(), graph.edge_rows()


@pytest.fixture
def store(tmp_path) -> Store:
    with open_store(str(tmp_path / "state.db")) as s:
        yield s


@pytest.fixture
def workspace(tmp_path) -> config.Workspace:
    return config.Workspace(root=str(tmp_path / ".topo")).ensure()


def apply_to(store: Store, graph: Graph, results, tenants, run_id: str, **kw):
    """Apply a built graph to a store the way the CLI's build stage does."""
    store.record_tenants(tenants)
    delta = store.apply(
        graph.node_rows(),
        graph.edge_rows(),
        run_id=run_id,
        started_at=config.utc_now(),
        scopes=kw.pop("scopes", [r.scope for r in results]),
        failed_scopes=kw.pop("failed_scopes", [r.scope for r in results if not r.ok]),
        provider="fixture",
        **kw,
    )
    store.record_coverage(run_id, graph.coverage)
    return delta


def without(data: dict[str, Any], native_id: str) -> dict[str, Any]:
    """Copy of a fixture dataset with one resource (and its outbound edges) removed."""
    out = copy.deepcopy(data)
    out["resources"] = [r for r in out["resources"] if r["native_id"] != native_id]
    out["edges"] = [e for e in out["edges"] if e["from"].get("native_id") != native_id]
    return out
