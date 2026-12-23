"""Layered graph layout, computed server-side so its guarantees are testable.

The browser receives coordinates and draws them. Putting the layout here rather than in
the page is the difference between "looks fine when I tried it" and two invariants the
test suite proves on every build:

* **No box overlaps another box.** Nodes occupy distinct row slots within a layer.
* **No edge passes through a box.** Every drawn segment connects ADJACENT layers, and an
  edge spanning more layers is broken over virtual waypoints that each reserve a row slot
  of their own. The reserved slot is the clearance — nothing else can be placed there.

This is the Sugiyama pipeline reduced to what a bounded diagram needs: layer assignment,
virtual waypoints for long edges, barycenter ordering to cut crossings, then coordinates.
Deliberately not a force simulation: those settle differently on every reload, have no
overlap guarantee at all, and are the thing most likely to hang on a large graph.

PURE MODULE: no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: Box geometry, in SVG user units. The browser scales the whole canvas, so these are
#: fixed and the layout is resolution-independent.
BOX_W = 190
BOX_H = 24
#: Characters that fit inside a box at the diagram's font size. Derived here rather than
#: in the page so the label is shortened once, server-side, where it is tested — and so
#: the budget stays tied to BOX_W instead of drifting from it.
LABEL_CHARS = 28

#: Horizontal distance between layers. Must exceed BOX_W or adjacent layers would touch.
COL_W = 250
#: Vertical distance between row slots. Must exceed BOX_H or stacked boxes would touch.
ROW_H = 34
PAD_X = 24
PAD_Y = 40

#: Hard ceiling on layer-assignment iterations. A cyclic graph would otherwise push
#: nodes rightward forever; real topology is cyclic, so this is the normal case, not a
#: guard against malformed input.
MAX_LAYERS = 24

#: Barycenter sweeps. Safe to raise because the best ordering seen is kept rather than
#: the last one — barycenter oscillates, so "more sweeps" is otherwise not monotonic.
SWEEPS = 8

#: Marker standing in for "detour through the gap" in an edge's chain. Not a node, so it
#: is skipped by ordering and expanded to real points during coordinate assignment.
SIDE = "\x00side"


@dataclass(slots=True)
class Placed:
    """One laid-out box."""

    node_id: str
    layer: int
    slot: int
    x: float
    y: float
    #: Relationships this node has to nodes the cap left out. Without it a node whose
    #: only neighbours were omitted draws as ISOLATED, which is not a smaller truth but
    #: a different and wrong one — "connects to nothing" is a finding in this tool.
    hidden_degree: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "x": self.x,
            "y": self.y,
            "w": BOX_W,
            "h": BOX_H,
            "layer": self.layer,
            "hidden_degree": self.hidden_degree,
        }


@dataclass(slots=True)
class Routed:
    """One laid-out edge, as the polyline the browser should stroke."""

    edge_id: str
    points: list[tuple[float, float]]
    #: True when the edge runs right-to-left (its target sits in an earlier layer).
    backward: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "edge_id": self.edge_id,
            "points": [[round(x, 1), round(y, 1)] for x, y in self.points],
            "backward": self.backward,
        }


@dataclass(slots=True)
class Layout:
    nodes: dict[str, Placed] = field(default_factory=dict)
    edges: list[Routed] = field(default_factory=list)
    width: float = 0
    height: float = 0
    #: Node ids that were dropped to honour the cap, and why the rest were chosen.
    omitted: int = 0
    crossings: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "nodes": [p.as_dict() for p in self.nodes.values()],
            "edges": [e.as_dict() for e in self.edges],
            "width": self.width,
            "height": self.height,
            "omitted": self.omitted,
            "crossings": self.crossings,
            "box": {"w": BOX_W, "h": BOX_H},
        }


def layered(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    cap: int = 120,
) -> Layout:
    """Lay out a bounded slice of the graph.

    When there are more nodes than ``cap``, the **most connected** are kept. Truncating
    by arbitrary order fills a diagram with isolated boxes, which is the least
    informative thing it could show; the connected core is the part worth drawing.
    """
    picked, kept_edges, omitted, hidden = _select(nodes, edges, cap)
    if not picked:
        return Layout(width=PAD_X * 2, height=PAD_Y * 2)

    # Cycles are removed BEFORE layering, not tolerated during it. Relaxing to a
    # fixpoint on a cyclic graph pushes every member to the iteration ceiling, so a
    # dense cycle collapses into one layer - and edges within a single layer are the
    # exact case that produces a line drawn down through a column of boxes.
    dag = _break_cycles(picked, kept_edges)
    layer = _assign_layers(picked, dag)
    order, routes = _order(picked, kept_edges, layer)
    return _coordinates(picked, layer, order, routes, omitted, hidden)


# ---------------------------------------------------------------------------
# 1. selection
# ---------------------------------------------------------------------------


def _select(
    nodes: list[dict[str, Any]], edges: list[dict[str, Any]], cap: int
) -> tuple[list[str], list[dict[str, Any]], int, dict[str, int]]:
    ids = {n["node_id"] for n in nodes}
    usable = [
        e
        for e in edges
        if e["from_id"] in ids and e["to_id"] in ids and e["from_id"] != e["to_id"]
    ]

    degree: dict[str, int] = dict.fromkeys(ids, 0)
    for e in usable:
        degree[e["from_id"]] += 1
        degree[e["to_id"]] += 1

    # Sort by degree, then by id so the result is deterministic: the same graph must
    # produce the same picture every time, or a diagram cannot be compared to itself.
    ranked = sorted(ids, key=lambda i: (-degree[i], i))
    keep = set(ranked[:cap])
    kept = [e for e in usable if e["from_id"] in keep and e["to_id"] in keep]

    # Relationships that cross the cap boundary. Counted per surviving node so the
    # diagram can say "+N elsewhere" rather than drawing a connected resource as an
    # isolated box — the difference between a bounded view and a misleading one.
    hidden: dict[str, int] = dict.fromkeys(keep, 0)
    for e in usable:
        a_in, b_in = e["from_id"] in keep, e["to_id"] in keep
        if a_in and not b_in:
            hidden[e["from_id"]] += 1
        elif b_in and not a_in:
            hidden[e["to_id"]] += 1

    # Preserve caller order among the kept nodes for stable tie-breaking downstream.
    picked = [n["node_id"] for n in nodes if n["node_id"] in keep]
    return picked, kept, len(ids) - len(keep), hidden


# ---------------------------------------------------------------------------
# 2. layer assignment
# ---------------------------------------------------------------------------


def _break_cycles(
    picked: list[str], edges: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return the edge set with back-edges reversed, making it acyclic.

    Real topology is cyclic — a VPC contains a subnet containing an ENI attached to an
    instance contained in the VPC — so this is the normal case rather than a guard
    against malformed input. An iterative DFS marks any edge pointing at a node still on
    the stack as a back-edge and flips it for layering purposes only; the drawn edge
    keeps its true direction.
    """
    succ: dict[str, list[str]] = {n: [] for n in picked}
    for e in edges:
        succ[e["from_id"]].append(e["to_id"])

    WHITE, GREY, BLACK = 0, 1, 2
    colour = dict.fromkeys(picked, WHITE)
    back: set[tuple[str, str]] = set()

    for root in picked:
        if colour[root] != WHITE:
            continue
        # Explicit stack: a recursive DFS blows Python's limit on a long dependency
        # chain, and 120 nodes of real topology can easily be one.
        stack: list[tuple[str, int]] = [(root, 0)]
        colour[root] = GREY
        while stack:
            node, i = stack[-1]
            kids = succ[node]
            if i < len(kids):
                stack[-1] = (node, i + 1)
                kid = kids[i]
                if colour[kid] == GREY:
                    back.add((node, kid))
                elif colour[kid] == WHITE:
                    colour[kid] = GREY
                    stack.append((kid, 0))
            else:
                colour[node] = BLACK
                stack.pop()

    return [
        {**e, "from_id": e["to_id"], "to_id": e["from_id"]}
        if (e["from_id"], e["to_id"]) in back
        else e
        for e in edges
    ]


def _assign_layers(picked: list[str], dag: list[dict[str, Any]]) -> dict[str, int]:
    """Longest-path layering over the acyclic edge set.

    The ceiling remains as a backstop: :func:`_break_cycles` removes cycles reachable by
    DFS, and a bound means a gap in that reasoning degrades the picture rather than
    hanging the request.
    """
    layer = dict.fromkeys(picked, 0)
    for _ in range(MAX_LAYERS):
        moved = False
        for e in dag:
            want = layer[e["from_id"]] + 1
            if want < MAX_LAYERS and layer[e["to_id"]] < want:
                layer[e["to_id"]] = want
                moved = True
        if not moved:
            break
    return _tighten(picked, dag, layer)


def _tighten(
    picked: list[str], dag: list[dict[str, Any]], layer: dict[str, int]
) -> dict[str, int]:
    """Pull each node as late as its successors allow, shortening spanning edges.

    Longest-path layering places a node as EARLY as possible, which maximizes the span
    of its outgoing edges — and every layer an edge spans costs a virtual waypoint, which
    occupies a row slot. On a real estate that inflated the tallest layer from 57 real
    nodes to ~108 slots and made the canvas three times taller than it needed to be.
    Minimizing waypoints is a stated goal of the layering step for exactly this reason.
    """
    succ: dict[str, list[str]] = {}
    pred: dict[str, list[str]] = {}
    for e in dag:
        succ.setdefault(e["from_id"], []).append(e["to_id"])
        pred.setdefault(e["to_id"], []).append(e["from_id"])

    # Latest first, so a node is moved only after the successors it must stay behind.
    for nid in sorted(picked, key=lambda n: -layer[n]):
        outs = succ.get(nid)
        if not outs:
            continue
        latest = min(layer[s] for s in outs) - 1
        earliest = max((layer[p] for p in pred.get(nid, ())), default=-1) + 1
        if latest > layer[nid] and latest >= earliest:
            layer[nid] = latest

    # Re-base so the first layer is 0; tightening can leave a gap at the front.
    shift = min(layer.values(), default=0)
    return {k: v - shift for k, v in layer.items()}


# ---------------------------------------------------------------------------
# 3. ordering, with virtual waypoints
# ---------------------------------------------------------------------------


def _order(
    picked: list[str], edges: list[dict[str, Any]], layer: dict[str, int]
) -> tuple[dict[int, list[str]], list[tuple[str, list[str]]]]:
    """Assign a slot order per layer, and expand long edges over virtual waypoints.

    Returns ``(layer -> ordered ids, [(edge_id, chain_of_ids)])``. A chain never skips a
    layer, which is the property that keeps an edge out of every box.
    """
    slots: dict[int, list[str]] = {}
    for nid in picked:
        slots.setdefault(layer[nid], []).append(nid)

    routes: list[tuple[str, list[str]]] = []
    virtual = 0
    for e in edges:
        a, b = layer[e["from_id"]], layer[e["to_id"]]
        if a == b:
            # Same layer. Drawn as a direct segment this is a vertical line down the
            # column, straight through every box between the two — the defect the
            # invariant test caught. It is instead detoured into the gap to the right,
            # which contains no boxes by construction (COL_W > BOX_W). Flagged rather
            # than given waypoints because it needs no slot: the gap is already clear.
            routes.append((e["edge_id"], [e["from_id"], SIDE, e["to_id"]]))
            continue
        if abs(b - a) == 1:
            routes.append((e["edge_id"], [e["from_id"], e["to_id"]]))
            continue
        step = 1 if b > a else -1
        chain = [e["from_id"]]
        for lv in range(a + step, b, step):
            vid = f"\x00v{virtual}"
            virtual += 1
            layer[vid] = lv
            slots.setdefault(lv, []).append(vid)
            chain.append(vid)
        chain.append(e["to_id"])
        routes.append((e["edge_id"], chain))

    _barycenter(slots, routes)
    return slots, routes


def _barycenter(
    slots: dict[int, list[str]], routes: list[tuple[str, list[str]]]
) -> None:
    """Reduce crossings by repeatedly sorting each layer to its neighbours' average slot.

    Only adjacent-layer links matter, and after waypoint expansion every link IS
    adjacent — which is the other reason the expansion is worth doing.
    """
    adj: dict[str, list[str]] = {}
    for _eid, chain in routes:
        real = [n for n in chain if n != SIDE]
        for u, v in zip(real, real[1:], strict=False):
            adj.setdefault(u, []).append(v)
            adj.setdefault(v, []).append(u)

    chains = [(eid, [n for n in chain if n != SIDE]) for eid, chain in routes]
    best = {lv: list(ids) for lv, ids in slots.items()}
    best_score = count_crossings(slots, chains)

    for sweep in range(SWEEPS):
        layers = sorted(slots)
        if sweep % 2:
            layers.reverse()
        for lv in layers:
            index = {nid: i for lay in slots for i, nid in enumerate(slots[lay])}
            here = slots[lv]

            def key(nid: str, _index=index) -> tuple[float, str]:
                near = [_index[n] for n in adj.get(nid, ()) if n in _index]
                # A node with no neighbours keeps its place rather than jumping to 0,
                # which would pile every isolated node at the top of its layer.
                mean = sum(near) / len(near) if near else _index[nid]
                return (mean, nid)

            here.sort(key=key)

        # Barycenter is not monotonic — it oscillates, and on a real estate the eighth
        # sweep was measurably WORSE than the fourth. Keeping the best ordering seen
        # makes more sweeps never a regression, so the count can be raised safely.
        score = count_crossings(slots, chains)
        if score < best_score:
            best, best_score = {lv: list(ids) for lv, ids in slots.items()}, score

    slots.clear()
    slots.update(best)


# ---------------------------------------------------------------------------
# 4. coordinates
# ---------------------------------------------------------------------------


def _coordinates(
    picked: list[str],
    layer: dict[str, int],
    slots: dict[int, list[str]],
    routes: list[tuple[str, list[str]]],
    omitted: int,
    hidden: dict[str, int],
) -> Layout:
    real = set(picked)
    tallest = max((len(v) for v in slots.values()), default=1)

    #: Centre each layer vertically. Purely cosmetic - the overlap guarantee comes from
    #: distinct slots, not from where the stack starts.
    pos: dict[str, tuple[float, float]] = {}
    for lv, ids in slots.items():
        offset = (tallest - len(ids)) / 2
        for i, nid in enumerate(ids):
            pos[nid] = (
                PAD_X + lv * COL_W,
                PAD_Y + (offset + i) * ROW_H,
            )

    out = Layout(omitted=omitted)
    for nid in picked:
        x, y = pos[nid]
        out.nodes[nid] = Placed(
            node_id=nid, layer=layer[nid], slot=0, x=x, y=y,
            hidden_degree=hidden.get(nid, 0),
        )

    #: Lane offsets so two same-layer detours in one column do not sit on top of each
    #: other. Cosmetic only - any lane in the gap is box-free.
    lanes: dict[int, int] = {}

    for eid, chain in routes:
        if SIDE in chain:
            src, dst = chain[0], chain[-1]
            (sx, sy), (dx, dy) = pos[src], pos[dst]
            lv = layer[src]
            lane = lanes.get(lv, 0)
            lanes[lv] = lane + 1
            gap = COL_W - BOX_W
            # Stay strictly inside the gap: at least 6 units clear of both boxes, and
            # lanes wrap so an unbounded fan-out cannot walk into the next column.
            bx = sx + BOX_W + 6 + (lane * 9) % max(1, gap - 12)
            pts = [
                (sx + BOX_W, sy + BOX_H / 2),
                (bx, sy + BOX_H / 2),
                (bx, dy + BOX_H / 2),
                (dx + BOX_W, dy + BOX_H / 2),
            ]
            out.edges.append(Routed(edge_id=eid, points=pts, backward=dy < sy))
            continue

        forward = layer[chain[-1]] > layer[chain[0]]
        pts = []
        for i, nid in enumerate(chain):
            x, y = pos[nid]
            cy = y + BOX_H / 2
            if nid not in real:
                # A waypoint SPANS its layer's box strip rather than being a point
                # inside it. As a point, the segments either side sloped across the
                # strip at a changing y and clipped boxes in that same layer; as a pair,
                # the crossing is horizontal at the reserved slot's y, where no box can
                # be, and all the sloping happens in the box-free gaps.
                pts.extend(
                    [(x, cy), (x + BOX_W, cy)] if forward else [(x + BOX_W, cy), (x, cy)]
                )
            elif i == 0:
                pts.append((x + BOX_W, cy) if forward else (x, cy))
            else:
                pts.append((x, cy) if forward else (x + BOX_W, cy))
        out.edges.append(Routed(edge_id=eid, points=pts, backward=not forward))

    # Size the canvas from what was actually drawn rather than from the layer count: the
    # side detours reach past the last column, and a box or line outside the viewBox is
    # invisible, which reads as missing data.
    xs = [p.x + BOX_W for p in out.nodes.values()] + [
        x for e in out.edges for x, _y in e.points
    ]
    ys = [p.y + BOX_H for p in out.nodes.values()] + [
        y for e in out.edges for _x, y in e.points
    ]
    out.width = max(xs, default=BOX_W) + PAD_X
    out.height = max(max(ys, default=BOX_H) + PAD_Y, PAD_Y * 2 + tallest * ROW_H)
    out.crossings = count_crossings(slots, [(e, [n for n in c if n != SIDE]) for e, c in routes])
    return out


def count_crossings(
    slots: dict[int, list[str]], routes: list[tuple[str, list[str]]]
) -> int:
    """Edge crossings between adjacent layers. Reported so the quality is measurable.

    Not used by the layout; exposed so a test can assert that ordering actually helps
    rather than trusting that it does.
    """
    index = {nid: i for ids in slots.values() for i, nid in enumerate(ids)}
    pairs: dict[int, list[tuple[int, int]]] = {}
    layer_of = {nid: lv for lv, ids in slots.items() for nid in ids}
    for _eid, chain in routes:
        for u, v in zip(chain, chain[1:], strict=False):
            lv = min(layer_of[u], layer_of[v])
            pairs.setdefault(lv, []).append((index[u], index[v]))

    total = 0
    for links in pairs.values():
        for i, (a1, b1) in enumerate(links):
            for a2, b2 in links[i + 1 :]:
                if (a1 - a2) * (b1 - b2) < 0:
                    total += 1
    return total


__all__ = ["BOX_H", "BOX_W", "Layout", "count_crossings", "layered"]
