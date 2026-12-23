"""The CLI, driven the way a user drives it: one workspace, real commands.

Every test here runs `main(argv)` in-process against a temp workspace, so the stage
contracts (init creates and builds, build refuses without raw, sync reports a delta,
push clears the queue) are asserted rather than assumed.
"""

from __future__ import annotations

import json
import os

import pytest
import yaml

from topo import config
from topo.cli import main
from topo.model.taxonomy import LAYERS


@pytest.fixture
def project(tmp_path, monkeypatch):
    """An initialized workspace in a temp directory, with a file sink configured."""
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    ws = config.require(str(tmp_path))
    cfg = ws.load()
    cfg.sink = {"kind": "file", "path": str(tmp_path / "delta.ndjson")}
    ws.save(cfg)
    return tmp_path


# ---------------------------------------------------------------------------
# stage contracts
# ---------------------------------------------------------------------------


def test_init_creates_the_workspace_and_builds_in_one_step(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    out = capsys.readouterr().out

    ws = config.require(str(tmp_path))
    assert os.path.exists(ws.config_path)
    assert os.path.exists(ws.db_path), "init must leave a usable graph, not an empty dir"
    assert os.path.isdir(ws.raw_dir)
    assert "LAYERS" in out and "delta:" in out


def test_init_no_scan_creates_only_the_workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["init", "--no-scan"]) == 0
    ws = config.require(str(tmp_path))
    assert os.path.exists(ws.config_path)
    assert not os.path.exists(ws.db_path)


def test_the_workspace_excludes_itself_from_git(project):
    """It holds account ids, ARNs and full payloads. A `git add -A` must not take it."""
    gitignore = os.path.join(project, ".topo", ".gitignore")
    assert os.path.exists(gitignore)
    assert "*" in open(gitignore, encoding="utf-8").read()


def test_the_sink_defaults_to_local_only(tmp_path, monkeypatch, capsys):
    """Sending an estate inventory somewhere must be opted into, never inferred."""
    monkeypatch.chdir(tmp_path)
    main(["init", "--no-scan"])
    assert "local only" in capsys.readouterr().out
    cfg = config.require(str(tmp_path)).load()
    assert cfg.sink["url"] == ""


def test_commands_fail_clearly_outside_a_workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for argv in (["status"], ["scan"], ["build"], ["layers"], ["query", "summary"]):
        with pytest.raises(SystemExit, match="no .topo workspace"):
            main(argv)


def test_build_refuses_without_raw_data(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    main(["init", "--no-scan"])
    with pytest.raises(SystemExit, match="run `topo scan` first"):
        main(["build"])


def test_the_workspace_is_found_by_walking_up(project, monkeypatch):
    """The CLI should work from anywhere inside a project, like git."""
    nested = project / "a" / "b" / "c"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    assert main(["status"]) == 0


def test_the_dash_C_flag_overrides_the_working_directory(project, tmp_path, monkeypatch):
    other = tmp_path.parent / "elsewhere"
    other.mkdir(exist_ok=True)
    monkeypatch.chdir(other)
    assert main(["-C", str(project), "status"]) == 0


# ---------------------------------------------------------------------------
# sync, delta, push
# ---------------------------------------------------------------------------


def test_a_second_sync_reports_an_empty_delta(project, capsys):
    capsys.readouterr()
    assert main(["sync", "-q"]) == 0
    assert "delta: +0 ~0 -0" in capsys.readouterr().out


def test_push_writes_the_delta_then_empties_the_queue(project, capsys):
    capsys.readouterr()
    assert main(["push"]) == 0
    assert "pushed" in capsys.readouterr().out
    assert os.path.exists(project / "delta.ndjson")

    assert main(["push"]) == 0
    assert "nothing to push" in capsys.readouterr().out


def test_the_pushed_delta_is_parseable_ndjson_with_a_matching_footer(project):
    main(["push"])
    lines = (project / "delta.ndjson").read_text().strip().splitlines()
    records = [json.loads(ln) for ln in lines]
    assert records[0]["type"] == "header"
    assert records[-1]["type"] == "footer"
    assert records[-1]["items"] == len(records) - 2


def test_sync_push_does_both_in_one_command(project, capsys):
    """The day-to-day command: re-scan, rebuild, send what changed."""
    main(["push"])  # drain the initial queue
    _edit_fixture(project, "i-fx1", {"status": "stopped"})
    capsys.readouterr()
    assert main(["sync", "--push", "-q"]) == 0
    out = capsys.readouterr().out
    assert "~1" in out and "pushed" in out


def test_a_deleted_resource_reaches_the_sink_as_a_removal(project):
    main(["push"])
    _drop_from_fixture(project, "dns-checkout")
    main(["sync", "--push", "-q"])

    records = [json.loads(ln) for ln in (project / "delta.ndjson").read_text().splitlines()]
    removals = [r for r in records if r.get("op") == "remove"]
    assert any(r["type"] == "node" and "dns-checkout" in r["id"] for r in removals)
    # Edge removals must precede node removals for a receiver with foreign keys.
    types = [r["type"] for r in removals]
    assert types.index("edge") < types.index("node")


# ---------------------------------------------------------------------------
# read commands
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("layer", LAYERS)
def test_every_layer_renders_as_text_and_mermaid(project, layer, capsys):
    assert main(["view", layer]) == 0
    text = capsys.readouterr().out
    assert f"{layer} layer" in text

    assert main(["view", layer, "--mermaid"]) == 0
    assert "flowchart LR" in capsys.readouterr().out


def test_views_are_persisted_for_a_ticket_or_a_commit(project, capsys):
    main(["view", "network", "--mermaid"])
    assert os.path.exists(project / ".topo" / "exports" / "views" / "network.mmd")


def test_no_save_keeps_the_export_directory_clean(project):
    main(["view", "security", "--no-save"])
    views = project / ".topo" / "exports" / "views"
    assert not (views / "security.txt").exists()


def test_an_unknown_layer_is_rejected_with_the_valid_set(project):
    with pytest.raises(SystemExit):
        main(["view", "nonsense"])


def test_schema_view_is_bounded_by_kinds(project, capsys):
    assert main(["view", "architecture", "--schema"]) == 0
    assert "which kinds connect to which" in capsys.readouterr().out


def test_show_resolves_a_name_and_renders_a_tree(project, capsys):
    assert main(["show", "checkout-api-1"]) == 0
    out = capsys.readouterr().out
    assert "[ComputeInstance] checkout-api-1" in out
    assert "─" in out


def test_show_reports_an_ambiguous_target_instead_of_guessing(project, capsys):
    """Silently showing the wrong resource's blast radius is worse than a second command."""
    # "checkout-api" matches checkout-api-1 and checkout-api-eni, neither exactly.
    with pytest.raises(SystemExit, match="narrow it with --kind"):
        main(["show", "checkout-api"])
    assert "matches" in capsys.readouterr().err


def test_show_accepts_an_exact_name_match_over_a_partial_one(project, capsys):
    """`checkout` names a workload exactly, so it is not ambiguous."""
    assert main(["show", "checkout"]) == 0
    assert "[Workload] checkout" in capsys.readouterr().out


def test_show_of_a_workload_lists_its_members(project, capsys):
    """A Workload's only edges are structural, so excluding those everywhere would
    render it as a lone node with nothing attached."""
    assert main(["show", "checkout"]) == 0
    out = capsys.readouterr().out
    assert "PART_OF" in out
    assert "checkout-api-1" in out


def test_show_of_a_member_does_not_expand_the_whole_workload(project, capsys):
    """Traversing THROUGH the hub puts every member two hops from every other one.

    At depth 1 the workload appears as a leaf; nothing else in it should.
    """
    assert main(["show", "checkout-api-1", "--depth", "1"]) == 0
    out = capsys.readouterr().out
    assert "PART_OF" in out, "the membership edge itself should still be visible"
    assert "[Workload] checkout" in out
    # A sibling reachable only through the hub must not appear at depth 1.
    assert "checkout-orders" not in out


def test_show_reports_a_missing_target(project):
    with pytest.raises(SystemExit, match="no resource matching"):
        main(["show", "there-is-no-such-thing"])


def test_find_searches_names_and_ids(project, capsys):
    assert main(["find", "checkout"]) == 0
    out = capsys.readouterr().out
    assert "checkout-api-1" in out and "layers" in out

    assert main(["find", "definitely-absent"]) == 1


def test_query_with_no_name_lists_the_packs(project, capsys):
    assert main(["query"]) == 2
    err = capsys.readouterr().err
    assert "available queries" in err
    assert "cross_account" in err and "[--layer]" in err


@pytest.mark.parametrize(
    "name",
    [
        "summary", "layer_census", "kind_census", "cross_account", "cross_region",
        "cross_cloud", "cross_org", "shared_dependencies", "network_paths",
        "internet_exposure", "access_paths", "unencrypted_storage",
        "application_flows", "dangling", "isolated", "unknown_kinds", "workloads",
        "recent_changes",
    ],
)
def test_every_query_pack_executes(project, name, capsys):
    """A query that no longer parses is a broken feature nobody notices."""
    assert main(["query", name]) == 0
    assert "rows)" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["blast_radius", "workload_exposure"])
def test_parameterized_queries_need_their_argument(project, name):
    with pytest.raises(SystemExit, match="needs args"):
        main(["query", name])


def test_blast_radius_is_bounded(project, capsys):
    assert main(["query", "blast_radius", "--arg", "checkout"]) == 0
    assert "rows)" in capsys.readouterr().out


def test_layer_filter_narrows_a_query(project, capsys):
    main(["query", "cross_account"])
    everything = capsys.readouterr().out
    main(["query", "cross_account", "--layer", "security"])
    security_only = capsys.readouterr().out
    assert len(security_only) < len(everything)


def test_layer_flag_is_rejected_on_a_query_that_ignores_it(project):
    with pytest.raises(SystemExit, match="does not take --layer"):
        main(["query", "summary", "--layer", "network"])


def test_query_json_output_is_machine_readable(project, capsys):
    assert main(["query", "summary", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {r["entity"] for r in rows} >= {"nodes", "edges", "cross_account_edges"}


def test_coverage_names_every_blind_spot_bucket(project, capsys):
    assert main(["coverage"]) == 0
    out = capsys.readouterr().out
    for expected in ("no kind mapping", "no canonical rel", "outside the scanned estate",
                     "scopes that errored"):
        assert expected in out


def test_status_reports_layers_the_last_run_and_the_queue(project, capsys):
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "LAYERS" in out and "LAST RUN" in out
    assert all(layer in out for layer in LAYERS)
    assert "queued for the sink" in out


def test_layers_command_censuses_all_four(project, capsys):
    assert main(["layers"]) == 0
    out = capsys.readouterr().out
    assert all(layer in out for layer in LAYERS)


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fmt", ["jsonl", "csv", "mermaid"])
def test_export_formats_that_need_no_optional_dependency(project, fmt, capsys):
    assert main(["export", "--format", fmt]) == 0
    out_dir = project / ".topo" / "exports" / fmt
    assert out_dir.is_dir() and list(out_dir.iterdir())


def test_export_mermaid_writes_one_diagram_per_layer(project):
    main(["export", "--format", "mermaid"])
    out_dir = project / ".topo" / "exports" / "mermaid"
    for layer in LAYERS:
        assert (out_dir / f"{layer}.mmd").exists()
    assert (out_dir / "schema.mmd").exists()


def test_export_is_byte_identical_on_an_unchanged_graph(project):
    """Determinism is what makes an export reviewable in a diff."""
    main(["export", "--format", "jsonl"])
    first = (project / ".topo" / "exports" / "jsonl" / "nodes.jsonl").read_bytes()
    main(["export", "--format", "jsonl"])
    assert (project / ".topo" / "exports" / "jsonl" / "nodes.jsonl").read_bytes() == first


def test_export_can_be_narrowed_to_one_layer(project, tmp_path):
    main(["export", "--format", "jsonl", "--out", str(tmp_path / "all")])
    main(["export", "--format", "jsonl", "--layer", "security", "--out", str(tmp_path / "sec")])
    all_rows = (tmp_path / "all" / "nodes.jsonl").read_text().splitlines()
    sec_rows = (tmp_path / "sec" / "nodes.jsonl").read_text().splitlines()
    assert 0 < len(sec_rows) < len(all_rows)
    assert all("security" in json.loads(r)["layers"] for r in sec_rows)


@pytest.mark.skipif(
    __import__("importlib.util", fromlist=["util"]).find_spec("duckdb") is None,
    reason="parquet is an optional extra",
)
def test_parquet_export_matches_the_athena_ddl_we_print(project):
    """The DDL declares BOOLEAN columns, so the Parquet must actually contain them."""
    import duckdb

    assert main(["export", "--format", "parquet"]) == 0
    path = project / ".topo" / "exports" / "parquet" / "nodes.parquet"
    con = duckdb.connect()
    described = con.execute(f"DESCRIBE SELECT * FROM '{path}'").fetchall()
    types = {row[0]: row[1] for row in described}
    assert types["observed_only"] == "BOOLEAN"
    assert con.execute(f"SELECT count(*) FROM '{path}'").fetchone()[0] > 0


def test_parquet_export_without_duckdb_says_how_to_fix_it(project, monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "duckdb", None)
    with pytest.raises(SystemExit, match=r"topo\[parquet\]"):
        main(["export", "--format", "parquet"])


def test_athena_ddl_is_printed_not_executed(project, capsys):
    assert main(["athena-ddl", "--s3", "s3://bucket/prefix"]) == 0
    out = capsys.readouterr().out
    assert "CREATE EXTERNAL TABLE" in out
    assert "s3://bucket/prefix/nodes/" in out
    assert "Review, then run" in out


# ---------------------------------------------------------------------------
# concurrency
# ---------------------------------------------------------------------------


def test_a_held_lock_blocks_a_second_writer(project):
    """Two concurrent builds would interleave upserts and then sweep each other's rows."""
    ws = config.require(str(project))
    with config.single_writer(ws):
        with pytest.raises(SystemExit, match="locked by pid"):
            main(["build"])


def test_the_lock_is_released_on_the_way_out(project):
    ws = config.require(str(project))
    with config.single_writer(ws):
        pass
    assert not os.path.exists(ws.lock_path)
    assert main(["build", "-q"]) == 0


# ---------------------------------------------------------------------------


def _fixture_copy(project) -> tuple[dict, str]:
    from topo.providers.fixture import _DATA

    with open(_DATA, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    path = str(project / "local-fixture.yaml")
    return data, path


def _point_at(project, path: str) -> None:
    ws = config.require(str(project))
    cfg = ws.load()
    cfg.options = {"fixture": path}
    ws.save(cfg)


def _edit_fixture(project, native_id: str, changes: dict) -> None:
    data, path = _fixture_copy(project)
    for r in data["resources"]:
        if r["native_id"] == native_id:
            r.update(changes)
    open(path, "w", encoding="utf-8").write(yaml.safe_dump(data))
    _point_at(project, path)


def _drop_from_fixture(project, native_id: str) -> None:
    data, path = _fixture_copy(project)
    data["resources"] = [r for r in data["resources"] if r["native_id"] != native_id]
    data["edges"] = [e for e in data["edges"] if e["from"].get("native_id") != native_id]
    open(path, "w", encoding="utf-8").write(yaml.safe_dump(data))
    _point_at(project, path)
