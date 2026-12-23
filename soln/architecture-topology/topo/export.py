"""Getting the graph out: JSONL, CSV, Mermaid, and optionally Parquet.

Deliberately small. The store IS the graph, so this module only serializes — it never
recomputes anything, which is why an export can never disagree with what `topo query`
just told you.

Parquet is optional (``pip install 'topo[parquet]'``) and unlocks the warehouse path:
the same two tables register as Athena/Trino external tables over S3. Everything else
here is stdlib, so the default install has no way to fail at export time.
"""

from __future__ import annotations

import csv
import json
import os
from typing import Any

from topo import view
from topo.model.taxonomy import LAYERS

FORMATS = ("jsonl", "csv", "mermaid", "parquet")


def write_jsonl(rows: list[dict[str, Any]], path: str) -> str:
    """JSONL with sorted keys, so an unchanged graph exports byte-identically.

    That property is what makes an export reviewable in a diff — and it is the same
    determinism the content hashes rely on, so a churning export is a signal that
    something upstream is non-deterministic.
    """
    _ensure(path)
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True, default=str) + "\n")
    return path


def write_csv(rows: list[dict[str, Any]], path: str) -> str:
    """CSV for spreadsheet and BI consumers.

    Nested values (``kinds``, ``layers``, ``tags``, ``props``) are re-serialized as
    JSON text in their cell rather than flattened into columns: flattening would make
    the column set depend on which resource types happened to be scanned, and a CSV
    whose header changes between runs breaks every consumer downstream.
    """
    _ensure(path)
    if not rows:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("")
        return path
    cols = list(rows[0].keys())
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for row in rows:
            w.writerow(
                {
                    k: json.dumps(v, sort_keys=True, default=str)
                    if isinstance(v, (dict, list))
                    else v
                    for k, v in row.items()
                }
            )
    return path


def write_mermaid(
    nodes: list[dict[str, Any]], edges: list[dict[str, Any]], out_dir: str
) -> dict[str, str]:
    """One diagram per layer, plus the schema. Bounded, so each stays renderable."""
    written: dict[str, str] = {}
    for layer in LAYERS:
        sg = view.by_layer(nodes, edges, layer)
        if not sg.nodes:
            continue
        path = os.path.join(out_dir, f"{layer}.mmd")
        _ensure(path)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(view.render_mermaid(sg))
        written[f"{layer}.mmd"] = path

    path = os.path.join(out_dir, "schema.mmd")
    _ensure(path)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(view.schema_mermaid(view.schema(nodes, edges)))
    written["schema.mmd"] = path
    return written


def write_parquet(
    nodes: list[dict[str, Any]], edges: list[dict[str, Any]], out_dir: str
) -> dict[str, str]:
    """Parquet via DuckDB, for the Athena/Trino path. Optional dependency.

    Rows are loaded through an explicit ``CREATE TABLE`` + parameterized ``INSERT``
    rather than DuckDB's replacement scan. The scan only accepts a DataFrame or an
    Arrow table, so using it would drag in pandas or pyarrow — tens of megabytes, to
    write two files, in a tool whose whole premise is a light default install.
    """
    try:
        import duckdb
    except ImportError as e:
        raise SystemExit(
            "parquet export needs duckdb — install with: pip install 'topo[parquet]'"
        ) from e

    os.makedirs(out_dir, exist_ok=True)
    con = duckdb.connect()
    written: dict[str, str] = {}
    try:
        for name, rows in (("nodes", nodes), ("edges", edges)):
            if not rows:
                continue
            flat = [_flatten(row) for row in rows]
            cols = list(flat[0].keys())
            ddl = ", ".join(f'"{c}" {_duck_type(flat, c)}' for c in cols)
            con.execute(f"CREATE TABLE {name}_rows ({ddl})")
            con.executemany(
                f"INSERT INTO {name}_rows VALUES ({', '.join('?' * len(cols))})",
                [[row.get(c) for c in cols] for row in flat],
            )
            path = os.path.join(out_dir, f"{name}.parquet")
            con.execute(f"COPY {name}_rows TO '{path}' (FORMAT PARQUET)")
            written[f"{name}.parquet"] = path
    finally:
        con.close()
    return written


def _flatten(row: dict[str, Any]) -> dict[str, Any]:
    """Re-serialize nested values as JSON text.

    Keeps the Parquet schema fixed regardless of which provider payloads showed up —
    the same reason the CSV writer does it. A schema that varies with the scan breaks
    every consumer reading the table.
    """
    return {
        k: json.dumps(v, sort_keys=True, default=str) if isinstance(v, (dict, list)) else v
        for k, v in row.items()
    }


def _duck_type(rows: list[dict[str, Any]], col: str) -> str:
    """Column type from the first non-null value. Defaults to VARCHAR.

    Only three types are needed because nested values are already JSON text. Guessing
    from the first non-null value rather than the first row matters: `zone` and
    `status` are legitimately NULL on the first resource in a scan.
    """
    for row in rows:
        v = row.get(col)
        if v is None:
            continue
        if isinstance(v, bool):
            return "BOOLEAN"
        if isinstance(v, int):
            return "BIGINT"
        return "VARCHAR"
    return "VARCHAR"


def athena_ddl(s3_prefix: str) -> str:
    """External-table DDL for the exported Parquet. Printed, never executed.

    Printing rather than running is the point: this creates objects in someone's Glue
    catalog, and a tool that does that without being asked is a tool people stop
    trusting with credentials.
    """
    prefix = s3_prefix.rstrip("/")
    return f"""-- Register the exported Parquet as Athena/Trino external tables.
-- Review, then run in the Athena console or via `aws athena start-query-execution`.

CREATE EXTERNAL TABLE IF NOT EXISTS topo_nodes (
  node_id string, provider string, tenant_id string, region string, zone string,
  native_type string, kind string, kinds string, facets string, layers string,
  name string, status string, native_status string, created_at string,
  observed_only boolean, tags string, props string, adapters string,
  content_hash string, scope string,
  first_seen_run string, last_seen_run string, changed_run string
)
STORED AS PARQUET LOCATION '{prefix}/nodes/';

CREATE EXTERNAL TABLE IF NOT EXISTS topo_edges (
  edge_id string, from_id string, to_id string, rel string, native_rel string,
  layers string, symmetric boolean, structural boolean, direction_inferred boolean,
  crosses_tenant boolean, crosses_region boolean, crosses_provider boolean,
  from_provider string, to_provider string, from_tenant string, to_tenant string,
  from_region string, to_region string, adapters string, content_hash string,
  scope string, first_seen_run string, last_seen_run string, changed_run string
)
STORED AS PARQUET LOCATION '{prefix}/edges/';
"""


def _ensure(path: str) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
