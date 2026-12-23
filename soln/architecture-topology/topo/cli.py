"""topo — cross-cloud topology as a local graph, in four layers.

    topo init                    create .topo/, scan, build          (one command)
    topo sync                    re-scan, rebuild, report the delta
    topo sync --push             ... and send the delta to the central sink
    topo status                  what is in the graph, and what is pending
    topo layers                  per-layer census
    topo view <layer>            architecture | network | application | security
    topo show <text>             one resource's neighbourhood
    topo find <text>             full-text search
    topo query [name]            named SQL packs
    topo coverage                what the abstraction could not map
    topo export --format ...     jsonl | csv | mermaid | parquet

``scan`` and ``build`` are also available separately: scan is the only stage that
touches a cloud, and its raw output is immutable, so iterating on the mapping tables
is a ``build`` away — offline, in seconds.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any

from topo import config, export, pipeline, sink, view
from topo.model.taxonomy import LAYERS
from topo.providers.base import collect, new_run_id
from topo.queries import LAYER_AWARE, QUERIES, QUERY_ARGS
from topo.store import Store, open_store

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def make_provider(name: str, run_id: str, options: dict[str, Any]):
    """Construct an adapter. Import is lazy so an unused cloud's SDK is not required."""
    if name == "fixture":
        from topo.providers.fixture import FixtureProvider

        return FixtureProvider(run_id=run_id, path=options.get("fixture"))
    if name == "aws":
        from topo.providers.aws_config import AwsConfigProvider

        return AwsConfigProvider(
            run_id=run_id,
            aggregator=options.get("aggregator"),
            region=options.get("region"),
            regions=options.get("regions"),
            profile=options.get("profile"),
            assume_role=options.get("assume_role"),
            external_id=options.get("external_id"),
        )
    raise SystemExit(f"unknown provider '{name}' (choose: fixture, aws)")


def table(cols: list[str], rows: list[tuple[Any, ...]]) -> str:
    """Fixed-width table sized to its widest cell."""
    if not cols:
        return ""
    widths = [max([len(c)] + [len(fmt(r[i])) for r in rows]) for i, c in enumerate(cols)]
    out = [
        "  ".join(c.ljust(w) for c, w in zip(cols, widths, strict=True)),
        "  ".join("-" * w for w in widths),
    ]
    out.extend(
        "  ".join(fmt(v).ljust(w) for v, w in zip(r, widths, strict=True)) for r in rows
    )
    return "\n".join(out)


def fmt(v: Any) -> str:
    if v is None:
        return "-"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, (list, tuple)):
        return ",".join(str(x) for x in v)
    return str(v)


def check_layer(name: str | None) -> str | None:
    if name is None:
        return None
    if name not in LAYERS:
        raise SystemExit(f"unknown layer '{name}' (choose: {', '.join(LAYERS)})")
    return name


def opened(args: argparse.Namespace) -> tuple[config.Workspace, Store]:
    ws = config.require(getattr(args, "dir", None))
    if not os.path.exists(ws.db_path):
        raise SystemExit(f"no graph at {ws.db_path} — run `topo build` first")
    return ws, open_store(ws.db_path)


# ---------------------------------------------------------------------------
# stages
# ---------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    """Create the workspace and produce a graph in one step.

    Doing both is a deliberate borrowing from codegraph's `init`: a tool that leaves
    you with an empty directory and a second command to discover has just moved the
    setup cost rather than removing it.
    """
    ws = config.create(args.dir)
    cfg = ws.load()
    cfg.provider = args.provider or cfg.provider
    for key in (
        "aggregator", "region", "regions", "profile", "assume_role", "external_id", "fixture"
    ):
        val = getattr(args, key, None)
        if val:
            cfg.options[key] = val
    if args.sink_url:
        cfg.sink = {**cfg.sink, "kind": "http", "url": args.sink_url}
    ws.save(cfg)

    print(f"workspace  {ws.root}")
    print(f"provider   {cfg.provider}")
    print(f"sink       {cfg.sink.get('url') or 'local only'}\n")
    if args.no_scan:
        print("run `topo sync` when you are ready to collect")
        return 0
    rc = _scan(ws, cfg, quiet=False)
    return rc or _build(ws, cfg, push=False, quiet=False)


def cmd_scan(args: argparse.Namespace) -> int:
    ws = config.require(args.dir)
    return _scan(ws, ws.load(), quiet=args.quiet)


def _scan(ws: config.Workspace, cfg: config.Config, quiet: bool) -> int:
    """Collect raw provider data. The ONLY stage that needs credentials."""
    run_id = new_run_id()
    provider = make_provider(cfg.provider, run_id, cfg.options)
    results = collect(provider, run_id)
    tenants = list(provider.tenants())
    pipeline.write_raw(ws.raw_dir, results, tenants, run_id)

    ok = sum(1 for r in results if r.ok)
    print(f"scan {run_id}: {ok}/{len(results)} scopes ok, "
          f"{sum(len(r.resources) for r in results)} resources, "
          f"{sum(len(r.edges) for r in results)} relations")

    if not quiet:
        # Per-scope counts, because a scope that SUCCEEDED with zero resources is
        # otherwise indistinguishable from one that collected thousands — and the
        # difference usually means a prerequisite is missing there (no Config recorder
        # in that account/region), not that the account is empty.
        print("\n  scope                                    resources  relations")
        for r in sorted(results, key=lambda r: r.scope):
            mark = " " if r.ok else "!"
            note = "" if r.resources or not r.ok else "   <- nothing recorded here"
            print(f"  {mark}{r.scope:<38} {len(r.resources):>9}  {len(r.edges):>9}{note}")
    for r in results:
        if not r.ok:
            print(f"  FAILED {r.scope}: {r.error}", file=sys.stderr)
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    ws = config.require(args.dir)
    return _build(ws, ws.load(), push=False, quiet=args.quiet)


def _build(ws: config.Workspace, cfg: config.Config, push: bool, quiet: bool) -> int:
    """Canonicalize the raw tier into the store, then report the delta."""
    if not os.path.isdir(ws.raw_dir) or not os.listdir(ws.raw_dir):
        raise SystemExit(f"no raw data at {ws.raw_dir} — run `topo scan` first")

    try:
        grouping = pipeline.resolve_grouping(cfg.grouping, cfg.grouping_keys)
    except ValueError as e:
        raise SystemExit(str(e)) from e

    results, tenants = pipeline.read_raw(ws.raw_dir)
    man = pipeline.manifest(ws.raw_dir)
    graph = pipeline.build_graph(results, tenants, grouping)

    with config.single_writer(ws), open_store(ws.db_path) as store:
        store.record_tenants(tenants)
        # A fresh id per BUILD, not the scan's. Reusing the scan id made the delete sweep
        # a no-op on rebuild — rows from the previous build of the same scan already
        # carried that id, so a rebuild producing fewer rows kept the surplus forever.
        # Iterating on the mapping tables is exactly a rebuild, so this mattered.
        run_id = new_run_id()
        delta = store.apply(
            graph.node_rows(),
            graph.edge_rows(),
            run_id=run_id,
            started_at=config.utc_now(),
            scopes=man.get("scopes") or [r.scope for r in results],
            failed_scopes=man.get("failed_scopes") or [],
            provider=cfg.provider,
            mode=str(cfg.options.get("aggregator") and "aggregated" or "local"),
            scan_run_id=man.get("run_id"),
        )
        store.record_coverage(run_id, graph.coverage)

        stats = store.stats()
        print(f"\ngraph: {stats['nodes']} nodes, {stats['edges']} edges")
        print(f"  accounts / clouds    : {stats['tenants']} / {stats['providers']}")
        print(f"  cross-account edges  : {stats['cross_tenant_edges']}")
        print(f"  cross-region edges   : {stats['cross_region_edges']}")
        print(f"  cross-cloud edges    : {stats['cross_provider_edges']}")
        print(f"  observed-only nodes  : {stats['observed_only_nodes']}  (refs outside the scan)")
        if not quiet:
            print()
            _print_layers(store)
        print(f"\ndelta: +{delta.added} ~{delta.changed} -{delta.removed} "
              f"({delta.unchanged_nodes + delta.unchanged_edges} unchanged)")
        if not graph.coverage.is_clean():
            print("NOTE: coverage gaps exist — run `topo coverage`")

        if push:
            return _push(ws, cfg, store, run_id)
        if delta.added or delta.changed or delta.removed:
            print(f"      {store.pending_count()} change(s) queued — `topo push` to send")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    """Scan + build + delta, optionally pushing. The one command for day-to-day use.

    ``--watch`` polls on an interval. A cloud has no filesystem event to subscribe to,
    so polling is the honest analogue of a file watcher — and saying so beats implying
    the graph updates itself.
    """
    ws = config.require(args.dir)
    cfg = ws.load()

    while True:
        rc = _scan(ws, cfg, quiet=args.quiet) or _build(ws, cfg, push=args.push, quiet=args.quiet)
        if not args.watch:
            return rc
        print(f"\n-- sleeping {args.interval}s (ctrl-c to stop) --\n")
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            return 0


def cmd_push(args: argparse.Namespace) -> int:
    ws, store = opened(args)
    with store:
        cfg = ws.load()
        last = store.last_run()
        return _push(ws, cfg, store, last["run_id"] if last else "manual")


def _push(ws: config.Workspace, cfg: config.Config, store: Store, run_id: str) -> int:
    """Send queued changes to the central sink and clear only what it confirmed."""
    items = store.pending()
    if not items:
        print("nothing to push — the sink is up to date")
        return 0

    target = sink.build(cfg.sink, ws.export_dir)
    confirmed = target.push(items, run_id)
    store.clear_pending(confirmed, run_id, target.name)
    print(f"pushed {len(confirmed)}/{len(items)} change(s) to {target.name}")
    if len(confirmed) < len(items):
        print(f"  {len(items) - len(confirmed)} still queued — retry with `topo push`")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    _ws, store = opened(args)
    with store:
        stats = store.stats()
        last = store.last_run()
        print("GRAPH")
        for k, v in stats.items():
            print(f"  {k:<22} {v}")
        print()
        _print_layers(store)
        if last:
            print("\nLAST RUN")
            for k in ("run_id", "started_at", "provider", "mode", "scopes_ok", "scopes_all",
                      "added", "changed", "removed", "pushed_at", "sink"):
                print(f"  {k:<22} {fmt(last.get(k))}")
        pending = stats["pending"]
        if pending:
            print(f"\n{pending} change(s) queued for the sink — `topo push` to send")
        cov = store.coverage()
        gaps = {k: len(v) for k, v in cov.items() if v}
        if gaps:
            print(f"\ncoverage gaps: {gaps} — `topo coverage` for detail")
    return 0


def _print_layers(store: Store) -> None:
    print("LAYERS")
    for layer, counts in store.layer_stats().items():
        print(f"  {layer:<14} {counts['nodes']:>7} nodes  {counts['edges']:>7} edges")


def cmd_layers(args: argparse.Namespace) -> int:
    _ws, store = opened(args)
    with store:
        cols, rows = store.query(QUERIES["layer_census"])
        print(table(cols, rows))
    return 0


def cmd_view(args: argparse.Namespace) -> int:
    """Render one layer's induced subgraph."""
    layer = check_layer(args.layer)
    _ws, store = opened(args)
    with store:
        if args.schema:
            triples = view.schema(store.node_rows(), store.edge_rows(layer), layer, args.min_count)
            out = view.schema_mermaid(triples, layer) if args.mermaid else view.render_schema(
                triples, layer
            )
        else:
            sg = view.by_layer(
                store.node_rows(),
                store.edge_rows(),
                layer,
                tenant=args.tenant,
                kind=args.kind,
                max_nodes=args.max_nodes,
            )
            out = view.render_mermaid(sg) if args.mermaid else view.render_text(sg)
    return _emit(args, out, f"{layer}{'-schema' if args.schema else ''}")


def cmd_show(args: argparse.Namespace) -> int:
    """One resource's neighbourhood, as a tree or a diagram."""
    layer = check_layer(args.layer)
    _ws, store = opened(args)
    with store:
        nodes = store.node_rows()
        root = _resolve_target(store, nodes, args.target, args.kind)
        sg = view.neighbourhood(
            nodes, store.edge_rows(), root, depth=args.depth, layer=layer,
            max_nodes=args.max_nodes,
        )
        out = view.render_mermaid(sg) if args.mermaid else view.render_tree(sg, root)
    return _emit(args, out, f"show-{_slug(args.target)}")


def _resolve_target(
    store: Store, nodes: list[dict[str, Any]], target: str, kind: str | None
) -> str:
    """Turn a user-typed string into one node id, or fail with the candidates listed.

    Resolution order: exact node id, then a unique exact NAME, then a unique prefix
    match. Anything else is reported as ambiguous rather than resolved by taking the
    first hit — silently showing the wrong resource's blast radius is a worse outcome
    than asking for a second command.

    The exact-name step is checked explicitly rather than trusting the search to rank
    it first. Search is a prefix query scored by FTS5 ``rank``, which optimizes for
    relevance across several columns and makes no promise that an exact name beats a
    longer partial one.
    """
    ids = {n["node_id"] for n in nodes}
    if target in ids:
        return target

    hits = [h for h in store.search(target, limit=25) if not kind or h["kind"] == kind]
    if not hits:
        raise SystemExit(f"no resource matching '{target}' — try `topo find {target}`")

    exact = [h for h in hits if h["name"] == target]
    if len(exact) == 1:
        return exact[0]["node_id"]
    candidates = exact or hits
    if len(candidates) > 1:
        print(f"'{target}' matches {len(candidates)} resources:", file=sys.stderr)
        for h in candidates[:10]:
            print(f"  [{h['kind']}] {h['name']}  {h['node_id']}", file=sys.stderr)
        raise SystemExit("narrow it with --kind, or pass a full node id")
    return candidates[0]["node_id"]


def cmd_path(args: argparse.Namespace) -> int:
    """Shortest dependency paths between two resources.

    Containers are reached but not transited by default, so a reported path is a real
    chain rather than "both of these live in the same VPC" — see
    ``taxonomy.CONTAINER_KINDS``. ``--through-containers`` asks the looser question.
    """
    layer = check_layer(args.layer)
    _ws, store = opened(args)
    with store:
        nodes = store.node_rows()
        src = _resolve_target(store, nodes, args.source, args.kind)
        dst = _resolve_target(store, nodes, args.target, args.to_kind)
        found = view.paths(
            nodes,
            store.edge_rows(),
            src,
            dst,
            max_hops=args.max_hops,
            limit=args.limit,
            layer=layer,
            through_containers=args.through_containers,
        )
        index = {n["node_id"]: n for n in nodes}
        out = view.render_paths(found, index[src], index[dst])
    print(out)
    return 0 if found else 1


def cmd_find(args: argparse.Namespace) -> int:
    _ws, store = opened(args)
    with store:
        hits = store.search(args.text, limit=args.limit)
        if not hits:
            print(f"no match for '{args.text}'")
            return 1
        rows = [
            (h["kind"], h["name"], h["tenant_id"], h["region"],
             ",".join(json.loads(h["layers"] or "[]")), h["node_id"])
            for h in hits
        ]
        print(table(["kind", "name", "account", "region", "layers", "node_id"], rows))
        print(f"\n({len(rows)} of max {args.limit})")
    return 0


def cmd_query(args: argparse.Namespace) -> int:
    layer = check_layer(args.layer)
    if args.name not in QUERIES:
        print("available queries:", file=sys.stderr)
        for q in sorted(QUERIES):
            need = QUERY_ARGS.get(q, ())
            tag = " [--layer]" if q in LAYER_AWARE else ""
            print(f"  {q}{' <' + ','.join(need) + '>' if need else ''}{tag}", file=sys.stderr)
        return 2

    needed = QUERY_ARGS.get(args.name, ())
    if len(args.arg) != len(needed):
        raise SystemExit(f"query '{args.name}' needs args: {', '.join(needed) or '(none)'}")
    if layer and args.name not in LAYER_AWARE:
        raise SystemExit(f"query '{args.name}' does not take --layer")

    params: dict[str, Any] = dict(zip(needed, args.arg, strict=True))
    if args.name in LAYER_AWARE:
        params["layer"] = layer

    _ws, store = opened(args)
    with store:
        cols, rows = store.query(QUERIES[args.name], params)
        if args.json:
            print(json.dumps(
                [dict(zip(cols, r, strict=True)) for r in rows], default=str, indent=2
            ))
        else:
            print(table(cols, rows))
            print(f"\n({len(rows)} rows)")
    return 0


def cmd_coverage(args: argparse.Namespace) -> int:
    """What the abstraction could NOT map. Read this before trusting the graph."""
    _ws, store = opened(args)
    with store:
        cov = store.coverage()
        print("COVERAGE — what the abstraction could not map\n")
        for bucket, label in (
            ("unmapped_types", "native types with no kind mapping (-> Unknown)"),
            ("unmapped_rels", "relationships with no canonical rel (-> RELATED_TO)"),
            ("unmapped_status", "status values with no canonical form (-> NULL)"),
            ("dangling_refs", "references outside the scanned estate (-> observed_only)"),
            ("self_edges", "relationships a resource declared to ITSELF (dropped)"),
            ("failed_scopes", "scopes that errored (NOT swept: their rows are kept)"),
        ):
            items = cov.get(bucket) or {}
            print(f"{label}: {len(items)}")
            for k, n in list(items.items())[:20]:
                print(f"    {n:>6}  {k}")
            if not items:
                print("       (none)")
            print()
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    ws, store = opened(args)
    with store:
        layer = check_layer(args.layer)
        nodes, edges = store.node_rows(layer), store.edge_rows(layer)
        out_dir = args.out or os.path.join(ws.export_dir, args.format)
        written: dict[str, str] = {}

        if args.format == "jsonl":
            written["nodes.jsonl"] = export.write_jsonl(nodes, os.path.join(out_dir, "nodes.jsonl"))
            written["edges.jsonl"] = export.write_jsonl(edges, os.path.join(out_dir, "edges.jsonl"))
        elif args.format == "csv":
            written["nodes.csv"] = export.write_csv(nodes, os.path.join(out_dir, "nodes.csv"))
            written["edges.csv"] = export.write_csv(edges, os.path.join(out_dir, "edges.csv"))
        elif args.format == "mermaid":
            written = export.write_mermaid(nodes, edges, out_dir)
        elif args.format == "parquet":
            written = export.write_parquet(nodes, edges, out_dir)
        else:
            raise SystemExit(
                f"unknown format '{args.format}' (choose: {', '.join(export.FORMATS)})"
            )

    for name, path in sorted(written.items()):
        print(f"  {name:<16} {os.path.abspath(path)}")
    if args.format == "parquet":
        print("\nTo register these in Athena:  topo athena-ddl --s3 s3://bucket/prefix")
    return 0


def cmd_athena_ddl(args: argparse.Namespace) -> int:
    print(export.athena_ddl(args.s3))
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    """Browse the graph in a read-only local web UI.

    Reads the store, not ``exports/``: an earlier version served the export directory,
    so a freshly built workspace served an empty listing until you remembered to run
    ``topo export``. Nothing needs generating first now.

    Loopback only, deliberately: this publishes a complete inventory of an estate —
    account ids, ARNs, resource names — and that should not land on every interface.
    """
    from topo import web

    ws = config.require(args.dir)
    if not os.path.exists(ws.db_path):
        raise SystemExit(f"no graph at {ws.db_path} — run `topo build` first")
    # serve() opens its own connection: it needs sqlite3's same-thread check relaxed
    # for the worker threads, and that is not a detail a caller should have to know.
    web.serve(ws.db_path, port=args.port)
    return 0


# ---------------------------------------------------------------------------


def _emit(args: argparse.Namespace, text: str, stem: str) -> int:
    """Print a rendered view, and persist it unless asked not to.

    Persisting by default means a diagram source is always on disk for a ticket or a
    commit without remembering a redirect; the notice goes to stderr so a pipe to a
    file still produces a clean artifact.
    """
    print(text)
    if getattr(args, "no_save", False):
        return 0
    ws = config.require(getattr(args, "dir", None))
    ext = ".mmd" if getattr(args, "mermaid", False) else ".txt"
    path = os.path.join(ws.export_dir, "views", f"{stem}{ext}")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text if text.endswith("\n") else text + "\n")
    print(f"  saved {os.path.abspath(path)}", file=sys.stderr)
    return 0


def _slug(text: str, limit: int = 50) -> str:
    """Filename-safe form of a user string, keeping its distinctive tail.

    The tail matters: ARNs share long prefixes, so truncating from the end would make
    two different resources produce the same filename.
    """
    safe = "".join(c if c.isalnum() or c in "._-" else "-" for c in text).strip("-")
    return safe if len(safe) <= limit else safe[-limit:].lstrip("-")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="topo", description=__doc__.split("\n")[0])
    p.add_argument("-C", "--dir", help="run as if in this directory")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name: str, fn, help_: str):
        sp = sub.add_parser(name, help=help_)
        sp.set_defaults(fn=fn)
        return sp

    i = add("init", cmd_init, "create .topo/, scan and build in one step")
    i.add_argument("--provider", help="fixture | aws  (default fixture: no credentials)")
    i.add_argument("--aggregator", help="AWS Config aggregator name (org-wide mode)")
    i.add_argument("--region", help="AWS region (default: the profile's region)")
    i.add_argument(
        "--regions",
        help="comma-separated regions to sweep, e.g. ap-southeast-1,ap-southeast-7. "
        "One scope each, so a region with no Config recorder shows as its own zero-count "
        "row. Ignored with --aggregator, which already spans its own regions.",
    )
    i.add_argument("--profile", help="AWS profile")
    i.add_argument("--assume-role", help="role to assume per org account, e.g. "
                                         "OrganizationAccountAccessRole")
    i.add_argument("--external-id", help="ExternalId for --assume-role, if required")
    i.add_argument("--fixture", help="alternate fixture YAML path")
    i.add_argument("--sink-url", help="central sink endpoint (omit to stay local-only)")
    i.add_argument("--no-scan", action="store_true", help="create the workspace only")

    s = add("scan", cmd_scan, "collect raw provider data (the only stage touching a cloud)")
    s.add_argument("-q", "--quiet", action="store_true")

    b = add("build", cmd_build, "canonicalize raw -> the local graph (offline)")
    b.add_argument("-q", "--quiet", action="store_true")

    y = add("sync", cmd_sync, "scan + build + report the delta")
    y.add_argument("--push", action="store_true", help="also send the delta to the sink")
    y.add_argument("--watch", action="store_true", help="repeat on an interval")
    y.add_argument("--interval", type=int, default=900, help="seconds between runs (default 900)")
    y.add_argument("-q", "--quiet", action="store_true")

    add("push", cmd_push, "send queued changes to the central sink")
    add("status", cmd_status, "graph counts, layers, last run, pending changes")
    add("layers", cmd_layers, "per-layer census")
    add("coverage", cmd_coverage, "report unmapped types/rels and dangling refs")

    v = add("view", cmd_view, "render one layer's subgraph")
    v.add_argument("layer", choices=LAYERS)
    v.add_argument("--tenant", help="restrict citizens to one account/subscription/project")
    v.add_argument("--kind", help="restrict citizens to one kind")
    v.add_argument("--schema", action="store_true",
                   help="kind-to-kind shape instead of resources: constant size at any scale")
    v.add_argument("--min-count", type=int, default=1, help="--schema: hide rarer patterns")
    v.add_argument("--max-nodes", type=int, default=view.MAX_NODES)
    v.add_argument("--mermaid", action="store_true")
    v.add_argument("--no-save", action="store_true")

    w = add("show", cmd_show, "one resource's neighbourhood")
    w.add_argument("target", help="node id, or a substring of a name")
    w.add_argument("--depth", type=int, default=2)
    w.add_argument("--layer", help="restrict the walk to one layer")
    w.add_argument("--kind", help="disambiguate the target by kind")
    w.add_argument("--max-nodes", type=int, default=view.MAX_NODES)
    w.add_argument("--mermaid", action="store_true")
    w.add_argument("--no-save", action="store_true")

    pa = add("path", cmd_path, "shortest dependency paths between two resources")
    pa.add_argument("source", help="node id, or a substring of a name")
    pa.add_argument("target", help="node id, or a substring of a name")
    pa.add_argument("--max-hops", type=int, default=6)
    pa.add_argument("--limit", type=int, default=5, help="how many paths to report")
    pa.add_argument("--layer", help="restrict to one layer")
    pa.add_argument("--kind", help="disambiguate the source by kind")
    pa.add_argument("--to-kind", help="disambiguate the target by kind")
    pa.add_argument(
        "--through-containers", action="store_true",
        help="also route through VPCs, subnets, stacks and clusters. Finds chains that "
        "exist only by co-location, which is a different and much weaker claim.",
    )

    f = add("find", cmd_find, "full-text search over names, types and tags")
    f.add_argument("text")
    f.add_argument("--limit", type=int, default=25)

    q = add("query", cmd_query, "run a named query pack")
    q.add_argument("name", nargs="?", default="", help="query name (omit to list)")
    q.add_argument("--arg", action="append", default=[], help="positional query argument")
    q.add_argument("--layer", help="restrict to one layer (where the query supports it)")
    q.add_argument("--json", action="store_true")

    e = add("export", cmd_export, "write the graph out")
    e.add_argument("--format", default="jsonl", choices=export.FORMATS)
    e.add_argument("--layer", help="export one layer only")
    e.add_argument("--out", help="output directory (default .topo/exports/<format>)")

    a = add("athena-ddl", cmd_athena_ddl, "print Athena external-table DDL (does not run it)")
    a.add_argument("--s3", required=True, help="s3://bucket/prefix holding the parquet")

    sv = add("serve", cmd_serve, "browse the graph in a read-only local web UI")
    sv.add_argument("--port", type=int, default=8777, help="port, or 0 to let the OS pick")

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
