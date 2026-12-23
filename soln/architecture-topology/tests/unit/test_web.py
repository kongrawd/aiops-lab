"""The web UI: the API surface, and the properties that make it safe to run.

The API is tested through :func:`topo.web.api` rather than a live socket — it is pure
with respect to HTTP, so binding a port would only be testing the stdlib. The handler
itself gets a small number of tests for the things that are genuinely about HTTP:
read-only methods, headers, and that no route touches the filesystem.
"""

from __future__ import annotations

import json
import re

import pytest

from tests.conftest import apply_to, build_from
from topo import web
from topo.model.taxonomy import LAYERS


@pytest.fixture
def loaded(store, fixture_yaml, tmp_path):
    g, r, t, _ = build_from(fixture_yaml, tmp_path, "run1")
    apply_to(store, g, r, t, "run1")
    return store


def call(store, path, **params):
    qs = {k: (v if isinstance(v, list) else [v]) for k, v in params.items()}
    return web.api(store, path, qs)


# ---------------------------------------------------------------------------
# the API
# ---------------------------------------------------------------------------


def test_status_reports_everything_the_header_needs(loaded):
    code, d = call(loaded, "/api/status")
    assert code == 200
    assert d["stats"]["nodes"] > 0
    assert set(d["layers"]) == set(LAYERS)
    assert d["layer_names"] == list(LAYERS)
    assert d["last_run"]["run_id"] == "run1"
    assert "queries" in d and d["queries"]


def test_status_works_on_an_empty_store(store):
    """A freshly created workspace must render, not 500."""
    code, d = call(store, "/api/status")
    assert code == 200
    assert d["stats"]["nodes"] == 0
    assert d["last_run"] is None


@pytest.mark.parametrize("layer", LAYERS)
def test_every_layer_view_returns_a_subgraph(loaded, layer):
    code, d = call(loaded, "/api/view", layer=layer)
    assert code == 200
    assert d["nodes"] and d["edges"]
    assert all(layer in e["layers"] for e in d["edges"])


def test_view_flags_boundary_nodes(loaded):
    """The boundary-node rule is the UI's main affordance; it must reach the browser."""
    _c, d = call(loaded, "/api/view", layer="security")
    assert any(n["boundary"] for n in d["nodes"])
    assert any(not n["boundary"] for n in d["nodes"])


def test_view_never_returns_an_edge_with_a_missing_endpoint(loaded):
    """The diagram would draw an arrow to nowhere."""
    for layer in LAYERS:
        _c, d = call(loaded, "/api/view", layer=layer)
        ids = {n["node_id"] for n in d["nodes"]}
        for e in d["edges"]:
            assert e["from_id"] in ids and e["to_id"] in ids


def test_view_ships_a_prefitted_tail_first_label(loaded):
    """The page must not truncate identifiers itself — it would cut the front.

    Cloud names are prefix-heavy, so the shortening happens once, server-side, where it
    is tested, and the diagram renders the string verbatim.
    """
    from topo import layout

    _c, d = call(loaded, "/api/view", layer="network")
    assert d["nodes"]
    for n in d["nodes"]:
        assert "label" in n
        assert len(n["label"]) <= layout.LABEL_CHARS
        if n["label"].startswith("…"):
            # Truncated: the tail must survive, since that is where names differ.
            full = n.get("name") or n["node_id"]
            assert full.endswith(n["label"].lstrip("…"))


def test_view_omits_the_raw_provider_payload(loaded):
    """`props` can be kilobytes per node and the UI never renders it, so shipping it
    would make the payload dominated by data nobody looks at."""
    _c, d = call(loaded, "/api/view", layer="application")
    assert d["nodes"]
    assert all("props" not in n for n in d["nodes"])


def test_an_unknown_layer_is_a_400_that_lists_the_valid_ones(loaded):
    code, d = call(loaded, "/api/view", layer="nonsense")
    assert code == 400
    assert d["layers"] == list(LAYERS)


def test_a_bad_max_falls_back_instead_of_erroring(loaded):
    """Query strings are user input; a typo must not 500 the page."""
    for bad in ("abc", "", "-5", "999999999"):
        code, _d = call(loaded, "/api/view", layer="network", max=bad)
        assert code == 200


def test_search_is_a_prefix_match(loaded):
    code, d = call(loaded, "/api/search", q="checkout-api")
    assert code == 200
    assert len(d["hits"]) >= 2, "prefix search should match -1 and -eni"


def test_search_tolerates_punctuation_and_emptiness(loaded):
    for text in ("arn:aws:", "Fixture::Net::Network", "203.0.113.10"):
        code, _d = call(loaded, "/api/search", q=text)
        assert code == 200
    assert call(loaded, "/api/search", q="   ")[1]["hits"] == []


def test_node_returns_the_resource_and_its_neighbourhood(loaded):
    _c, hits = call(loaded, "/api/search", q="checkout-api-1")
    nid = hits["hits"][0]["node_id"]
    code, d = call(loaded, "/api/node", id=nid)
    assert code == 200
    assert d["node"]["node_id"] == nid
    assert d["edges"], "a connected resource should have neighbours"


def test_an_unknown_node_is_a_404(loaded):
    code, _d = call(loaded, "/api/node", id="urn:topo:nope")
    assert code == 404


def test_node_depth_is_clamped(loaded):
    _c, hits = call(loaded, "/api/search", q="checkout-api-1")
    nid = hits["hits"][0]["node_id"]
    for depth in ("0", "99", "abc"):
        code, _d = call(loaded, "/api/node", id=nid, depth=depth)
        assert code == 200


def test_schema_is_constant_size(loaded):
    code, d = call(loaded, "/api/schema")
    assert code == 200
    kinds = {k for t in d["triples"] for k in (t["from"], t["to"])}
    assert len(d["triples"]) <= len(kinds) ** 2


def test_every_query_pack_is_reachable_over_the_api(loaded):
    _c, status = call(loaded, "/api/status")
    from topo.queries import QUERY_ARGS

    for name in status["queries"]:
        params = {"name": name}
        if QUERY_ARGS.get(name):
            params["arg"] = "checkout"
        code, d = call(loaded, "/api/query", **params)
        assert code == 200, f"{name}: {d}"
        assert "columns" in d and "rows" in d


def test_a_query_missing_its_argument_is_a_400_not_a_crash(loaded):
    code, d = call(loaded, "/api/query", name="blast_radius")
    assert code == 400
    assert "needs args" in d["error"]


def test_an_unknown_query_is_a_400_that_lists_the_valid_ones(loaded):
    code, d = call(loaded, "/api/query", name="drop_tables")
    assert code == 400
    assert "queries" in d


def test_an_unknown_endpoint_is_a_404(loaded):
    assert call(loaded, "/api/nope")[0] == 404


def test_the_api_response_is_json_serializable(loaded):
    """The handler json.dumps() whatever this returns; a stray set would 500 at runtime."""
    for path, params in (
        ("/api/status", {}),
        ("/api/view", {"layer": "security"}),
        ("/api/schema", {}),
        ("/api/search", {"q": "checkout"}),
        ("/api/query", {"name": "summary"}),
    ):
        _code, d = call(loaded, path, **params)
        json.dumps(d, default=str)


# ---------------------------------------------------------------------------
# the page and the handler
# ---------------------------------------------------------------------------


#: URIs that appear in the page but are never fetched. XML namespaces are identifiers,
#: not addresses — `createElementNS` needs the SVG one and no request is made for it.
_NON_FETCHED = ("http://www.w3.org/2000/svg", "http://www.w3.org/1999/xhtml")


def test_the_page_loads_nothing_from_the_network():
    """This displays account ids and ARNs. It must not be able to reach a CDN, and it
    must work with no network at all.

    Checked against the things that actually cause a load — src, href, CSS url() and
    @import — rather than by grepping for "http", which flags XML namespaces and would
    push someone to weaken the test to shut it up.
    """
    # `(?!#)` throughout: a fragment reference is same-document, not a load. url(#arrow)
    # points at an inline SVG marker; href="#x" at an anchor.
    loaders = re.findall(
        r"""(?:src|href)\s*=\s*["'](?!#)([^"']+)"""
        r"""|url\(\s*['"]?(?!#)([^)'"]+)"""
        r"""|@import\s+['"]([^'"]+)""",
        web.PAGE,
    )
    found = [u for group in loaders for u in group if u]
    assert not found, f"page references loadable external assets: {found}"

    residue = web.PAGE
    for allowed in _NON_FETCHED:
        residue = residue.replace(allowed, "")
    assert "http://" not in residue.replace("http://127.0.0.1", "")
    assert "https://" not in residue


def _csp() -> dict[str, str]:
    out = {}
    for part in web.CSP.split(";"):
        bits = part.strip().split(None, 1)
        if bits:
            out[bits[0]] = bits[1] if len(bits) > 1 else ""
    return out


def test_the_csp_forbids_outside_loads():
    csp = _csp()
    assert csp.get("default-src") == "'none'"
    assert "http" not in web.CSP, "the policy must not allowlist any external origin"


def test_the_csp_permits_everything_the_page_actually_does():
    """The restriction and the functionality are one test, because they conflict.

    Every fetch directive falls back to ``default-src``, so ``'none'`` silently blocks
    the page's own XHR: the UI showed "NetworkError when attempting to fetch resource"
    while curl against the same endpoint returned 200. Asserting `default-src 'none'`
    alone passed straight through that.
    """
    csp = _csp()
    needs = {
        "connect-src": "fetch('/api/...')",
        "style-src": "the inline <style> block",
        "script-src": "the inline <script> block",
    }
    for directive, why in needs.items():
        assert directive in csp, f"{directive} missing — default-src 'none' would block {why}"
        assert csp[directive], f"{directive} is empty, which blocks {why}"
    # ...and same-origin only: no external host may be reachable.
    assert csp["connect-src"] == "'self'"


def test_the_page_only_fetches_relative_urls():
    """Same-origin fetches are what `connect-src 'self'` permits; an absolute URL to
    another host would be blocked and would also leak the estate."""
    fetches = re.findall(r"""(?:fetch|get)\(\s*[`'"]([^`'"]+)""", web.PAGE)
    assert fetches, "no fetches found — has the page stopped calling the API?"
    for url in fetches:
        assert url.startswith("/"), f"non-relative fetch: {url}"


def test_table_scoped_tags_are_never_built_from_a_markup_string():
    """`<tr>`/`<th>`/`<td>` are DROPPED when parsed outside a table context.

    Setting a div's innerHTML to `<tr><th>a</th><th>b</th></tr>` leaves the bare text
    "ab" — which is how every table header rendered as one run-together string
    ("relkindresourceaccountcrosses") while the createElement-built body rows were fine.
    Silent, and invisible without opening a browser, so it is guarded at the source.
    """
    offenders = re.findall(
        r"""\$\(\s*[`'"]\s*<\s*(tr|td|th|tbody|thead|tfoot|caption|col|colgroup)\b""",
        web.PAGE,
        re.IGNORECASE,
    )
    assert not offenders, (
        f"table-scoped tags built via innerHTML: {sorted(set(offenders))} — "
        f"use document.createElement instead"
    )


def test_the_page_is_self_contained_html():
    assert web.PAGE.lstrip().startswith("<!DOCTYPE html>")
    assert "<style>" in web.PAGE and "<script>" in web.PAGE


def test_only_get_is_routed():
    """Read-only is a property of the server, not just of the UI's buttons."""
    handler = web.make_handler(None)
    assert hasattr(handler, "do_GET")
    for verb in ("do_POST", "do_PUT", "do_DELETE", "do_PATCH"):
        assert hasattr(handler, verb), f"{verb} must be explicitly refused, not absent"
    assert handler.do_POST is handler.do_PUT is handler.do_DELETE


def test_no_route_reads_the_filesystem():
    """There is no path-based routing, so traversal is not a class of bug here.

    Asserted on the source because the absence of a feature is what makes it safe.
    """
    import inspect

    src = inspect.getsource(web.make_handler)
    for forbidden in ("open(", "directory=", "translate_path", "SimpleHTTPRequestHandler"):
        assert forbidden not in src, f"handler reached for {forbidden}"


def test_the_api_answers_over_a_real_socket_from_a_worker_thread(fixture_yaml, tmp_path):
    """The regression the pure-api() tests structurally could not catch.

    ThreadingHTTPServer answers each request on a different thread, and sqlite3 refuses
    a connection used off its creating thread — so every endpoint returned
    ``ProgrammingError`` while every unit test passed. The UI showed "NetworkError".
    """
    import json as _json
    import threading as _threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    from topo.store import open_store

    db = str(tmp_path / "served.db")
    with open_store(db) as s:
        g, r, t, _ = build_from(fixture_yaml, tmp_path, "run1")
        apply_to(s, g, r, t, "run1")

    with open_store(db, multithreaded=True) as store:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(store))
        srv.daemon_threads = True
        thread = _threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            for path in ("/api/status", "/api/view?layer=security", "/api/query?name=summary"):
                with urllib.request.urlopen(base + path, timeout=10) as resp:  # noqa: S310
                    assert resp.status == 200
                    body = _json.loads(resp.read())
                assert "error" not in body, f"{path} -> {body}"

            with urllib.request.urlopen(base + "/", timeout=10) as resp:  # noqa: S310
                assert resp.status == 200
                assert b"<!DOCTYPE html>" in resp.read()

            # Read-only, over the wire rather than by inspecting the class.
            req = urllib.request.Request(base + "/api/status", data=b"{}", method="POST")
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req, timeout=10)  # noqa: S310
            assert e.value.code == 405
        finally:
            srv.shutdown()
            srv.server_close()


def test_the_same_thread_guard_is_still_on_by_default(tmp_path):
    """Relaxing it must be opt-in: the write path relies on the guard.

    Asserted by actually using the connection from another thread and requiring the
    error — the flag itself is not introspectable.
    """
    import sqlite3
    import threading as _threading

    from topo.store import open_store

    for multithreaded, should_raise in ((False, True), (True, False)):
        with open_store(str(tmp_path / f"g{multithreaded}.db"), multithreaded) as s:
            caught: list[BaseException] = []

            def use(store=s, sink=caught):
                try:
                    store.con.execute("SELECT count(*) FROM nodes").fetchone()
                except sqlite3.ProgrammingError as e:
                    sink.append(e)

            th = _threading.Thread(target=use)
            th.start()
            th.join()
            assert bool(caught) is should_raise, f"multithreaded={multithreaded}"


@pytest.fixture
def db(fixture_yaml, tmp_path) -> str:
    """A built store on disk. serve() takes a path and opens its own connection."""
    from topo.store import open_store

    path = str(tmp_path / "served.db")
    with open_store(path) as s:
        g, r, t, _ = build_from(fixture_yaml, tmp_path, "run1")
        apply_to(s, g, r, t, "run1")
    return path


def test_a_taken_port_is_a_message_not_a_traceback(db):
    """A previous `topo serve` still running is ordinary state, not a defect.

    A 15-line socketserver stack trace tells the user nothing they can act on.
    """
    import socket

    holder = socket.socket()
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    taken = holder.getsockname()[1]
    try:
        with pytest.raises(SystemExit) as e:
            web.serve(db, port=taken)
        msg = str(e.value)
        assert "already listening" in msg
        assert "--port 0" in msg, "the message must say how to proceed"
    finally:
        holder.close()


def test_serve_takes_a_path_so_the_thread_requirement_cannot_be_violated(db):
    """Handing serve() an ordinary Store would 500 every request.

    It opens its own connection instead, so there is no way for a caller to get the
    same-thread setting wrong — and this test also covers the --port 0 escape hatch the
    address-in-use message recommends.
    """
    import inspect
    import threading as _threading
    import urllib.request

    assert "db_path" in inspect.signature(web.serve).parameters

    chosen: list[int] = []
    original = web.ThreadingHTTPServer.serve_forever

    def capture(self, *a, **kw):
        chosen.append(self.server_address[1])
        return original(self, *a, **kw)

    web.ThreadingHTTPServer.serve_forever = capture
    try:
        _threading.Thread(target=lambda: web.serve(db, port=0), daemon=True).start()
        for _ in range(100):
            if chosen:
                break
            _threading.Event().wait(0.05)
        assert chosen and chosen[0] != 0, "port 0 should resolve to a real port"
        with urllib.request.urlopen(  # noqa: S310
            f"http://127.0.0.1:{chosen[0]}/api/status", timeout=10
        ) as resp:
            assert resp.status == 200
    finally:
        web.ThreadingHTTPServer.serve_forever = original


def test_the_server_binds_loopback_only():
    import inspect

    assert inspect.signature(web.serve).parameters["host"].default == "127.0.0.1"
    # Check the code, not the docstring — which mentions 0.0.0.0 to explain the choice.
    body = inspect.getsource(web.serve).split('"""')[-1]
    assert "0.0.0.0" not in body
