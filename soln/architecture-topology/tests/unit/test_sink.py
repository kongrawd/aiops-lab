"""The sink wire format. Two guarantees a receiver is told it can rely on."""

from __future__ import annotations

import json

import pytest

from tests.conftest import apply_to, build_from
from topo import sink


def _items(store) -> list[dict]:
    return store.pending()


def parse(body: str) -> tuple[dict, list[dict], dict]:
    records = [json.loads(line) for line in body.splitlines() if line.strip()]
    return records[0], records[1:-1], records[-1]


def test_batch_is_ordered_for_a_receiver_with_foreign_keys():
    """Node upserts first, node removals last.

    A receiver enforcing referential integrity must never see an edge whose endpoint
    has not arrived yet, or has already been deleted.
    """
    items = [
        {"entity": "node", "id": "n1", "op": "remove", "run_id": "r", "body": None},
        {"entity": "edge", "id": "e1", "op": "upsert", "run_id": "r", "body": {}},
        {"entity": "node", "id": "n2", "op": "upsert", "run_id": "r", "body": {}},
        {"entity": "edge", "id": "e2", "op": "remove", "run_id": "r", "body": None},
    ]
    ordered = [(i["entity"], i["op"]) for i in sink.order_items(items)]
    assert ordered == [
        ("node", "upsert"),
        ("edge", "upsert"),
        ("edge", "remove"),
        ("node", "remove"),
    ]


def test_ndjson_has_a_header_and_footer_that_agree_on_the_count():
    items = [
        {"entity": "node", "id": "n1", "op": "upsert", "run_id": "r", "body": {"x": 1}},
        {"entity": "edge", "id": "e1", "op": "remove", "run_id": "r", "body": None},
    ]
    header, body, footer = parse(sink.to_ndjson(items, "run-7"))

    assert header["type"] == "header"
    assert header["run_id"] == "run-7"
    assert header["schema_version"] == sink.WIRE_VERSION
    assert header["counts"] == {"node_upsert": 1, "edge_remove": 1}
    assert footer == {"type": "footer", "items": 2}
    assert len(body) == 2


def test_upsert_carries_the_whole_row_and_remove_carries_only_an_id():
    """Idempotency needs the full row; a removal needs nothing but the key."""
    items = [
        {"entity": "node", "id": "n1", "op": "upsert", "run_id": "r", "body": {"kind": "Network"}},
        {"entity": "node", "id": "n2", "op": "remove", "run_id": "r", "body": None},
    ]
    _h, body, _f = parse(sink.to_ndjson(items, "r"))
    upsert = next(b for b in body if b["op"] == "upsert")
    remove = next(b for b in body if b["op"] == "remove")
    assert upsert["body"] == {"kind": "Network"}
    assert "body" not in remove


def test_serialization_is_deterministic():
    """Two renders of the same delta must be byte-identical, so it is diffable."""
    items = [
        {"entity": "node", "id": f"n{i}", "op": "upsert", "run_id": "r", "body": {"b": 1, "a": 2}}
        for i in range(5)
    ]
    assert sink.to_ndjson(items, "r") == sink.to_ndjson(list(reversed(items)), "r")


def test_file_sink_round_trips_a_real_delta(store, fixture_yaml, tmp_path):
    g, r, t, _ = build_from(fixture_yaml, tmp_path, "run1")
    apply_to(store, g, r, t, "run1")
    items = _items(store)

    target = sink.FileSink(path=str(tmp_path / "delta.ndjson"))
    confirmed = target.push(items, "run1")
    assert len(confirmed) == len(items)

    header, body, footer = parse((tmp_path / "delta.ndjson").read_text())
    assert footer["items"] == len(items)
    assert header["counts"]["node_upsert"] == len(g.node_rows())
    assert header["counts"]["edge_upsert"] == len(g.edge_rows())
    assert all(rec["type"] in ("node", "edge") for rec in body)


def test_http_sink_refuses_to_run_without_a_url():
    """Local-only is the default; pushing must never be inferred."""
    with pytest.raises(SystemExit, match="no sink configured"):
        sink.HttpSink(url="").push([{"entity": "node", "id": "n", "op": "remove"}], "r")


def test_http_sink_does_not_retry_a_4xx(monkeypatch):
    """A bad payload or bad auth will not fix itself; retrying only delays the error."""
    import urllib.error

    calls = []

    def fake_open(req, timeout=None):
        calls.append(req)
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    s = sink.HttpSink(url="https://example.invalid/ingest", retries=3)
    with pytest.raises(SystemExit, match="HTTP 401"):
        s.push([{"entity": "node", "id": "n", "op": "remove", "body": None}], "r")
    assert len(calls) == 1, "a 4xx was retried"


def test_http_sink_retries_a_5xx_then_gives_up(monkeypatch):
    import urllib.error

    calls = []

    def fake_open(req, timeout=None):
        calls.append(req)
        raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, None)

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    s = sink.HttpSink(url="https://example.invalid/ingest", retries=3)
    with pytest.raises(SystemExit, match="failed after 3 attempts"):
        s.push([{"entity": "node", "id": "n", "op": "remove", "body": None}], "r")
    assert len(calls) == 3


def test_http_sink_sends_the_bearer_token_from_the_env(monkeypatch):
    """The token lives in an env var so a workspace can be shared without a credential."""
    seen: dict = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_open(req, timeout=None):
        seen.update(req.headers)
        return Resp()

    monkeypatch.setenv("MY_SINK_TOKEN", "s3cret")
    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    s = sink.HttpSink(url="https://example.invalid/i", token_env="MY_SINK_TOKEN")
    s.push([{"entity": "node", "id": "n", "op": "remove", "body": None}], "r")
    assert seen.get("Authorization") == "Bearer s3cret"


def test_http_sink_batches_large_deltas(monkeypatch):
    bodies: list[str] = []

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=None: (bodies.append(req.data.decode()), Resp())[1],
    )
    items = [
        {"entity": "node", "id": f"n{i}", "op": "upsert", "run_id": "r", "body": {}}
        for i in range(25)
    ]
    s = sink.HttpSink(url="https://example.invalid/i", batch=10)
    confirmed = s.push(items, "r")

    assert len(bodies) == 3
    assert len(confirmed) == 25
    # Each batch is independently applicable: its own header and footer.
    for body in bodies:
        header, _b, footer = parse(body)
        assert header["type"] == "header" and footer["type"] == "footer"


def test_build_rejects_an_unknown_sink_kind():
    with pytest.raises(SystemExit, match="unknown sink kind"):
        sink.build({"kind": "carrier-pigeon"}, "/tmp")
