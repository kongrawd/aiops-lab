"""A minimal read-only web UI over the local store.

Deliberately small and dependency-free: one stdlib HTTP server, a handful of JSON
endpoints, and a single embedded HTML page. No npm, no build step, no CDN.

Three properties, each a decision rather than an accident:

**Reads the store, not the exports.** The previous implementation served
``.topo/exports/`` as a directory listing, so a freshly built workspace served an empty
page until you remembered to run ``topo export``. The UI now queries ``state.db``
directly, so what you see is the graph as it is, and ``serve`` works immediately after
``build``.

**No external assets.** Everything — CSS, JS, the SVG diagram — is inlined and served
from loopback, enforced by a ``Content-Security-Policy`` that forbids outside loads. This
page displays a complete inventory of an estate: account ids, ARNs, resource names. It
must not be able to leak that to a CDN, and it must work with no network at all.

**Read-only, loopback, no surprises.** Only GET is routed; anything else is 405. There is
no filesystem path routing at all — every response is either the embedded page or a
JSON query result — so directory traversal is not a class of bug that can exist here.
"""

from __future__ import annotations

import errno
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from topo import layout, view
from topo.model.taxonomy import LAYERS
from topo.queries import LAYER_AWARE, QUERIES, QUERY_ARGS
from topo.store import Store

#: Cap on nodes drawn in the SVG. The tables are cheap; a diagram stops being READABLE
#: long before the browser struggles, so it is bounded separately, keeps the most
#: connected nodes, and reports what it left out.
#:
#: 60 rather than 120 because cloud topology is hub-and-spoke: one VPC contains fifty
#: things, so a layer holds most of the drawn nodes and the canvas grows straight down.
#: At 120 that was a 3,400px column nobody can read. The selector goes higher for when
#: you want it, and the tables always list everything.
MAX_DIAGRAM_NODES = 60

#: Forbids every external load. Belt and braces with inlining everything: if a future
#: edit adds a CDN link, the browser refuses it rather than quietly phoning out with an
#: estate inventory in the referrer.
#:
#: ``connect-src 'self'`` is REQUIRED, not decorative. Every fetch directive falls back
#: to ``default-src``, so ``'none'`` alone blocks the page's own XHR to /api/* — the
#: browser reports it as a generic "NetworkError when attempting to fetch resource",
#: which looks like a dead server and is in fact the page being denied by its own policy.
#: Restricting to ``'self'`` keeps the guarantee that matters: no origin but this one.
CSP = (
    "default-src 'none'; "
    "connect-src 'self'; "
    "style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; "
    "img-src data:"
)


def api(store: Store, path: str, params: dict[str, list[str]]) -> tuple[int, Any]:
    """Route one API request. Pure with respect to HTTP: takes a path, returns data.

    Separated from the handler so the whole API surface is testable without binding a
    socket.
    """
    q = lambda k, d=None: (params.get(k) or [d])[0]  # noqa: E731

    if path == "/api/status":
        return 200, {
            "stats": store.stats(),
            "layers": store.layer_stats(),
            "last_run": store.last_run(),
            "coverage": {k: len(v) for k, v in store.coverage().items()},
            "layer_names": list(LAYERS),
            "queries": sorted(QUERIES),
            # Populates the account filter. Real estates truncate every layer view, and
            # narrowing to one account is the first thing that makes them readable.
            "tenants": [
                {"provider": r["provider"], "tenant_id": r["tenant_id"], "nodes": r["n"]}
                for r in store.con.execute(
                    "SELECT provider, tenant_id, count(*) n FROM nodes "
                    "WHERE provider <> 'topo' GROUP BY provider, tenant_id ORDER BY n DESC"
                )
            ],
        }

    if path == "/api/view":
        layer = q("layer")
        if layer not in LAYERS:
            return 400, {"error": f"unknown layer '{layer}'", "layers": list(LAYERS)}
        sg = view.by_layer(
            store.node_rows(),
            store.edge_rows(),
            layer,
            tenant=q("tenant") or None,
            kind=q("kind") or None,
            max_nodes=_int(q("max"), view.MAX_NODES),
        )
        return 200, _subgraph(sg, diagram=_int(q("diagram"), MAX_DIAGRAM_NODES, hi=400))

    if path == "/api/schema":
        layer = q("layer") or None
        if layer is not None and layer not in LAYERS:
            return 400, {"error": f"unknown layer '{layer}'"}
        triples = view.schema(store.node_rows(), store.edge_rows(layer), layer)
        return 200, {
            "layer": layer,
            "triples": [
                {"from": a, "rel": r, "to": b, "count": n} for a, r, b, n in triples
            ],
        }

    if path == "/api/search":
        text = q("q") or ""
        if not text.strip():
            return 200, {"hits": []}
        return 200, {"hits": store.search(text, limit=_int(q("limit"), 50))}

    if path == "/api/node":
        node_id = q("id") or ""
        nodes = store.node_rows()
        if not any(n["node_id"] == node_id for n in nodes):
            return 404, {"error": "no such node"}
        sg = view.neighbourhood(
            nodes,
            store.edge_rows(),
            node_id,
            depth=_int(q("depth"), 1, lo=1, hi=4),
            layer=q("layer") if q("layer") in LAYERS else None,
        )
        return 200, {
            "node": next(n for n in nodes if n["node_id"] == node_id),
            **_subgraph(sg),
        }

    if path == "/api/query":
        name = q("name") or ""
        if name not in QUERIES:
            return 400, {"error": f"unknown query '{name}'", "queries": sorted(QUERIES)}
        needed = QUERY_ARGS.get(name, ())
        args = params.get("arg") or []
        if len(args) != len(needed):
            return 400, {"error": f"query '{name}' needs args: {', '.join(needed)}"}
        bind: dict[str, Any] = dict(zip(needed, args, strict=True))
        if name in LAYER_AWARE:
            bind["layer"] = q("layer") if q("layer") in LAYERS else None
        cols, rows = store.query(QUERIES[name], bind)
        return 200, {
            "columns": cols,
            "rows": [list(r) for r in rows],
            "count": len(rows),
        }

    return 404, {"error": "no such endpoint"}


def _subgraph(sg: view.Subgraph, diagram: int | None = None) -> dict[str, Any]:
    """Serialize a Subgraph for the browser, trimming payloads it never renders.

    ``props`` is dropped: it is the verbatim provider payload and can be kilobytes per
    node, which would dominate the response for data the UI does not display.

    When ``diagram`` is given, the geometry is computed HERE and shipped as coordinates.
    The page then only strokes what it is told, so the non-overlap guarantees are the
    ones :mod:`topo.layout` proves in the test suite rather than whatever the browser
    happened to do.
    """
    geometry = (
        layout.layered(list(sg.nodes.values()), sg.edges, cap=diagram).as_dict()
        if diagram
        else None
    )
    return {
        "layout": geometry,
        "title": sg.title,
        "nodes": [
            {
                k: v
                for k, v in n.items()
                if k in (
                    "node_id", "name", "kind", "native_type", "provider", "tenant_id",
                    "region", "status", "layers", "facets", "observed_only", "tags",
                )
            }
            | {
                "boundary": n["node_id"] in sg.boundary,
                # Shortened here, tail-first, so the page never truncates an identifier
                # from the front — see view.fit().
                "label": view.fit(view.label(n), layout.LABEL_CHARS),
            }
            for n in sg.nodes.values()
        ],
        "edges": [
            {
                k: v
                for k, v in e.items()
                if k in (
                    "edge_id", "from_id", "to_id", "rel", "layers", "symmetric",
                    "structural", "direction_inferred", "crosses_tenant",
                    "crosses_region", "crosses_provider",
                )
            }
            for e in sg.edges
        ],
        "truncated": sg.truncated,
        "max_diagram_nodes": MAX_DIAGRAM_NODES,
    }


def _int(value: str | None, default: int, lo: int = 1, hi: int = 5000) -> int:
    """Parse a query-string integer, clamped. A bad value falls back rather than 500s."""
    try:
        return max(lo, min(hi, int(value))) if value is not None else default
    except (TypeError, ValueError):
        return default


def make_handler(store: Store, lock: threading.Lock | None = None):
    """Build the request handler.

    ``lock`` serializes store access. The server is threaded so a browser's parallel
    requests do not queue behind each other at the socket, but one SQLite connection is
    shared, so the queries themselves must not overlap. Reads are fast enough that
    serializing them is imperceptible, and it removes every thread-safety question.
    """
    guard = lock or threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        # Explicit HTTP/1.1 with an accurate Content-Length on every response, so the
        # browser's parallel requests reuse the connection instead of stalling.
        protocol_version = "HTTP/1.1"
        server_version = "topo"

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler's interface
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            if parsed.path.startswith("/api/"):
                try:
                    with guard:
                        status, data = api(store, parsed.path, parse_qs(parsed.query))
                except Exception as e:  # noqa: BLE001 - a failed query must not kill the server
                    status, data = 500, {"error": f"{type(e).__name__}: {e}"}
                body = json.dumps(data, default=str).encode()
                return self._send(status, body, "application/json")
            return self._send(404, b'{"error":"not found"}', "application/json")

        def do_POST(self) -> None:  # noqa: N802
            self._send(405, b'{"error":"read-only"}', "application/json")

        do_PUT = do_DELETE = do_PATCH = do_POST

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            # The graph changes under the UI on every build; a cached response would
            # show a stale estate with no indication it is stale.
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a: Any) -> None:
            pass  # quiet by default; the CLI prints the one line that matters

    return Handler


def serve(db_path: str, port: int = 8777, host: str = "127.0.0.1") -> None:
    """Serve the UI on loopback until interrupted.

    Takes a PATH, not a Store, and opens the connection itself. The server needs a
    connection with sqlite3's same-thread check relaxed, and a caller that passes an
    ordinary Store gets a 500 on every request instead of an error at startup — so the
    requirement is not expressible as something a caller can get wrong.

    Loopback is not configurable. This publishes a complete inventory of an estate, and
    an accidental ``0.0.0.0`` on a laptop in a coffee shop is a different kind of
    mistake from a slow query.
    """
    from topo.store import open_store

    class Server(ThreadingHTTPServer):
        daemon_threads = True  # a hung request must not block ctrl-c
        allow_reuse_address = True

    store = open_store(db_path, multithreaded=True)
    try:
        httpd = Server((host, port), make_handler(store))
    except OSError as e:
        store.close()
        # An already-bound port is the single most likely way to fail here (a previous
        # `topo serve` still running), and it is ordinary user-facing state, not a
        # defect. A stack trace buries that; say what happened and how to proceed.
        if e.errno in (errno.EADDRINUSE, errno.EACCES):
            hint = (
                f"something is already listening on {host}:{port}"
                if e.errno == errno.EADDRINUSE
                else f"not permitted to bind {host}:{port}"
            )
            raise SystemExit(
                f"{hint}.\n"
                f"  - if it is an older `topo serve`, stop that one and retry\n"
                f"  - or pick another port:  topo serve --port 8778\n"
                f"  - or let the OS choose:  topo serve --port 0"
            ) from e
        raise

    with httpd, store:
        actual = httpd.server_address[1]
        print(f"topo UI on http://{host}:{actual}/   (ctrl-c to stop)")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print()


# ---------------------------------------------------------------------------
# the page: one file, no dependencies
# ---------------------------------------------------------------------------

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>topo</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{
  --bg:#0f1115; --panel:#171a21; --line:#272c36; --fg:#e6e8ec; --dim:#9aa3b2;
  --accent:#6ea8fe; --warn:#e0a458; --bad:#e06c75; --ok:#8fbf7f;
  --arch:#6ea8fe; --net:#5ec8c8; --app:#b48ead; --sec:#e0a458;
}
*{box-sizing:border-box}
body{margin:0;font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
     background:var(--bg);color:var(--fg)}
header{display:flex;gap:16px;align-items:baseline;padding:10px 16px;
       border-bottom:1px solid var(--line);background:var(--panel);flex-wrap:wrap}
header h1{font-size:14px;margin:0;letter-spacing:.08em;text-transform:uppercase}
header .meta{color:var(--dim);font-size:12px}
nav{display:flex;gap:4px;padding:8px 16px;border-bottom:1px solid var(--line);flex-wrap:wrap}
button{font:inherit;background:transparent;color:var(--dim);border:1px solid var(--line);
       padding:4px 10px;border-radius:3px;cursor:pointer}
button:hover{color:var(--fg);border-color:var(--dim)}
button.on{color:var(--bg);background:var(--accent);border-color:var(--accent);font-weight:600}
button.on[data-layer=network]{background:var(--net);border-color:var(--net)}
button.on[data-layer=application]{background:var(--app);border-color:var(--app)}
button.on[data-layer=security]{background:var(--sec);border-color:var(--sec)}
main{padding:14px 16px;max-width:1500px}
input,select{font:inherit;background:var(--bg);color:var(--fg);border:1px solid var(--line);
      padding:4px 8px;border-radius:3px}
input{min-width:240px}
table{border-collapse:collapse;width:100%;margin:8px 0 18px}
th,td{text-align:left;padding:4px 10px 4px 0;border-bottom:1px solid var(--line);
      vertical-align:top;font-size:12px}
th{color:var(--dim);font-weight:600;white-space:nowrap}
td.num{text-align:right;font-variant-numeric:tabular-nums}
.cards{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:4px;
      padding:8px 14px;min-width:120px}
.card b{display:block;font-size:20px;font-weight:600}
.card span{color:var(--dim);font-size:11px;text-transform:uppercase;letter-spacing:.05em}
.tag{display:inline-block;padding:0 5px;border:1px solid var(--line);border-radius:2px;
     color:var(--dim);font-size:11px;margin-right:3px}
.x{color:var(--warn)} .ph{color:var(--bad)} .ok{color:var(--ok)}
a{color:var(--accent);text-decoration:none;cursor:pointer}
a:hover{text-decoration:underline}
/* Horizontal scroll rather than squeezing: a layered graph is naturally wide, and
   shrinking it to fit makes the labels unreadable, which defeats the diagram. */
.canvas{background:var(--panel);border:1px solid var(--line);border-radius:4px;
        overflow:auto;margin-bottom:6px;height:min(74vh,740px);resize:vertical}
svg{display:block}
.zoom{display:flex;gap:4px;align-items:center;margin:4px 0}
.zoom button{min-width:32px;padding:2px 8px}
.zpc{color:var(--dim);font-size:11px;margin-left:6px;font-variant-numeric:tabular-nums}
svg .n{cursor:pointer}
svg .n rect,svg .e{transition:opacity .12s ease}
/* Connectivity highlighting: fade the unrelated rather than recolour the related, so
   the focused subgraph keeps the colours it is read by. */
svg.focusing .dim{opacity:.1}
svg .n:hover rect{stroke-width:2.2}
.note{color:var(--dim);font-size:12px;margin:6px 0}
h2{font-size:12px;text-transform:uppercase;letter-spacing:.07em;color:var(--dim);
   margin:20px 0 4px;border-bottom:1px solid var(--line);padding-bottom:4px}
.err{color:var(--bad);padding:8px;border:1px solid var(--bad);border-radius:3px}
</style></head><body>
<header>
  <h1>topo</h1>
  <span class="meta" id="meta">loading…</span>
</header>
<nav id="nav"></nav>
<main id="main">loading…</main>
<script>
const $ = (h) => { const d=document.createElement('div'); d.innerHTML=h.trim(); return d.firstChild; };
const esc = (s) => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const LAYER_COLOR = {architecture:'var(--arch)',network:'var(--net)',application:'var(--app)',security:'var(--sec)'};
let STATUS = null, TAB = null;

async function get(path){
  const r = await fetch(path);
  const d = await r.json().catch(() => ({error:'bad response'}));
  if(!r.ok) throw new Error(d.error || r.status);
  return d;
}

function nav(){
  const n = document.getElementById('nav');
  n.innerHTML = '';
  for(const l of STATUS.layer_names){
    const b = $(`<button data-layer="${l}">${l}</button>`);
    b.onclick = () => show({t:'layer', layer:l});
    n.append(b);
  }
  for(const [label, tab] of [['schema',{t:'schema'}],['queries',{t:'queries'}],['status',{t:'status'}]]){
    const b = $(`<button data-tab="${label}">${label}</button>`);
    b.onclick = () => show(tab);
    n.append(b);
  }
  const box = $('<input placeholder="search name, type or tag…">');
  box.onkeydown = e => { if(e.key === 'Enter') show({t:'search', q:box.value}); };
  n.append(box);
}

function mark(){
  document.querySelectorAll('#nav button').forEach(b => b.classList.remove('on'));
  const sel = TAB.t === 'layer' ? `[data-layer="${TAB.layer}"]`
            : TAB.t === 'schema' ? '[data-tab="schema"]'
            : TAB.t === 'queries' ? '[data-tab="queries"]'
            : TAB.t === 'status' ? '[data-tab="status"]' : null;
  if(sel){ const b = document.querySelector('#nav '+sel); if(b) b.classList.add('on'); }
}

async function show(tab){
  TAB = tab; mark();
  const m = document.getElementById('main');
  m.textContent = 'loading…';
  try{
    if(tab.t === 'layer')   return renderLayer(m, await get(viewUrl(tab)), tab);
    if(tab.t === 'node')    return renderNode(m, await get(`/api/node?id=${encodeURIComponent(tab.id)}&depth=${tab.depth||1}`));
    if(tab.t === 'search')  return renderSearch(m, await get(`/api/search?q=${encodeURIComponent(tab.q)}`), tab.q);
    if(tab.t === 'schema')  return renderSchema(m, await get('/api/schema'));
    if(tab.t === 'queries') return renderQueries(m, tab);
    if(tab.t === 'status')  return renderStatus(m);
  }catch(e){ m.innerHTML = ''; m.append($(`<div class="err">${esc(e.message)}</div>`)); }
}

/* Built with createElement throughout, NOT via innerHTML.

   Table-scoped tags are dropped when parsed outside a table: assigning
   `<tr><th>a</th><th>b</th></tr>` to a div's innerHTML yields the bare text "ab" with no
   cells, so every header rendered as one run-together string ("relkindresourceaccount…")
   while the body rows — already built with createElement — were fine. */
function table(cols, rows){
  const t = document.createElement('table');
  const head = document.createElement('tr');
  for(const c of cols){
    const th = document.createElement('th');
    th.textContent = c;
    head.append(th);
  }
  t.append(head);
  for(const r of rows){
    const tr = document.createElement('tr');
    for(const cell of r){
      const td = document.createElement('td');
      if(cell instanceof Node) td.append(cell);
      else {
        td.textContent = cell === null || cell === undefined ? '–' : String(cell);
        if(typeof cell === 'number') td.className = 'num';
      }
      tr.append(td);
    }
    t.append(tr);
  }
  return t;
}

function viewUrl(tab){
  const p = new URLSearchParams({layer: tab.layer});
  if(tab.tenant) p.set('tenant', tab.tenant);
  if(tab.max) p.set('max', tab.max);
  if(tab.diagram) p.set('diagram', tab.diagram);
  return '/api/view?' + p;
}

/* A real estate truncates every layer view, so the two controls that make one readable
   ship with it: narrow to an account, or raise the cap. */
function controls(tab){
  const row = $('<div class="cards"></div>');
  const acct = $('<select><option value="">all accounts</option></select>');
  for(const t of STATUS.tenants){
    const o = $(`<option value="${esc(t.tenant_id)}">${esc(t.tenant_id)} (${t.nodes})</option>`);
    if(tab.tenant === t.tenant_id) o.selected = true;
    acct.append(o);
  }
  acct.onchange = () => show({...tab, tenant: acct.value || null});
  const cap = $('<select></select>');
  for(const v of [100, 300, 1000, 5000]){
    const o = $(`<option value="${v}">${v} nodes</option>`);
    if(String(tab.max || 300) === String(v)) o.selected = true;
    cap.append(o);
  }
  cap.onchange = () => show({...tab, max: cap.value});
  const drawn = $('<select></select>');
  for(const v of [30, 60, 120, 240]){
    const o = $(`<option value="${v}">draw ${v}</option>`);
    if(String(tab.diagram || 60) === String(v)) o.selected = true;
    drawn.append(o);
  }
  drawn.onchange = () => show({...tab, diagram: drawn.value});
  row.append(acct, cap, drawn);
  return row;
}

function nodeLink(n){
  const a = $(`<a>${esc(n.name || n.node_id)}</a>`);
  a.onclick = () => show({t:'node', id:n.node_id});
  return a;
}

function renderLayer(m, d, tab){
  const layer = tab.layer;
  m.innerHTML = '';
  const prim = d.nodes.filter(n => !n.boundary), bound = d.nodes.filter(n => n.boundary);
  m.append($(`<div class="cards">
    <div class="card"><b>${prim.length}</b><span>citizens</span></div>
    <div class="card"><b>${bound.length}</b><span>boundary</span></div>
    <div class="card"><b>${d.edges.length}</b><span>relationships</span></div>
  </div>`));
  m.append(controls(tab));
  m.append(diagram(d, layer));
  if(Object.keys(d.truncated).length)
    m.append($(`<div class="note">bounded view: ${esc(JSON.stringify(d.truncated))} not shown</div>`));
  m.append($('<div class="note">solid = layer citizen · dashed = boundary node, primary to another layer · ✳ = referenced but never scanned</div>'));

  m.append($('<h2>resources by account</h2>'));
  const byT = {};
  for(const n of d.nodes) (byT[n.provider+' / '+n.tenant_id] ||= []).push(n);
  for(const [t, list] of Object.entries(byT).sort()){
    m.append($(`<div class="note"><b>${esc(t)}</b> — ${list.length}</div>`));
    m.append(table(['kind','name','region','status','flags'],
      list.sort((a,b) => (a.kind+a.name).localeCompare(b.kind+b.name)).map(n => [
        n.kind, nodeLink(n), n.region, n.status,
        $(`<span>${n.boundary ? '<span class="tag">boundary</span>' : ''}`
          + `${n.observed_only ? '<span class="ph">✳ unscanned</span>' : ''}</span>`)
      ])));
  }

  m.append($('<h2>relationships</h2>'));
  const id2 = Object.fromEntries(d.nodes.map(n => [n.node_id, n]));
  m.append(table(['from','rel','to','crosses'], d.edges.map(e => {
    const a = id2[e.from_id], b = id2[e.to_id];
    const cross = [e.crosses_provider && 'cloud', e.crosses_tenant && 'account', e.crosses_region && 'region']
      .filter(Boolean).join(' ');
    return [a ? nodeLink(a) : e.from_id, e.rel, b ? nodeLink(b) : e.to_id,
            cross ? $(`<span class="x">${esc(cross)}</span>`) : ''];
  })));
}

/* The layout arrives from the server as coordinates (see topo/layout.py, whose tests
   prove no box overlaps a box and no edge crosses a box). This function only strokes
   what it is told — deliberately, so the guarantees are the proven ones rather than
   whatever the browser improvises.

   Hover does connectivity highlighting: the hovered node, its edges and its immediate
   neighbours keep full opacity, everything else fades. Named in the literature and
   measured to cut error rates on adjacency tasks, which is the question a topology
   diagram is usually being asked. */
function diagram(d, layer){
  const g = d.layout;
  if(!g || !g.nodes.length) return $('<div class="note">nothing to draw in this view</div>');

  const meta = Object.fromEntries(d.nodes.map(n => [n.node_id, n]));
  const edge = Object.fromEntries(d.edges.map(e => [e.edge_id, e]));
  const stroke = LAYER_COLOR[layer] || 'var(--accent)';

  // Adjacency, for the hover highlight.
  const near = {}, touch = {};
  for(const e of g.edges){
    const s = edge[e.edge_id]; if(!s) continue;
    (near[s.from_id] ||= new Set()).add(s.to_id);
    (near[s.to_id]   ||= new Set()).add(s.from_id);
    (touch[s.from_id] ||= new Set()).add(e.edge_id);
    (touch[s.to_id]   ||= new Set()).add(e.edge_id);
  }

  const NS = 'http://www.w3.org/2000/svg';
  const el = (name, attrs) => {
    const n = document.createElementNS(NS, name);
    for(const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    return n;
  };

  const svg = el('svg', {viewBox: `0 0 ${g.width} ${g.height}`,
                         preserveAspectRatio: 'xMinYMin meet'});

  const defs = el('defs', {});
  for(const [id, colour] of [['arrow', '#7d879b'], ['arrowHot', '#e0a458']]){
    const m = el('marker', {id, viewBox: '0 0 8 8', refX: '7', refY: '4',
                            markerWidth: '6', markerHeight: '6', orient: 'auto'});
    m.append(el('path', {d: 'M0,0 L8,4 L0,8 z', fill: colour}));
    defs.append(m);
  }
  svg.append(defs);

  const edgeLayer = el('g', {}), nodeLayer = el('g', {});
  const byEdge = {}, byNode = {};

  for(const e of g.edges){
    const s = edge[e.edge_id] || {};
    const hot = s.crosses_tenant || s.crosses_provider;
    const path = el('path', {
      d: 'M' + e.points.map(p => p.join(',')).join(' L'),
      fill: 'none',
      stroke: hot ? '#e0a458' : '#3f4757',
      'stroke-width': hot ? 1.7 : 1.1,
      'stroke-linejoin': 'round',
      'stroke-linecap': 'round',
      'marker-end': hot ? 'url(#arrowHot)' : 'url(#arrow)',
      class: 'e',
    });
    if(s.structural) path.setAttribute('stroke-dasharray', '3 3');
    const t = el('title', {});
    t.textContent = `${s.rel || ''}${hot ? '  (crosses an account or cloud boundary)' : ''}`;
    path.append(t);
    byEdge[e.edge_id] = path;
    edgeLayer.append(path);
  }

  for(const p of g.nodes){
    const n = meta[p.node_id] || {};
    const grp = el('g', {class: 'n'});
    grp.append(el('rect', {
      x: p.x, y: p.y, width: p.w, height: p.h, rx: 3,
      fill: '#1c202a', stroke: n.boundary ? '#5c6577' : stroke,
      'stroke-width': n.boundary ? 1 : 1.4,
      ...(n.boundary ? {'stroke-dasharray': '3 2'} : {}),
    }));
    const label = el('text', {x: p.x + 7, y: p.y + p.h / 2 + 4,
                             'font-size': '10.5', fill: '#e6e8ec'});
    // Already shortened tail-first by the server; slicing here would undo that.
    label.textContent = (n.observed_only ? '\u2733 ' : '') + (n.label || p.node_id);
    grp.append(label);
    // A node whose neighbours were cut by the cap would otherwise draw as isolated,
    // which reads as "connects to nothing" \u2014 a finding in this tool, and a false one.
    // The exact count is shown, and clicking opens the node where every relationship is
    // listed in full regardless of the cap.
    if(p.hidden_degree){
      grp.append(el('path', {
        d: `M${p.x + p.w},${p.y + p.h / 2} l14,0`,
        stroke: '#7d879b', 'stroke-width': 1, 'stroke-dasharray': '2 2',
      }));
      const badge = el('text', {x: p.x + p.w + 17, y: p.y + p.h / 2 + 4,
                               'font-size': '9.5', fill: '#7d879b'});
      badge.textContent = '+' + p.hidden_degree;
      grp.append(badge);
    }

    const t = el('title', {});
    t.textContent = [`${n.kind || '?'} \u00b7 ${n.name || p.node_id}`, n.native_type,
                     `${n.provider}/${n.tenant_id} \u00b7 ${n.region}`,
                     n.boundary ? 'boundary: primary to another layer' : null,
                     n.observed_only ? 'referenced but never scanned' : null,
                     p.hidden_degree
                       ? `+${p.hidden_degree} relationship(s) to resources not drawn \u2014 click to see all`
                       : null,
                    ].filter(Boolean).join('\n');
    grp.append(t);
    grp.onclick = () => show({t:'node', id:p.node_id});

    grp.onmouseenter = () => {
      const keep = new Set([p.node_id, ...(near[p.node_id] || [])]);
      const live = touch[p.node_id] || new Set();
      svg.classList.add('focusing');
      for(const [id, node] of Object.entries(byNode)) node.classList.toggle('dim', !keep.has(id));
      for(const [id, path] of Object.entries(byEdge)) path.classList.toggle('dim', !live.has(id));
    };
    grp.onmouseleave = () => {
      svg.classList.remove('focusing');
      for(const o of [...Object.values(byNode), ...Object.values(byEdge)]) o.classList.remove('dim');
    };
    byNode[p.node_id] = grp;
    nodeLayer.append(grp);
  }

  svg.append(edgeLayer, nodeLayer);  // nodes above edges: labels must stay readable
  const wrap = $('<div class="canvas"></div>');
  wrap.append(svg);
  const zoomBar = attachZoom(wrap, svg, g);

  const notes = [];
  const stubs = g.nodes.filter(n => n.hidden_degree).length;
  if(g.omitted) notes.push(`drawing the ${g.nodes.length} most connected of ${g.nodes.length + g.omitted} nodes — the tables below list all of them`);
  if(stubs) notes.push(`+N marks relationships to resources not drawn (${stubs} node(s))`);
  notes.push(`${g.crossings} edge crossing(s) after ordering`);
  notes.push('hover a resource to isolate it and its neighbours \u00b7 click to open it');
  const out = $('<div></div>');
  out.append(zoomBar, wrap, $(`<div class="note">${esc(notes.join(' \u00b7 '))}</div>`));
  return out;
}

/* Zoom by scaling the SVG's RENDERED size while leaving its viewBox fixed.

   The browser then does the vector scaling (crisp at any factor) and the container
   scrolls, so there is no viewBox arithmetic and no pan state to get out of step with
   the scrollbars \u2014 the two things that make hand-rolled SVG zoom unreliable.

   Zoom is anchored on the pointer (or the viewport centre for the buttons): scrollLeft
   and scrollTop are corrected so the point under the cursor stays put. Without that,
   zooming in on a large graph throws you somewhere else in it. */
const ZOOM_MIN = 0.2, ZOOM_MAX = 4;

function attachZoom(wrap, svg, g){
  let z = 0;  // 0 means "not yet fitted"

  function apply(next, ax, ay){
    next = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, next));
    const prev = z || next;
    // Content coordinate currently under the anchor point.
    const cx = (wrap.scrollLeft + ax) / prev, cy = (wrap.scrollTop + ay) / prev;
    z = next;
    svg.style.width = (g.width * z) + 'px';
    svg.style.height = (g.height * z) + 'px';
    wrap.scrollLeft = cx * z - ax;
    wrap.scrollTop = cy * z - ay;
    if(readout) readout.textContent = Math.round(z * 100) + '%';
  }

  function fit(){
    const usable = wrap.clientWidth - 2 || g.width;
    apply(Math.min(1, usable / g.width), 0, 0);
    wrap.scrollLeft = 0; wrap.scrollTop = 0;
  }

  const bar = $('<div class="zoom"></div>');
  const readout = $('<span class="zpc">100%</span>');
  const step = (factor) => () => apply(z * factor, wrap.clientWidth / 2, wrap.clientHeight / 2);
  for(const [text, fn, title] of [
    ['\u2212', step(1 / 1.25), 'zoom out'],
    ['+', step(1.25), 'zoom in'],
    ['fit', fit, 'fit to width'],
    ['1:1', () => apply(1, wrap.clientWidth / 2, wrap.clientHeight / 2), 'actual size'],
  ]){
    const b = $(`<button title="${title}">${text}</button>`);
    b.onclick = fn;
    bar.append(b);
  }
  bar.append(readout);

  // Modifier + wheel zooms; a bare wheel must keep scrolling the container, or the
  // page becomes impossible to navigate.
  wrap.addEventListener('wheel', (ev) => {
    if(!(ev.ctrlKey || ev.metaKey)) return;
    ev.preventDefault();
    const r = wrap.getBoundingClientRect();
    apply(z * (ev.deltaY < 0 ? 1.12 : 1 / 1.12), ev.clientX - r.left, ev.clientY - r.top);
  }, {passive: false});

  // Fit once the element is in the document and has a measurable width.
  requestAnimationFrame(fit);
  return bar;
}


function renderNode(m, d){
  m.innerHTML = '';
  const n = d.node;
  m.append($(`<h2>${esc(n.kind)} · ${esc(n.name || n.node_id)}</h2>`));
  m.append(table(['field','value'], [
    ['node_id', n.node_id], ['native_type', n.native_type], ['account', n.tenant_id],
    ['region', n.region], ['status', `${n.status ?? '–'}  (native: ${n.native_status ?? '–'})`],
    ['layers', (n.layers||[]).join(', ')], ['facets', (n.facets||[]).join(', ') || '–'],
    ['observed_only', n.observed_only ? 'yes — referenced but never scanned' : 'no'],
    ['tags', Object.entries(n.tags||{}).map(([k,v]) => k+'='+v).join('  ') || '–'],
  ]));
  const id2 = Object.fromEntries(d.nodes.map(x => [x.node_id, x]));
  for(const [label, dir] of [['depends on / points at','out'],['depended on by','in']]){
    const es = d.edges.filter(e => dir === 'out' ? e.from_id === n.node_id : e.to_id === n.node_id);
    m.append($(`<h2>${label} (${es.length})</h2>`));
    if(!es.length){ m.append($('<div class="note">none discovered</div>')); continue; }
    m.append(table(['rel','kind','resource','account','crosses'], es.map(e => {
      const o = id2[dir === 'out' ? e.to_id : e.from_id] || {};
      const cross = [e.crosses_provider && 'cloud', e.crosses_tenant && 'account', e.crosses_region && 'region']
        .filter(Boolean).join(' ');
      return [e.rel, o.kind, o.node_id ? nodeLink(o) : '?', o.tenant_id,
              cross ? $(`<span class="x">${esc(cross)}</span>`) : ''];
    })));
  }
}

function renderSearch(m, d, q){
  m.innerHTML = '';
  m.append($(`<h2>search: ${esc(q)} — ${d.hits.length} hit(s)</h2>`));
  if(!d.hits.length) return m.append($('<div class="note">no match. search is a prefix match over name, type, kind and tags.</div>'));
  m.append(table(['kind','name','account','region','layers'], d.hits.map(h => [
    h.kind, nodeLink(h), h.tenant_id, h.region,
    (JSON.parse(h.layers || '[]')).join(', ')])));
}

function renderSchema(m, d){
  m.innerHTML = '';
  m.append($('<h2>which kinds connect to which</h2>'));
  m.append($('<div class="note">constant size no matter how large the estate — the shape, not the inventory</div>'));
  m.append(table(['from kind','rel','to kind','count'],
    d.triples.map(t => [t.from, t.rel, t.to, t.count])));
}

async function renderQueries(m, tab){
  m.innerHTML = '';
  m.append($('<h2>query packs</h2>'));
  const bar = $('<div class="cards"></div>');
  for(const name of STATUS.queries){
    const b = $(`<button>${name}</button>`);
    if(tab.name === name) b.classList.add('on');
    b.onclick = () => show({t:'queries', name});
    bar.append(b);
  }
  m.append(bar);
  if(!tab.name) return m.append($('<div class="note">pick a pack</div>'));
  try{
    const d = await get(`/api/query?name=${encodeURIComponent(tab.name)}`);
    m.append($(`<div class="note">${d.count} row(s)</div>`));
    m.append(table(d.columns, d.rows));
  }catch(e){ m.append($(`<div class="err">${esc(e.message)}</div>`)); }
}

async function renderStatus(m){
  m.innerHTML = '';
  const s = STATUS.stats, r = STATUS.last_run || {};
  m.append($(`<div class="cards">
    ${[['nodes',s.nodes],['edges',s.edges],['accounts',s.tenants],['clouds',s.providers],
       ['cross-account',s.cross_tenant_edges],['cross-region',s.cross_region_edges],
       ['cross-cloud',s.cross_provider_edges],['unsynced',s.pending]]
      .map(([k,v]) => `<div class="card"><b>${v}</b><span>${k}</span></div>`).join('')}
  </div>`));
  m.append($('<h2>layers</h2>'));
  m.append(table(['layer','nodes','edges'],
    Object.entries(STATUS.layers).map(([l,c]) => [l, c.nodes, c.edges])));
  m.append($('<h2>last run</h2>'));
  m.append(table(['field','value'], Object.entries(r).map(([k,v]) => [k, v])));
  m.append($('<h2>coverage — what could not be mapped</h2>'));
  const cov = Object.entries(STATUS.coverage);
  m.append(cov.length ? table(['bucket','distinct'], cov)
                      : $('<div class="note ok">clean: nothing unmapped</div>'));
  m.append($(`<div class="note">isolated nodes: ${s.isolated_nodes} — inventory with no discovered relationships</div>`));
}

(async () => {
  try{
    STATUS = await get('/api/status');
    const s = STATUS.stats;
    document.getElementById('meta').textContent =
      `${s.nodes} nodes · ${s.edges} edges · ${s.tenants} accounts · ${s.providers} cloud(s)` +
      (s.pending ? ` · ${s.pending} unsynced` : '');
    nav();
    show({t:'status'});
  }catch(e){
    document.getElementById('main').innerHTML = `<div class="err">${esc(e.message)}</div>`;
  }
})();
</script></body></html>
"""

__all__ = ["MAX_DIAGRAM_NODES", "PAGE", "api", "make_handler", "serve"]
