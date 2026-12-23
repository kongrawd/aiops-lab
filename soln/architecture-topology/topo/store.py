"""Layer 4 - the local store of record: SQLite, incremental, delta-aware.

One file (``.topo/state.db``), stdlib only, no server. It holds the current graph
AND enough history to answer "what changed since last time", which is what makes a
local-first tool that syncs to a central sink possible at all.

Three decisions carry the design:

**Content hashes, not timestamps.** A node is "changed" when its
:attr:`~topo.model.canonical.Node.content_hash` differs from the stored one. Scanning
an unchanged estate therefore produces an EMPTY delta, so ``topo sync --push`` is
cheap and idempotent. A ``lastupdated``-timestamp scheme (Cartography's approach)
cannot distinguish "seen again" from "changed", so every sync would push everything.

**Scope-limited delete sweep.** Rows not seen in a run are removed - but only within
the scopes that run actually scanned. This is the reliability bug that bites every
inventory tool: scan one account and a global sweep deletes the other twenty. Scope
is recorded per node so the sweep can be exact, and a scope that FAILED is excluded
too, because "the API returned an error" must never be read as "the resources are
gone".

**Normalized layer tables.** ``node_layers`` / ``edge_layers`` exist alongside the
JSON column so filtering by layer is an index seek. A four-layer product over a
100k-node estate is still small, and it keeps every layer query a plain join.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from topo.model.identity import Coverage, Tenant, normalize_region
from topo.model.taxonomy import LAYERS

#: Bumped when the schema changes incompatibly. ``open_store`` refuses to read a
#: newer database rather than silently misinterpreting its columns.
#:
#: v2 added ``runs.scan_run_id``. Builds now get their OWN id rather than reusing the
#: scan's, because reusing it made the delete sweep a no-op on rebuild: rows written by
#: the previous build of the same scan already carried that id, so ``last_seen_run <>
#: run_id`` never matched them and a rebuild producing fewer rows could not remove the
#: surplus. The scan id is kept in its own column so provenance survives.
SCHEMA_VERSION = 2

#: Columns added after v1, applied to an existing database on open. SQLite's ADD COLUMN
#: is cheap and non-rewriting, so a workspace does not have to be thrown away.
MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("runs", "scan_run_id", "ALTER TABLE runs ADD COLUMN scan_run_id TEXT"),
)

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- One row per build. `scopes_json` is the scope list the sweep is allowed to touch.
CREATE TABLE IF NOT EXISTS runs (
    run_id      TEXT PRIMARY KEY,
    -- The scan whose raw output this build consumed. Distinct from run_id: several
    -- builds of one scan are the normal way to iterate on the mapping tables.
    scan_run_id TEXT,
    started_at  TEXT NOT NULL,
    provider    TEXT,
    adapter     TEXT,
    mode        TEXT,
    scopes_json TEXT NOT NULL DEFAULT '[]',
    scopes_ok   INTEGER NOT NULL DEFAULT 0,
    scopes_all  INTEGER NOT NULL DEFAULT 0,
    nodes       INTEGER NOT NULL DEFAULT 0,
    edges       INTEGER NOT NULL DEFAULT 0,
    added       INTEGER NOT NULL DEFAULT 0,
    changed     INTEGER NOT NULL DEFAULT 0,
    removed     INTEGER NOT NULL DEFAULT 0,
    pushed_at   TEXT,
    sink        TEXT
);

CREATE TABLE IF NOT EXISTS nodes (
    node_id        TEXT PRIMARY KEY,
    provider       TEXT NOT NULL,
    tenant_id      TEXT NOT NULL,
    region         TEXT NOT NULL,
    zone           TEXT,
    native_type    TEXT NOT NULL,
    kind           TEXT NOT NULL,
    kinds          TEXT NOT NULL,
    facets         TEXT NOT NULL,
    layers         TEXT NOT NULL,
    name           TEXT,
    status         TEXT,
    native_status  TEXT,
    created_at     TEXT,
    observed_only  INTEGER NOT NULL,
    tags           TEXT NOT NULL,
    props          TEXT NOT NULL,
    adapters       TEXT NOT NULL,
    content_hash   TEXT NOT NULL,
    scope          TEXT NOT NULL,
    first_seen_run TEXT NOT NULL,
    last_seen_run  TEXT NOT NULL,
    changed_run    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_nodes_kind     ON nodes(kind);
CREATE INDEX IF NOT EXISTS ix_nodes_tenant   ON nodes(provider, tenant_id);
CREATE INDEX IF NOT EXISTS ix_nodes_scope    ON nodes(scope);
CREATE INDEX IF NOT EXISTS ix_nodes_lastseen ON nodes(last_seen_run);

CREATE TABLE IF NOT EXISTS edges (
    edge_id            TEXT PRIMARY KEY,
    from_id            TEXT NOT NULL,
    to_id              TEXT NOT NULL,
    rel                TEXT NOT NULL,
    native_rel         TEXT,
    layers             TEXT NOT NULL,
    symmetric          INTEGER NOT NULL,
    structural         INTEGER NOT NULL,
    direction_inferred INTEGER NOT NULL,
    crosses_tenant     INTEGER NOT NULL,
    crosses_region     INTEGER NOT NULL,
    crosses_provider   INTEGER NOT NULL,
    from_provider      TEXT NOT NULL,
    to_provider        TEXT NOT NULL,
    from_tenant        TEXT NOT NULL,
    to_tenant          TEXT NOT NULL,
    from_region        TEXT NOT NULL,
    to_region          TEXT NOT NULL,
    adapters           TEXT NOT NULL,
    content_hash       TEXT NOT NULL,
    scope              TEXT NOT NULL,
    first_seen_run     TEXT NOT NULL,
    last_seen_run      TEXT NOT NULL,
    changed_run        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_edges_from     ON edges(from_id);
CREATE INDEX IF NOT EXISTS ix_edges_to       ON edges(to_id);
CREATE INDEX IF NOT EXISTS ix_edges_rel      ON edges(rel);
CREATE INDEX IF NOT EXISTS ix_edges_scope    ON edges(scope);
CREATE INDEX IF NOT EXISTS ix_edges_lastseen ON edges(last_seen_run);

CREATE TABLE IF NOT EXISTS node_layers (
    node_id TEXT NOT NULL,
    layer   TEXT NOT NULL,
    PRIMARY KEY (node_id, layer)
);
CREATE INDEX IF NOT EXISTS ix_node_layers_layer ON node_layers(layer);

CREATE TABLE IF NOT EXISTS edge_layers (
    edge_id TEXT NOT NULL,
    layer   TEXT NOT NULL,
    PRIMARY KEY (edge_id, layer)
);
CREATE INDEX IF NOT EXISTS ix_edge_layers_layer ON edge_layers(layer);

CREATE TABLE IF NOT EXISTS tenants (
    provider  TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    name      TEXT,
    org_path  TEXT NOT NULL,
    org_root  TEXT,
    status    TEXT,
    PRIMARY KEY (provider, tenant_id)
);

CREATE TABLE IF NOT EXISTS coverage (
    run_id TEXT NOT NULL,
    bucket TEXT NOT NULL,
    key    TEXT NOT NULL,
    n      INTEGER NOT NULL,
    PRIMARY KEY (run_id, bucket, key)
);

-- Unsynced changes, queued for the central sink. A row stays here until a push
-- succeeds, so a failed or skipped push is retried next time rather than lost.
CREATE TABLE IF NOT EXISTS pending (
    entity  TEXT NOT NULL,          -- 'node' | 'edge'
    id      TEXT NOT NULL,
    op      TEXT NOT NULL,          -- 'upsert' | 'remove'
    run_id  TEXT NOT NULL,
    body    TEXT,                   -- full row JSON for upsert; NULL for remove
    PRIMARY KEY (entity, id)
);

CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts USING fts5(
    node_id UNINDEXED,
    name,
    native_type,
    kind,
    tags,
    tokenize = "unicode61 tokenchars '-_.:/'"
);
"""

#: Node/edge row columns in insert order, derived from the schema above so a column
#: rename cannot desynchronize the INSERT from the CREATE TABLE.
_NODE_COLS = (
    "node_id", "provider", "tenant_id", "region", "zone", "native_type", "kind",
    "kinds", "facets", "layers", "name", "status", "native_status", "created_at",
    "observed_only", "tags", "props", "adapters", "content_hash", "scope",
    "first_seen_run", "last_seen_run", "changed_run",
)
_EDGE_COLS = (
    "edge_id", "from_id", "to_id", "rel", "native_rel", "layers", "symmetric",
    "structural", "direction_inferred", "crosses_tenant", "crosses_region",
    "crosses_provider", "from_provider", "to_provider", "from_tenant", "to_tenant",
    "from_region", "to_region", "adapters", "content_hash", "scope",
    "first_seen_run", "last_seen_run", "changed_run",
)


@dataclass(slots=True)
class Delta:
    """What one build changed, relative to the stored graph.

    This is the payload a central sink receives. ``unchanged`` is counted but not
    listed: it is the number that proves the delta is doing its job, and shipping
    the ids would defeat the purpose.
    """

    run_id: str
    added_nodes: list[str] = field(default_factory=list)
    changed_nodes: list[str] = field(default_factory=list)
    removed_nodes: list[str] = field(default_factory=list)
    added_edges: list[str] = field(default_factory=list)
    changed_edges: list[str] = field(default_factory=list)
    removed_edges: list[str] = field(default_factory=list)
    unchanged_nodes: int = 0
    unchanged_edges: int = 0

    @property
    def added(self) -> int:
        return len(self.added_nodes) + len(self.added_edges)

    @property
    def changed(self) -> int:
        return len(self.changed_nodes) + len(self.changed_edges)

    @property
    def removed(self) -> int:
        return len(self.removed_nodes) + len(self.removed_edges)

    @property
    def empty(self) -> bool:
        return not (self.added or self.changed or self.removed)

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "added": self.added,
            "changed": self.changed,
            "removed": self.removed,
            "unchanged_nodes": self.unchanged_nodes,
            "unchanged_edges": self.unchanged_edges,
            "nodes": {
                "added": self.added_nodes,
                "changed": self.changed_nodes,
                "removed": self.removed_nodes,
            },
            "edges": {
                "added": self.added_edges,
                "changed": self.changed_edges,
                "removed": self.removed_edges,
            },
        }


class Store:
    """The local graph, with upsert-and-sweep semantics.

    Not thread-safe and not meant to be: one process owns the workspace, enforced by
    the lock in :mod:`topo.config`.
    """

    def __init__(self, con: sqlite3.Connection) -> None:
        self.con = con
        self.con.row_factory = sqlite3.Row

    # -- lifecycle ----------------------------------------------------------

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # -- write path ---------------------------------------------------------

    def apply(
        self,
        node_rows: Sequence[dict[str, Any]],
        edge_rows: Sequence[dict[str, Any]],
        *,
        run_id: str,
        started_at: str,
        scopes: Sequence[str],
        failed_scopes: Sequence[str] = (),
        provider: str | None = None,
        adapter: str | None = None,
        mode: str | None = None,
        scan_run_id: str | None = None,
    ) -> Delta:
        """Merge a freshly built graph into the store and return the delta.

        ``scopes`` is every scope the run attempted; ``failed_scopes`` those that
        errored. The sweep runs over ``scopes - failed_scopes``: a scope we could not
        read tells us nothing about whether its resources still exist, and deleting
        them on an AccessDenied would turn a permissions problem into data loss.
        """
        sweepable = [s for s in scopes if s not in set(failed_scopes)]
        delta = Delta(run_id=run_id)

        with self.con:  # one transaction: a half-applied run is never visible
            self.con.execute(
                "INSERT OR REPLACE INTO runs "
                "(run_id, scan_run_id, started_at, provider, adapter, mode, scopes_json,"
                " scopes_ok, scopes_all) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    run_id, scan_run_id, started_at, provider, adapter, mode,
                    json.dumps(sorted(sweepable)), len(sweepable), len(scopes),
                ),
            )
            self._apply_nodes(node_rows, run_id, delta)
            self._apply_edges(edge_rows, run_id, delta)
            self._sweep(sweepable, run_id, delta)
            self.con.execute(
                "UPDATE runs SET nodes=?, edges=?, added=?, changed=?, removed=? WHERE run_id=?",
                (
                    len(node_rows), len(edge_rows),
                    delta.added, delta.changed, delta.removed, run_id,
                ),
            )
        return delta

    def _apply_nodes(
        self, rows: Sequence[dict[str, Any]], run_id: str, delta: Delta
    ) -> None:
        known = {
            r["node_id"]: (r["content_hash"], r["first_seen_run"])
            for r in self.con.execute("SELECT node_id, content_hash, first_seen_run FROM nodes")
        }
        for row in rows:
            nid, chash = row["node_id"], row["content_hash"]
            prev = known.get(nid)
            if prev is None:
                delta.added_nodes.append(nid)
                first_seen, changed_run = run_id, run_id
            elif prev[0] != chash:
                delta.changed_nodes.append(nid)
                first_seen, changed_run = prev[1], run_id
            else:
                delta.unchanged_nodes += 1
                # Touch last_seen_run only. Rewriting the whole row would be correct
                # but pointless work on the common case, which is "nothing changed".
                self.con.execute(
                    "UPDATE nodes SET last_seen_run=? WHERE node_id=?", (run_id, nid)
                )
                continue

            self._write_node(row, run_id, first_seen, changed_run)
            self._queue(delta, "node", nid, "upsert", row)

    def _write_node(
        self, row: dict[str, Any], run_id: str, first_seen: str, changed_run: str
    ) -> None:
        scope = f"{row['provider']}/{row['tenant_id']}/{normalize_region(row.get('region'))}"
        values = {
            **row,
            "kinds": json.dumps(row.get("kinds") or []),
            "facets": json.dumps(row.get("facets") or []),
            "layers": json.dumps(row.get("layers") or []),
            "tags": json.dumps(row.get("tags") or {}, sort_keys=True),
            "props": json.dumps(row.get("props") or {}, sort_keys=True, default=str),
            "adapters": json.dumps(row.get("adapters") or []),
            "observed_only": int(bool(row.get("observed_only"))),
            "scope": scope,
            "first_seen_run": first_seen,
            "last_seen_run": run_id,
            "changed_run": changed_run,
        }
        self.con.execute(
            f"INSERT OR REPLACE INTO nodes ({','.join(_NODE_COLS)}) "
            f"VALUES ({','.join('?' * len(_NODE_COLS))})",
            [values.get(c) for c in _NODE_COLS],
        )
        nid = row["node_id"]
        self.con.execute("DELETE FROM node_layers WHERE node_id=?", (nid,))
        self.con.executemany(
            "INSERT OR IGNORE INTO node_layers (node_id, layer) VALUES (?,?)",
            [(nid, layer) for layer in (row.get("layers") or [])],
        )
        self.con.execute("DELETE FROM nodes_fts WHERE node_id=?", (nid,))
        self.con.execute(
            "INSERT INTO nodes_fts (node_id, name, native_type, kind, tags) VALUES (?,?,?,?,?)",
            (
                nid,
                row.get("name") or "",
                row.get("native_type") or "",
                row.get("kind") or "",
                " ".join(f"{k}={v}" for k, v in sorted((row.get("tags") or {}).items())),
            ),
        )

    def _apply_edges(
        self, rows: Sequence[dict[str, Any]], run_id: str, delta: Delta
    ) -> None:
        known = {
            r["edge_id"]: (r["content_hash"], r["first_seen_run"])
            for r in self.con.execute("SELECT edge_id, content_hash, first_seen_run FROM edges")
        }
        for row in rows:
            eid, chash = row["edge_id"], row["content_hash"]
            prev = known.get(eid)
            if prev is None:
                delta.added_edges.append(eid)
                first_seen, changed_run = run_id, run_id
            elif prev[0] != chash:
                delta.changed_edges.append(eid)
                first_seen, changed_run = prev[1], run_id
            else:
                delta.unchanged_edges += 1
                self.con.execute(
                    "UPDATE edges SET last_seen_run=? WHERE edge_id=?", (run_id, eid)
                )
                continue

            self._write_edge(row, run_id, first_seen, changed_run)
            self._queue(delta, "edge", eid, "upsert", row)

    def _write_edge(
        self, row: dict[str, Any], run_id: str, first_seen: str, changed_run: str
    ) -> None:
        # An edge is swept with its SOURCE endpoint's scope: the source is the
        # resource whose payload declared the relationship, so that is the scope
        # whose re-scan can legitimately conclude the relationship is gone.
        scope = (
            f"{row['from_provider']}/{row['from_tenant']}/"
            f"{normalize_region(row['from_region'])}"
        )
        values = {
            **row,
            "layers": json.dumps(row.get("layers") or []),
            "adapters": json.dumps(row.get("adapters") or []),
            **{
                k: int(bool(row.get(k)))
                for k in (
                    "symmetric", "structural", "direction_inferred",
                    "crosses_tenant", "crosses_region", "crosses_provider",
                )
            },
            "scope": scope,
            "first_seen_run": first_seen,
            "last_seen_run": run_id,
            "changed_run": changed_run,
        }
        self.con.execute(
            f"INSERT OR REPLACE INTO edges ({','.join(_EDGE_COLS)}) "
            f"VALUES ({','.join('?' * len(_EDGE_COLS))})",
            [values.get(c) for c in _EDGE_COLS],
        )
        eid = row["edge_id"]
        self.con.execute("DELETE FROM edge_layers WHERE edge_id=?", (eid,))
        self.con.executemany(
            "INSERT OR IGNORE INTO edge_layers (edge_id, layer) VALUES (?,?)",
            [(eid, layer) for layer in (row.get("layers") or [])],
        )

    def _sweep(self, sweepable: Sequence[str], run_id: str, delta: Delta) -> None:
        """Remove rows in the scanned scopes that this run did not see.

        Scope-limited, so scanning one account never deletes another's. Rows outside
        ``sweepable`` are left exactly as they were - which is the honest state: this
        run says nothing about them.
        """
        if not sweepable:
            return
        marks = ",".join("?" * len(sweepable))
        params = [*sweepable, run_id]

        gone_nodes = [
            r["node_id"]
            for r in self.con.execute(
                f"SELECT node_id FROM nodes WHERE scope IN ({marks}) AND last_seen_run <> ?",
                params,
            )
        ]
        gone_edges = [
            r["edge_id"]
            for r in self.con.execute(
                f"SELECT edge_id FROM edges WHERE scope IN ({marks}) AND last_seen_run <> ?",
                params,
            )
        ]
        for eid in gone_edges:
            delta.removed_edges.append(eid)
            self._queue(delta, "edge", eid, "remove", None)
        for nid in gone_nodes:
            delta.removed_nodes.append(nid)
            self._queue(delta, "node", nid, "remove", None)

        self.con.executemany("DELETE FROM edge_layers WHERE edge_id=?", [(e,) for e in gone_edges])
        self.con.executemany("DELETE FROM edges WHERE edge_id=?", [(e,) for e in gone_edges])
        self.con.executemany("DELETE FROM node_layers WHERE node_id=?", [(n,) for n in gone_nodes])
        self.con.executemany("DELETE FROM nodes_fts WHERE node_id=?", [(n,) for n in gone_nodes])
        self.con.executemany("DELETE FROM nodes WHERE node_id=?", [(n,) for n in gone_nodes])

    def _queue(
        self, delta: Delta, entity: str, id_: str, op: str, body: dict[str, Any] | None
    ) -> None:
        """Enqueue one change for the central sink.

        ``INSERT OR REPLACE`` collapses repeated changes to the same id between
        pushes into the latest state, which is what makes the queue bounded by the
        estate rather than by how many times you scanned it.
        """
        self.con.execute(
            "INSERT OR REPLACE INTO pending (entity, id, op, run_id, body) VALUES (?,?,?,?,?)",
            (
                entity,
                id_,
                op,
                delta.run_id,
                json.dumps(body, sort_keys=True, default=str) if body is not None else None,
            ),
        )

    def record_tenants(self, tenants: Iterable[Tenant]) -> None:
        with self.con:
            for t in tenants:
                self.con.execute(
                    "INSERT OR REPLACE INTO tenants "
                    "(provider, tenant_id, name, org_path, org_root, status) VALUES (?,?,?,?,?,?)",
                    (
                        t.provider, t.tenant_id, t.name,
                        json.dumps(list(t.parent_path)), t.org_root, t.status,
                    ),
                )

    def record_coverage(self, run_id: str, coverage: Coverage) -> None:
        rows: list[tuple[str, str, str, int]] = []
        for bucket in (
            "unmapped_types", "unmapped_rels", "unmapped_status", "dangling_refs", "self_edges",
        ):
            for key, n in getattr(coverage, bucket).items():
                rows.append((run_id, bucket, key, n))
        for scope, err in coverage.failed_scopes.items():
            # Stored with n=1: the value that matters is the error text, kept in `key`
            # so a failed scope shows up in the same report as an unmapped type.
            rows.append((run_id, "failed_scopes", f"{scope}: {err}", 1))
        with self.con:
            self.con.execute("DELETE FROM coverage WHERE run_id=?", (run_id,))
            self.con.executemany(
                "INSERT OR REPLACE INTO coverage (run_id, bucket, key, n) VALUES (?,?,?,?)", rows
            )

    # -- sink queue ---------------------------------------------------------

    def pending(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Queued changes, oldest run first, in a shape a sink can post directly."""
        sql = "SELECT entity, id, op, run_id, body FROM pending ORDER BY run_id, entity, id"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [
            {
                "entity": r["entity"],
                "id": r["id"],
                "op": r["op"],
                "run_id": r["run_id"],
                "body": json.loads(r["body"]) if r["body"] else None,
            }
            for r in self.con.execute(sql)
        ]

    def pending_count(self) -> int:
        return int(self.con.execute("SELECT count(*) FROM pending").fetchone()[0])

    def clear_pending(self, items: Sequence[dict[str, Any]], run_id: str, sink: str) -> None:
        """Drop the exact items a push confirmed, and stamp the run as pushed.

        Deleting only the confirmed items (rather than the whole table) is what makes
        a partial push safe: anything the sink did not acknowledge is still queued.
        """
        with self.con:
            self.con.executemany(
                "DELETE FROM pending WHERE entity=? AND id=?",
                [(i["entity"], i["id"]) for i in items],
            )
            self.con.execute(
                "UPDATE runs SET pushed_at=datetime('now'), sink=? WHERE run_id=?", (sink, run_id)
            )

    # -- read path ----------------------------------------------------------

    def query(self, sql: str, params: Sequence[Any] = ()) -> tuple[list[str], list[tuple]]:
        cur = self.con.execute(sql, params)
        cols = [d[0] for d in cur.description] if cur.description else []
        return cols, cur.fetchall()

    def stats(self) -> dict[str, Any]:
        one = lambda sql, p=(): self.con.execute(sql, p).fetchone()[0]  # noqa: E731
        return {
            "nodes": one("SELECT count(*) FROM nodes"),
            "edges": one("SELECT count(*) FROM edges"),
            "providers": one("SELECT count(DISTINCT provider) FROM nodes WHERE provider<>'topo'"),
            "tenants": one("SELECT count(DISTINCT tenant_id) FROM nodes WHERE provider<>'topo'"),
            "regions": one("SELECT count(DISTINCT region) FROM nodes WHERE provider<>'topo'"),
            "observed_only_nodes": one("SELECT count(*) FROM nodes WHERE observed_only"),
            "cross_tenant_edges": one(
                "SELECT count(*) FROM edges WHERE crosses_tenant AND NOT structural"
            ),
            "cross_region_edges": one(
                "SELECT count(*) FROM edges WHERE crosses_region AND NOT structural"
            ),
            "cross_provider_edges": one(
                "SELECT count(*) FROM edges WHERE crosses_provider AND NOT structural"
            ),
            "isolated_nodes": one(
                "SELECT count(*) FROM nodes n WHERE NOT EXISTS "
                "(SELECT 1 FROM edges e WHERE e.from_id=n.node_id OR e.to_id=n.node_id)"
            ),
            "pending": self.pending_count(),
        }

    def layer_stats(self) -> dict[str, dict[str, int]]:
        """Per-layer node/edge counts, straight off the normalized layer tables."""
        nodes = dict(
            self.con.execute("SELECT layer, count(*) FROM node_layers GROUP BY layer").fetchall()
        )
        edges = dict(
            self.con.execute("SELECT layer, count(*) FROM edge_layers GROUP BY layer").fetchall()
        )
        return {
            layer: {"nodes": int(nodes.get(layer, 0)), "edges": int(edges.get(layer, 0))}
            for layer in LAYERS
        }

    def last_run(self) -> dict[str, Any] | None:
        row = self.con.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def runs(self, limit: int = 10) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self.con.execute(
                "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)
            )
        ]

    def coverage(self, run_id: str | None = None) -> dict[str, dict[str, int]]:
        """Coverage for one run, defaulting to the most recent."""
        if run_id is None:
            last = self.last_run()
            if last is None:
                return {}
            run_id = last["run_id"]
        out: dict[str, dict[str, int]] = {}
        for r in self.con.execute(
            "SELECT bucket, key, n FROM coverage WHERE run_id=? ORDER BY bucket, n DESC, key",
            (run_id,),
        ):
            out.setdefault(r["bucket"], {})[r["key"]] = r["n"]
        return out

    def search(self, text: str, limit: int = 25) -> list[dict[str, Any]]:
        """Full-text lookup over name / type / kind / tags.

        Two things the query string needs, both learned the hard way:

        **Quoted.** An ARN or a resource id contains ``:`` and ``-``, which FTS5 reads
        as operators — it would raise a syntax error on the most obvious input a user
        could type.

        **Prefixed.** The tokenizer treats ``-_.:/`` as token CHARACTERS so that
        ``checkout-api-1`` stays one searchable token rather than three. The cost is
        that an exact-phrase query for ``checkout-api`` matches nothing, because no
        token equals it. A trailing ``*`` makes it a prefix query, which is what
        someone typing a partial resource name means.
        """
        phrase = '"' + text.replace('"', '""') + '"*'
        return [
            dict(r)
            for r in self.con.execute(
                "SELECT n.node_id, n.kind, n.native_type, n.name, n.provider, n.tenant_id, "
                "       n.region, n.layers, n.observed_only "
                "FROM nodes_fts f JOIN nodes n ON n.node_id = f.node_id "
                "WHERE nodes_fts MATCH ? ORDER BY rank LIMIT ?",
                (phrase, limit),
            )
        ]

    def node_rows(self, layer: str | None = None) -> list[dict[str, Any]]:
        if layer:
            sql = (
                "SELECT n.* FROM nodes n JOIN node_layers l ON l.node_id=n.node_id "
                "WHERE l.layer=? ORDER BY n.node_id"
            )
            rows = self.con.execute(sql, (layer,))
        else:
            rows = self.con.execute("SELECT * FROM nodes ORDER BY node_id")
        return [_decode(dict(r), ("kinds", "facets", "layers", "tags", "props", "adapters"))
                for r in rows]

    def edge_rows(self, layer: str | None = None) -> list[dict[str, Any]]:
        if layer:
            sql = (
                "SELECT e.* FROM edges e JOIN edge_layers l ON l.edge_id=e.edge_id "
                "WHERE l.layer=? ORDER BY e.edge_id"
            )
            rows = self.con.execute(sql, (layer,))
        else:
            rows = self.con.execute("SELECT * FROM edges ORDER BY edge_id")
        return [_decode(dict(r), ("layers", "adapters")) for r in rows]


#: Columns stored as INTEGER because SQLite has no boolean type. Restored to real
#: bools on the way out so a renderer prints "yes" and a Parquet export declares
#: BOOLEAN — otherwise the exported schema disagrees with the Athena DDL we print.
_BOOL_COLS = frozenset(
    {
        "observed_only",
        "symmetric",
        "structural",
        "direction_inferred",
        "crosses_tenant",
        "crosses_region",
        "crosses_provider",
    }
)


def _decode(row: dict[str, Any], json_cols: Sequence[str]) -> dict[str, Any]:
    """Turn the stored text/integer columns back into Python values."""
    for col in _BOOL_COLS & row.keys():
        row[col] = bool(row[col])
    for col in json_cols:
        raw = row.get(col)
        if isinstance(raw, str):
            try:
                row[col] = json.loads(raw)
            except ValueError:
                row[col] = None
    return row


def open_store(path: str, multithreaded: bool = False) -> Store:
    """Open (creating if needed) the store at ``path``.

    Refuses a database written by a newer schema version rather than reading its
    columns under today's assumptions - a wrong answer from an inventory tool is
    worse than a refusal to answer.

    ``multithreaded=True`` relaxes sqlite3's same-thread check, which a threaded reader
    such as the web UI needs: every request lands on a different worker thread, and the
    default raises ``ProgrammingError`` on the first one. The caller becomes responsible
    for serializing access - :func:`topo.web.serve` holds a lock - so this stays off by
    default rather than quietly removing a guard the write path relies on.
    """
    con = sqlite3.connect(path, check_same_thread=not multithreaded)
    con.executescript(SCHEMA)

    # Additive migrations for a database created by an earlier version. CREATE TABLE IF
    # NOT EXISTS leaves an existing table alone, so a new column has to be added here or
    # every insert against an old workspace fails.
    for table, column, ddl in MIGRATIONS:
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if column not in have:
            con.execute(ddl)
    con.commit()
    row = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is None or int(row[0]) < SCHEMA_VERSION:
        con.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        con.commit()
    elif int(row[0]) > SCHEMA_VERSION:
        con.close()
        raise SystemExit(
            f"{path} was written by schema v{row[0]}; this build understands v{SCHEMA_VERSION}. "
            f"Upgrade topo, or start a fresh workspace."
        )
    return Store(con)
