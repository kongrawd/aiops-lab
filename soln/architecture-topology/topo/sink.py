"""The centralized graph sink: push only what changed.

Local mode is complete on its own — this module is the bridge to a shared graph when
one exists. The contract is deliberately small so that whatever runs on the other end
(Neptune, Neo4j, a warehouse loader, a queue) is somebody else's choice:

    POST <url>
    Content-Type: application/x-ndjson

    {"type":"header","run_id":...,"schema_version":1,"counts":{...}}
    {"type":"node","op":"upsert","id":"arn:...","body":{...}}
    {"type":"edge","op":"remove","id":"9f2c..."}
    {"type":"footer","items":42}

Why NDJSON and not a graph protocol: a delta is a stream of independent facts, and
NDJSON lets the receiver apply them incrementally without buffering the whole payload
or speaking a graph dialect the sender had to pick. It is also the only shape that is
honestly testable without a live graph endpoint.

Two properties the receiver can rely on, and must:

**Idempotent.** ``upsert`` carries the full row and is keyed by id, so replaying a
delta converges. A push that times out after the server committed is therefore safe
to retry — which is the failure mode that actually happens.

**Ordered within a batch.** Node upserts precede edge upserts, and edge removals
precede node removals, so a receiver enforcing referential integrity never sees an
edge whose endpoint has not arrived yet or has already gone.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol

#: Wire format version. Sent in the header so a receiver can reject a delta it does
#: not understand instead of half-applying it.
WIRE_VERSION = 1

#: Order deltas are emitted in. Node upserts first and node removals last is what
#: makes the batch safe for a receiver with foreign keys.
_ORDER = {
    ("node", "upsert"): 0,
    ("edge", "upsert"): 1,
    ("edge", "remove"): 2,
    ("node", "remove"): 3,
}


class Sink(Protocol):
    """Somewhere a delta can be sent. ``push`` returns the items it confirmed."""

    name: str

    def push(self, items: list[dict[str, Any]], run_id: str) -> list[dict[str, Any]]: ...


def order_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort a delta into referentially-safe order. Stable within each group."""
    return sorted(items, key=lambda i: (_ORDER.get((i["entity"], i["op"]), 9), i["id"]))


def to_ndjson(items: list[dict[str, Any]], run_id: str) -> str:
    """Render a delta as the NDJSON body described in this module's docstring."""
    counts: dict[str, int] = {}
    for i in items:
        counts[f"{i['entity']}_{i['op']}"] = counts.get(f"{i['entity']}_{i['op']}", 0) + 1

    lines = [
        json.dumps(
            {
                "type": "header",
                "run_id": run_id,
                "schema_version": WIRE_VERSION,
                "counts": counts,
            },
            sort_keys=True,
        )
    ]
    for i in order_items(items):
        rec: dict[str, Any] = {"type": i["entity"], "op": i["op"], "id": i["id"]}
        if i["op"] == "upsert":
            rec["body"] = i["body"]
        lines.append(json.dumps(rec, sort_keys=True, default=str))
    lines.append(json.dumps({"type": "footer", "items": len(items)}, sort_keys=True))
    return "\n".join(lines) + "\n"


@dataclass(slots=True)
class HttpSink:
    """POST the delta as NDJSON to one endpoint.

    Batched because a first full sync of a large estate is one enormous body
    otherwise, and a receiver that streams still has to hold the connection open for
    it. Each batch is independently idempotent, so a failure part-way leaves the
    unconfirmed batches queued and loses nothing.
    """

    url: str
    token_env: str = "TOPO_SINK_TOKEN"
    batch: int = 2000
    timeout: int = 60
    retries: int = 3
    name: str = "http"

    def push(self, items: list[dict[str, Any]], run_id: str) -> list[dict[str, Any]]:
        if not self.url:
            raise SystemExit(
                "no sink configured — set sink.url in .topo/config.yaml, "
                "or run `topo sync` without --push to stay local-only"
            )
        ordered = order_items(items)
        confirmed: list[dict[str, Any]] = []
        for start in range(0, len(ordered), self.batch):
            chunk = ordered[start : start + self.batch]
            self._post(to_ndjson(chunk, run_id))
            confirmed.extend(chunk)
        return confirmed

    def _post(self, body: str) -> None:
        headers = {"Content-Type": "application/x-ndjson"}
        token = os.environ.get(self.token_env)
        if token:
            headers["Authorization"] = f"Bearer {token}"

        last: Exception | None = None
        for attempt in range(self.retries):
            req = urllib.request.Request(
                self.url, data=body.encode(), headers=headers, method="POST"
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                    if 200 <= resp.status < 300:
                        return
                    last = RuntimeError(f"sink returned HTTP {resp.status}")
            except urllib.error.HTTPError as e:
                # 4xx is our bug (bad payload, bad auth) and will not fix itself;
                # retrying it just delays the error message. 5xx and timeouts are
                # transient, so those back off and try again.
                if 400 <= e.code < 500:
                    raise SystemExit(f"sink rejected the delta: HTTP {e.code} {e.reason}") from e
                last = e
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last = e
            if attempt < self.retries - 1:
                time.sleep(2**attempt)
        raise SystemExit(f"sink push failed after {self.retries} attempts: {last}")


@dataclass(slots=True)
class FileSink:
    """Write the delta to a local NDJSON file instead of posting it.

    The offline stand-in: it exercises the same serialization path so a delta can be
    inspected, diffed in review, or handed to a loader out-of-band, and it is what
    the tests assert against.
    """

    path: str
    name: str = "file"

    def push(self, items: list[dict[str, Any]], run_id: str) -> list[dict[str, Any]]:
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        tmp = f"{self.path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(to_ndjson(items, run_id))
        os.replace(tmp, self.path)
        return list(items)


def build(spec: dict[str, Any], export_dir: str) -> Sink:
    """Construct the sink named by ``.topo/config.yaml``."""
    kind = (spec.get("kind") or "http").lower()
    if kind == "http":
        return HttpSink(
            url=spec.get("url") or "",
            token_env=spec.get("token_env") or "TOPO_SINK_TOKEN",
            batch=int(spec.get("batch") or 2000),
            timeout=int(spec.get("timeout") or 60),
        )
    if kind == "file":
        return FileSink(path=spec.get("path") or os.path.join(export_dir, "delta.ndjson"))
    raise SystemExit(f"unknown sink kind '{kind}' (choose: http, file)")
