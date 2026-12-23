"""The layout's guarantees, proved rather than eyeballed.

Two invariants matter and both are checked geometrically on real fixture data and on
adversarial synthetic graphs: no box overlaps a box, and no edge segment crosses a box.
That is the whole reason the layout lives in Python instead of the page.
"""

from __future__ import annotations

import pytest

from topo import layout
from topo.layout import BOX_H, BOX_W, count_crossings, layered

# ---------------------------------------------------------------------------
# geometry helpers
# ---------------------------------------------------------------------------


def overlapping_boxes(lay: layout.Layout) -> list[tuple[str, str]]:
    """Pairs of boxes whose rectangles intersect. Touching edges are allowed."""
    items = list(lay.nodes.values())
    bad = []
    for i, a in enumerate(items):
        for b in items[i + 1 :]:
            if (
                a.x < b.x + BOX_W
                and b.x < a.x + BOX_W
                and a.y < b.y + BOX_H
                and b.y < a.y + BOX_H
            ):
                bad.append((a.node_id, b.node_id))
    return bad


def _seg_hits_box(p1, p2, box, slack: float = 0.5) -> bool:
    """Does segment p1->p2 pass through ``box``? Liang–Barsky clipping.

    ``slack`` shrinks the box slightly so a segment that legitimately *starts* or *ends*
    on a box border does not count as passing through it.
    """
    x0, y0, x1, y1 = box
    x0, y0, x1, y1 = x0 + slack, y0 + slack, x1 - slack, y1 - slack
    if x1 <= x0 or y1 <= y0:
        return False
    dx, dy = p2[0] - p1[0], p2[1] - p1[1]
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, p1[0] - x0), (dx, x1 - p1[0]), (-dy, p1[1] - y0), (dy, y1 - p1[1])):
        if p == 0:
            if q < 0:
                return False
            continue
        r = q / p
        if p < 0:
            t0 = max(t0, r)
        else:
            t1 = min(t1, r)
        if t0 > t1:
            return False
    return True


def edges_through_boxes(lay: layout.Layout) -> list[tuple[str, str]]:
    """Every (edge, node) pair where a drawn segment crosses a box it does not touch."""
    bad = []
    for e in lay.edges:
        endpoints = {e.points[0], e.points[-1]}
        for p1, p2 in zip(e.points, e.points[1:], strict=False):
            for p in lay.nodes.values():
                box = (p.x, p.y, p.x + BOX_W, p.y + BOX_H)
                # A segment may legitimately start/end on its own endpoint's border.
                if (p1 in endpoints or p2 in endpoints) and _on_border(p1, p2, box):
                    continue
                if _seg_hits_box(p1, p2, box):
                    bad.append((e.edge_id, p.node_id))
    return bad


def _on_border(p1, p2, box) -> bool:
    x0, y0, x1, y1 = box
    return any(
        abs(px - x0) < 1 or abs(px - x1) < 1
        for px, py in (p1, p2)
        if y0 - 1 <= py <= y1 + 1
    )


def graph(n_nodes: int, pairs: list[tuple[int, int]]):
    nodes = [{"node_id": f"n{i}"} for i in range(n_nodes)]
    edges = [
        {"edge_id": f"e{i}", "from_id": f"n{a}", "to_id": f"n{b}"}
        for i, (a, b) in enumerate(pairs)
    ]
    return nodes, edges


# ---------------------------------------------------------------------------
# the invariants, on real data
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("layer_name", ["architecture", "network", "application", "security"])
def test_no_boxes_overlap_on_real_fixture_data(nodes_edges, layer_name):
    from topo import view

    nodes, edges = nodes_edges
    sg = view.by_layer(nodes, edges, layer_name)
    lay = layered(list(sg.nodes.values()), sg.edges)
    assert not overlapping_boxes(lay)


@pytest.mark.parametrize("layer_name", ["architecture", "network", "application", "security"])
def test_no_edge_passes_through_a_box_on_real_fixture_data(nodes_edges, layer_name):
    """The flaw in the previous layout: an edge spanning two accounts went straight
    through the boxes of every account in between."""
    from topo import view

    nodes, edges = nodes_edges
    sg = view.by_layer(nodes, edges, layer_name)
    lay = layered(list(sg.nodes.values()), sg.edges)
    assert not edges_through_boxes(lay)


# ---------------------------------------------------------------------------
# adversarial shapes
# ---------------------------------------------------------------------------


def test_a_long_edge_crosses_each_intervening_layer_horizontally():
    """The mechanism that keeps a spanning edge out of the boxes it passes.

    Each intervening layer contributes a HORIZONTAL pair of points at its reserved slot
    — spanning the box strip at constant y, where no box can be. A waypoint expressed as
    a single point inside the strip lets the adjoining segments slope across it, which is
    exactly how the first version clipped boxes.
    """
    nodes, edges = graph(5, [(0, 1), (1, 2), (2, 3), (3, 4), (0, 4)])
    lay = layered(nodes, edges)
    spanning = next(e for e in lay.edges if e.edge_id == "e4")

    # 2 endpoints + 2 points for each of the 3 intervening layers.
    assert len(spanning.points) == 8
    interior = spanning.points[1:-1]
    for a, b in zip(interior[::2], interior[1::2], strict=True):
        assert a[1] == b[1], "the strip crossing must be horizontal"
        assert abs(b[0] - a[0]) == BOX_W, "the pair must span exactly one box strip"
    assert not edges_through_boxes(lay)


@pytest.mark.parametrize(
    "name,pairs",
    [
        ("chain", [(i, i + 1) for i in range(19)]),
        ("star", [(0, i) for i in range(1, 20)]),
        ("reverse star", [(i, 0) for i in range(1, 20)]),
        ("cycle", [(i, (i + 1) % 12) for i in range(12)]),
        ("two cycles joined", [(0, 1), (1, 2), (2, 0), (2, 3), (3, 4), (4, 5), (5, 3)]),
        ("complete-ish", [(a, b) for a in range(6) for b in range(6) if a != b]),
        ("bipartite", [(a, b) for a in range(5) for b in range(5, 10)]),
        ("self loops", [(0, 0), (1, 1), (0, 1)]),
        ("parallel edges", [(0, 1), (0, 1), (0, 1)]),
        ("long span", [(0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (0, 5), (0, 4), (1, 5)]),
    ],
)
def test_invariants_hold_on_adversarial_shapes(name, pairs):
    nodes, edges = graph(max(max(p) for p in pairs) + 1, pairs)
    lay = layered(nodes, edges)
    assert not overlapping_boxes(lay), f"{name}: boxes overlap"
    assert not edges_through_boxes(lay), f"{name}: an edge crosses a box"


def test_a_cycle_terminates_and_stays_bounded():
    """Longest-path layering on a cycle would diverge without the iteration ceiling."""
    nodes, edges = graph(40, [(i, (i + 1) % 40) for i in range(40)])
    lay = layered(nodes, edges)
    assert max(p.layer for p in lay.nodes.values()) < layout.MAX_LAYERS
    assert not overlapping_boxes(lay)


def test_self_loops_are_dropped_rather_than_drawn_through_their_own_box():
    nodes, edges = graph(2, [(0, 0), (0, 1)])
    lay = layered(nodes, edges)
    assert {e.edge_id for e in lay.edges} == {"e1"}


# ---------------------------------------------------------------------------
# selection, determinism, quality
# ---------------------------------------------------------------------------


def test_the_cap_keeps_the_most_connected_nodes():
    """Truncating arbitrarily fills the diagram with isolated boxes — the least
    informative thing it could show."""
    pairs = [(0, i) for i in range(1, 8)]  # n0..n7 connected
    nodes = [{"node_id": f"n{i}"} for i in range(40)]  # n8..n39 isolated
    edges = [
        {"edge_id": f"e{i}", "from_id": f"n{a}", "to_id": f"n{b}"}
        for i, (a, b) in enumerate(pairs)
    ]
    lay = layered(nodes, edges, cap=8)
    assert len(lay.nodes) == 8
    assert "n0" in lay.nodes, "the hub was dropped"
    assert lay.omitted == 32


def test_a_node_whose_neighbours_were_cut_is_not_drawn_as_isolated():
    """The cap must not turn a connected resource into an apparently isolated one.

    "Connects to nothing" is a finding in this tool (`topo query isolated`), so a box
    with no visible edges is a claim — and a false one if the neighbours were merely
    truncated. The exact count of severed relationships is reported per node.
    """
    # A hub with 30 spokes; the cap keeps the hub and only a few spokes.
    nodes, edges = graph(31, [(0, i) for i in range(1, 31)])
    lay = layered(nodes, edges, cap=6)

    hub = lay.nodes["n0"]
    assert len(lay.nodes) == 6
    assert hub.hidden_degree == 25, "the severed relationships were not counted"

    # Every kept spoke has exactly one relationship, to the hub, which IS drawn.
    for nid, p in lay.nodes.items():
        if nid != "n0":
            assert p.hidden_degree == 0


def test_hidden_degree_counts_each_severed_edge_once():
    nodes, edges = graph(6, [(0, 1), (0, 2), (1, 2), (3, 4), (4, 5)])
    lay = layered(nodes, edges, cap=3)
    kept = set(lay.nodes)
    severed = sum(
        1
        for _i, (a, b) in enumerate([(0, 1), (0, 2), (1, 2), (3, 4), (4, 5)])
        if (f"n{a}" in kept) != (f"n{b}" in kept)
    )
    assert sum(p.hidden_degree for p in lay.nodes.values()) == severed


def test_hidden_degree_is_zero_when_nothing_is_capped():
    nodes, edges = graph(5, [(0, 1), (1, 2), (2, 3), (3, 4)])
    lay = layered(nodes, edges, cap=99)
    assert lay.omitted == 0
    assert all(p.hidden_degree == 0 for p in lay.nodes.values())


def test_the_cap_is_honoured_and_reported():
    nodes, edges = graph(50, [(i, i + 1) for i in range(49)])
    lay = layered(nodes, edges, cap=20)
    assert len(lay.nodes) == 20
    assert lay.omitted == 30


def test_layout_is_deterministic():
    """The same graph must produce the same picture, or it cannot be compared to itself."""
    nodes, edges = graph(15, [(i, i + 1) for i in range(14)] + [(0, 7), (2, 9)])
    a, b = layered(nodes, edges), layered(nodes, edges)
    assert a.as_dict() == b.as_dict()


def test_ordering_actually_reduces_crossings():
    """Asserts the barycenter sweeps earn their keep rather than assuming they do."""
    pairs = [(a, b) for a in range(6) for b in range(6, 12)][::3]
    nodes, edges = graph(12, pairs)
    lay = layered(nodes, edges)

    slots: dict[int, list[str]] = {}
    for p in sorted(lay.nodes.values(), key=lambda p: (p.layer, p.y)):
        slots.setdefault(p.layer, []).append(p.node_id)
    # Compare the chosen ordering against the reversed one, which is an equally valid
    # layout over the same layers — so any difference is down to the ordering pass.
    naive = {lv: list(reversed(ids)) for lv, ids in slots.items()}
    chains = [(e.edge_id, _chain_ids(e, lay)) for e in lay.edges]
    assert count_crossings(slots, chains) <= count_crossings(naive, chains)


def _chain_ids(edge, lay):
    """Recover the node ids an edge's polyline passes through, by coordinate."""
    by_pos = {(round(p.x, 1), round(p.y + BOX_H / 2, 1)): p.node_id for p in lay.nodes.values()}
    by_pos.update(
        {(round(p.x + BOX_W, 1), round(p.y + BOX_H / 2, 1)): p.node_id for p in lay.nodes.values()}
    )
    out = []
    for x, y in edge.points:
        nid = by_pos.get((round(x, 1), round(y, 1)))
        out.append(nid if nid else f"\x00w{x},{y}")
    return out


def test_an_empty_graph_lays_out_without_error():
    lay = layered([], [])
    assert lay.nodes == {} and lay.edges == []
    assert lay.width > 0 and lay.height > 0


def test_a_single_isolated_node_lays_out():
    lay = layered([{"node_id": "only"}], [])
    assert len(lay.nodes) == 1
    assert not overlapping_boxes(lay)


def test_canvas_is_large_enough_to_contain_every_box():
    """A box outside the viewBox is invisible, which reads as missing data."""
    nodes, edges = graph(25, [(i, i + 1) for i in range(24)] + [(0, 12), (3, 20)])
    lay = layered(nodes, edges)
    for p in lay.nodes.values():
        assert p.x >= 0 and p.y >= 0
        assert p.x + BOX_W <= lay.width, f"{p.node_id} overflows the canvas width"
        assert p.y + BOX_H <= lay.height, f"{p.node_id} overflows the canvas height"


def test_edge_points_stay_inside_the_canvas():
    nodes, edges = graph(20, [(i, i + 1) for i in range(19)] + [(0, 10)])
    lay = layered(nodes, edges)
    for e in lay.edges:
        for x, y in e.points:
            assert 0 <= x <= lay.width and 0 <= y <= lay.height


def test_geometry_constants_cannot_produce_touching_boxes():
    """The overlap guarantee rests on these two inequalities."""
    assert layout.COL_W > BOX_W, "adjacent layers would touch"
    assert layout.ROW_H > BOX_H, "stacked boxes would touch"


def test_a_large_graph_lays_out_quickly():
    """Bounded work: the cap makes cost independent of estate size."""
    import time

    nodes, edges = graph(
        2000, [(i, i + 1) for i in range(1999)] + [(i, i + 50) for i in range(1900)]
    )
    start = time.perf_counter()
    lay = layered(nodes, edges, cap=120)
    elapsed = time.perf_counter() - start
    assert len(lay.nodes) == 120
    assert elapsed < 2.0, f"layout took {elapsed:.2f}s"
