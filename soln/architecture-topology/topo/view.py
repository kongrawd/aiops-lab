"""Layer 5 - one bounded renderer, parameterized by layer and scope.

A real estate is thousands of nodes, so every view here is BOUNDED and says so when
it truncates. An unbounded render of a real graph is a hairball that answers nothing,
and silently cutting it off is worse than saying "12 more".

Three selectors produce a :class:`Subgraph`; two renderers turn one into text or
Mermaid. That is the whole module — the previous design had a separate text and
Mermaid implementation per view, five of each, and they drifted.

**The layer rule**, which is the one thing here worth reading twice:

    edges = every edge whose `layers` contains the layer
    nodes = every node whose `layers` contains the layer, PLUS both endpoints
            of those edges (endpoints from elsewhere are flagged `boundary`)

Driving the view from EDGE layers and pulling endpoints in is what keeps a
cross-layer relationship visible. ``Compute -ASSUMES-> Role`` lives in the security
layer; a Compute node does not. Intersecting node layers instead — the design that
looks right — would drop that edge from the security view and from every other view
too, hiding exactly the fact a security reviewer opened the view to find.

PURE MODULE: no I/O, no store access. Takes rows, returns strings.
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

from topo.model.taxonomy import is_transitable

Row = dict[str, Any]

#: Default cap on nodes in one rendered view. Chosen to stay readable in a terminal
#: and in a Mermaid diagram; both stop being useful well before a thousand nodes.
MAX_NODES = 300


@dataclass(slots=True)
class Subgraph:
    """A bounded slice of the graph, with what was left out recorded."""

    nodes: dict[str, Row] = field(default_factory=dict)
    edges: list[Row] = field(default_factory=list)
    #: Nodes present only because an edge in this view ends there. They belong to
    #: another layer and are rendered dimmer / marked, never silently blended in.
    boundary: set[str] = field(default_factory=set)
    truncated: dict[str, int] = field(default_factory=dict)
    title: str = ""

    @property
    def primary(self) -> list[Row]:
        return [n for nid, n in self.nodes.items() if nid not in self.boundary]


def fit(text: str, limit: int) -> str:
    """Shorten ``text`` to ``limit`` characters, keeping the TAIL.

    Keeping the tail is the whole point. Cloud identifiers are prefix-heavy — every ARN
    in a region and account shares the same first forty characters, and every resource in
    a CloudFormation stack shares the stack's name — so a head-truncated label collapses
    distinct resources into the same string. The tail is where they differ.
    """
    text = str(text)
    if len(text) <= limit:
        return text
    return "…" + text[-(limit - 1) :]


def label(node: Row, limit: int = 44) -> str:
    """Human-readable name for a node, falling back through what is available.

    Both the name and the id are shortened tail-first; a resource NAME can be
    prefix-heavy too (``aws-controltower-NotificationForwarder-…``).
    """
    name = node.get("name")
    return fit(name if name else (node.get("node_id") or "?"), limit)


def _has_layer(row: Row, layer: str | None) -> bool:
    if layer is None:
        return True
    layers = row.get("layers") or []
    return layer in layers


# ---------------------------------------------------------------------------
# selectors
# ---------------------------------------------------------------------------


def by_layer(
    nodes: list[Row],
    edges: list[Row],
    layer: str,
    *,
    tenant: str | None = None,
    kind: str | None = None,
    max_nodes: int = MAX_NODES,
) -> Subgraph:
    """The subgraph for one layer, per the rule in this module's docstring.

    Two distinct sets, and keeping them distinct is the whole subtlety:

    ``scoped``    nodes matching the ``tenant`` / ``kind`` filter (everything, if none).
                  An edge is admitted when it is in the layer and at least one end is
                  scoped.
    ``citizens``  scoped nodes that are also primary to the layer. These are drawn
                  solid; everything else admitted is ``boundary``.

    Admission keys on SCOPE, not on citizenship. Requiring a citizen looks equivalent
    and is not: ``ObjectStorage -ENCRYPTED_BY-> EncryptionKey`` filtered to the storage
    account has a non-citizen at one end (storage is not a security kind) and an
    out-of-scope citizen at the other (the key lives in the platform account), so a
    citizenship test drops the edge — losing precisely the cross-account security
    dependency the filter was meant to surface.
    """
    index = {n["node_id"]: n for n in nodes}
    sg = Subgraph(title=f"{layer} layer" + (f" · {tenant}" if tenant else ""))

    def in_scope(node: Row) -> bool:
        return (not tenant or node.get("tenant_id") == tenant) and (
            not kind or node.get("kind") == kind
        )

    scoped = {n["node_id"] for n in nodes if in_scope(n)}
    citizens = {n["node_id"] for n in nodes if _has_layer(n, layer) and in_scope(n)}

    def admit(nid: str) -> bool:
        """Add a node to the view; False when the cap is already reached."""
        if nid in sg.nodes:
            return True
        node = index.get(nid)
        if node is None:
            return False
        if len(sg.nodes) >= max_nodes:
            sg.truncated["nodes"] = sg.truncated.get("nodes", 0) + 1
            return False
        sg.nodes[nid] = node
        if nid not in citizens:
            sg.boundary.add(nid)
        return True

    for e in edges:
        if not _has_layer(e, layer):
            continue
        if e["from_id"] not in scoped and e["to_id"] not in scoped:
            continue
        if e["from_id"] not in index or e["to_id"] not in index:
            continue  # endpoint outside the supplied rows (a layer-filtered read)
        if not (admit(e["from_id"]) and admit(e["to_id"])):
            sg.truncated["edges"] = sg.truncated.get("edges", 0) + 1
            continue
        sg.edges.append(e)

    # Then the layer's isolated citizens: inventory with no relationship in this
    # layer. Included because "exists but connects to nothing" is a finding, not noise.
    for nid in sorted(citizens):
        admit(nid)
    return sg


def neighbourhood(
    nodes: list[Row],
    edges: list[Row],
    root_id: str,
    *,
    depth: int = 2,
    layer: str | None = None,
    max_nodes: int = MAX_NODES,
    include_structural: bool = False,
) -> Subgraph:
    """Everything within ``depth`` hops of ``root_id``, following edges both ways.

    Both directions on purpose: "what does this depend on" and "what depends on this"
    are the same question asked from opposite ends, and a blast-radius view that only
    walks outbound answers half of it.

    Structural edges (``PART_OF``) may be ENTERED from the root but never LEFT: their
    far endpoints arrive as leaves and are not expanded. A Workload is a hub every
    member points at, so traversing through one puts the entire workload two hops from
    any member — and entering from the hub side would expand every member's own
    subtree, which is the same explosion from the other direction.

    Entering at hop 0 is what keeps ``show <workload>`` useful: a Workload has no other
    edges, so excluding them outright would render it as a lone node with nothing
    attached. ``include_structural=True`` traverses them at every depth.
    """
    index = {n["node_id"]: n for n in nodes}
    if root_id not in index:
        return Subgraph(title=f"{root_id} (not found)")

    adj: dict[str, list[Row]] = defaultdict(list)
    root_structural: list[Row] = []
    for e in edges:
        if not _has_layer(e, layer):
            continue
        if e.get("structural") and not include_structural:
            if root_id in (e["from_id"], e["to_id"]):
                root_structural.append(e)
            continue
        adj[e["from_id"]].append(e)
        adj[e["to_id"]].append(e)

    sg = Subgraph(title=f"{label(index[root_id])} · depth {depth}")
    sg.nodes[root_id] = index[root_id]
    frontier = [root_id]
    seen_edges: set[str] = set()

    # Membership, as leaves. Deliberately not added to the frontier.
    for e in root_structural:
        other = e["to_id"] if e["from_id"] == root_id else e["from_id"]
        if other not in index:
            continue
        if other not in sg.nodes and len(sg.nodes) >= max_nodes:
            sg.truncated["nodes"] = sg.truncated.get("nodes", 0) + 1
            continue
        seen_edges.add(e["edge_id"])
        sg.edges.append(e)
        sg.nodes.setdefault(other, index[other])
        if layer and not _has_layer(index[other], layer):
            sg.boundary.add(other)

    for _hop in range(depth):
        nxt: list[str] = []
        for nid in frontier:
            # A container is a PLACE, not a conduit: reachable, but not walked through.
            # A VPC has ~100 CONTAINS edges, so transiting one puts every resource in it
            # two hops from every other — co-location reported as a dependency path.
            if nid != root_id and not is_transitable(str(index[nid].get("kind", ""))):
                continue
            for e in adj.get(nid, ()):
                if e["edge_id"] in seen_edges:
                    continue
                other = e["to_id"] if e["from_id"] == nid else e["from_id"]
                if other not in index:
                    continue
                if other not in sg.nodes and len(sg.nodes) >= max_nodes:
                    sg.truncated["nodes"] = sg.truncated.get("nodes", 0) + 1
                    continue
                seen_edges.add(e["edge_id"])
                sg.edges.append(e)
                if other not in sg.nodes:
                    sg.nodes[other] = index[other]
                    nxt.append(other)
                if layer and not _has_layer(index[other], layer):
                    sg.boundary.add(other)
        frontier = nxt
        if not frontier:
            break
    return sg


@dataclass(slots=True)
class Hop:
    """One step along a path: the edge taken, and which way it was taken."""

    edge: Row
    from_node: Row
    to_node: Row
    #: False when the edge was followed against its stated direction. A path is not a
    #: request flow, so this must be visible rather than smoothed over.
    forward: bool = True


def paths(
    nodes: list[Row],
    edges: list[Row],
    source_id: str,
    target_id: str,
    *,
    max_hops: int = 6,
    limit: int = 5,
    layer: str | None = None,
    through_containers: bool = False,
) -> list[list[Hop]]:
    """Shortest paths from ``source_id`` to ``target_id``, shortest first.

    Breadth-first, so the first paths found are the shortest — the useful ones. Bounded
    by ``max_hops`` and ``limit`` because on a cyclic graph the number of paths is
    unbounded and past a handful of hops "connected" stops meaning anything.

    Containers are not transited by default, for the reason in
    :data:`~topo.model.taxonomy.CONTAINER_KINDS`: routing through a VPC connects every
    resource in it to every other and drowns the real paths. ``through_containers=True``
    asks the other question — "is there ANY chain at all, however incidental" — and is
    worth having because the answer is occasionally what you want to know.

    Edges are followed in both directions, and each hop records which way it went:
    "what could reach this" is as much a question as "what does this reach", but a path
    that turns around mid-way is a weaker claim and says so.
    """
    index = {n["node_id"]: n for n in nodes}
    if source_id not in index or target_id not in index:
        return []

    adj: dict[str, list[tuple[Row, str, bool]]] = defaultdict(list)
    for e in edges:
        if not _has_layer(e, layer) or e.get("structural"):
            continue
        if e["from_id"] == e["to_id"]:
            continue
        adj[e["from_id"]].append((e, e["to_id"], True))
        adj[e["to_id"]].append((e, e["from_id"], False))

    def transitable(nid: str) -> bool:
        if through_containers or nid in (source_id, target_id):
            return True
        return is_transitable(str(index[nid].get("kind", "")))

    found: list[list[Hop]] = []
    # Each queue entry carries its own visited set: a node excluded from one path may be
    # essential to another, so a single global visited set would find one path and then
    # claim the rest do not exist.
    queue: deque[tuple[str, list[Hop], set[str]]] = deque([(source_id, [], {source_id})])
    while queue and len(found) < limit:
        node, trail, seen = queue.popleft()
        if len(trail) >= max_hops:
            continue
        if trail and not transitable(node):
            continue
        for e, other, forward in adj.get(node, ()):
            if other in seen or other not in index:
                continue
            hop = Hop(edge=e, from_node=index[node], to_node=index[other], forward=forward)
            if other == target_id:
                found.append([*trail, hop])
                if len(found) >= limit:
                    break
                continue
            queue.append((other, [*trail, hop], seen | {other}))
    return found


def render_paths(found: list[list[Hop]], source: Row, target: Row) -> str:
    """Paths as indented text, marking direction and every boundary crossed."""
    head = f"{label(source)}  ->  {label(target)}"
    out = [head, "=" * len(head), ""]
    if not found:
        out.append("no path found within the hop limit.")
        out.append("")
        out.append("That is a real answer, not an absence of one: with containers not")
        out.append("transited, two resources are connected only by an actual chain of")
        out.append("dependencies. Try --through-containers to include co-location.")
        return "\n".join(out) + "\n"

    for i, path in enumerate(found, 1):
        out.append(f"path {i}  ({len(path)} hop{'s' if len(path) != 1 else ''})")
        out.append(f"  [{path[0].from_node.get('kind')}] {label(path[0].from_node)}")
        for hop in path:
            arrow = "-->" if hop.forward else "<--"
            note = _markers(hop.edge)
            if not hop.forward:
                note += "  (followed against its direction)"
            out.append(f"      {arrow} {hop.edge['rel']}{note}")
            out.append(f"  [{hop.to_node.get('kind')}] {label(hop.to_node)}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def schema(nodes: list[Row], edges: list[Row], layer: str | None = None, min_count: int = 1):
    """Which KINDS connect to which, as counts.

    Constant size no matter how big the estate is — this is the view that stays
    readable at 100k nodes, and the one to look at first. Returns
    ``[(from_kind, rel, to_kind, count)]`` sorted by count.
    """
    kind_of = {n["node_id"]: n.get("kind", "?") for n in nodes}
    tally: dict[tuple[str, str, str], int] = defaultdict(int)
    for e in edges:
        if not _has_layer(e, layer):
            continue
        a, b = kind_of.get(e["from_id"]), kind_of.get(e["to_id"])
        if a is None or b is None:
            continue
        tally[(a, e["rel"], b)] += 1
    return sorted(
        ((a, r, b, n) for (a, r, b), n in tally.items() if n >= min_count),
        key=lambda t: (-t[3], t[0], t[1], t[2]),
    )


# ---------------------------------------------------------------------------
# renderers
# ---------------------------------------------------------------------------


def _markers(edge: Row) -> str:
    """Boundary-crossing annotations for an edge.

    Structural edges get none. A ``Workload`` belongs to no account, region or cloud,
    so every ``PART_OF`` edge technically "crosses" all three — reporting that would
    label our own grouping as a discovered cross-account dependency, which is exactly
    what the cross-boundary counts exclude these edges to avoid.
    """
    if edge.get("structural"):
        return ""
    out = []
    if edge.get("crosses_provider"):
        out.append("CROSS-CLOUD")
    if edge.get("crosses_tenant"):
        out.append("CROSS-ACCOUNT")
    if edge.get("crosses_region"):
        out.append("CROSS-REGION")
    if edge.get("direction_inferred"):
        out.append("dir?")
    return f"  [{' '.join(out)}]" if out else ""


def render_text(sg: Subgraph) -> str:
    """Text rendering: nodes grouped by account, then the relationships between them.

    Grouping by account rather than by kind is deliberate — the account boundary is
    the one this tool exists to make visible, and it is the grouping that makes a
    cross-account edge obvious by sight.
    """
    lines = [sg.title, "=" * len(sg.title), ""]
    if not sg.nodes:
        return "\n".join([*lines, "(nothing in this view)"])

    by_tenant: dict[str, list[Row]] = defaultdict(list)
    for _nid, n in sorted(sg.nodes.items()):
        by_tenant[f"{n.get('provider')} / {n.get('tenant_id')}"].append(n)

    for tenant, group in sorted(by_tenant.items()):
        lines.append(f"{tenant}   ({len(group)} resources)")
        by_kind: dict[str, list[Row]] = defaultdict(list)
        for n in group:
            by_kind[str(n.get("kind"))].append(n)
        for kind, members in sorted(by_kind.items()):
            names = []
            for m in sorted(members, key=label):
                mark = ""
                if m["node_id"] in sg.boundary:
                    mark = " ~"  # boundary: belongs to another layer
                elif m.get("observed_only"):
                    mark = " *"  # never collected, only referenced
                names.append(label(m) + mark)
            lines.append(f"  {kind:<20} {', '.join(names)}")
        lines.append("")

    if sg.edges:
        lines.append(f"relationships ({len(sg.edges)})")
        for e in sorted(sg.edges, key=lambda x: (x["rel"], x["from_id"], x["to_id"])):
            a = label(sg.nodes.get(e["from_id"], {"node_id": e["from_id"]}))
            b = label(sg.nodes.get(e["to_id"], {"node_id": e["to_id"]}))
            head = "<--" if e.get("symmetric") else "  --"
            lines.append(f"  {a} {head}{e['rel']}--> {b}{_markers(e)}")
        lines.append("")

    legend = []
    if sg.boundary:
        legend.append("~ = boundary node (primary to another layer)")
    if any(n.get("observed_only") for n in sg.nodes.values()):
        legend.append("* = referenced but never collected (outside the scan)")
    if legend:
        lines.append("  ".join(legend))
    for what, n in sorted(sg.truncated.items()):
        lines.append(f"NOTE: {n} more {what} not shown (raise --max-nodes)")
    return "\n".join(lines).rstrip() + "\n"


def render_mermaid(sg: Subgraph) -> str:
    """Mermaid flowchart, one subgraph per account.

    Node ids are positional (``n0``, ``n1``) rather than derived from ARNs: Mermaid
    chokes on the punctuation in a real resource id, and sanitizing it would make two
    distinct resources collide on the same node.
    """
    ids = {nid: f"n{i}" for i, nid in enumerate(sorted(sg.nodes))}
    out = ["%% " + sg.title, "flowchart LR"]

    by_tenant: dict[str, list[str]] = defaultdict(list)
    for nid in sorted(sg.nodes):
        n = sg.nodes[nid]
        by_tenant[f"{n.get('provider')}/{n.get('tenant_id')}"].append(nid)

    for i, (tenant, members) in enumerate(sorted(by_tenant.items())):
        out.append(f'  subgraph t{i}["{tenant}"]')
        for nid in members:
            n = sg.nodes[nid]
            text = f"{n.get('kind')}<br/>{_escape(label(n))}"
            shape = f'(["{text}"])' if nid in sg.boundary else f'["{text}"]'
            out.append(f"    {ids[nid]}{shape}")
        out.append("  end")

    for e in sorted(sg.edges, key=lambda x: (x["from_id"], x["to_id"], x["rel"])):
        a, b = ids.get(e["from_id"]), ids.get(e["to_id"])
        if not a or not b:
            continue
        arrow = "<-->" if e.get("symmetric") else "-->"
        tag = e["rel"] + ("!" if e.get("crosses_tenant") or e.get("crosses_provider") else "")
        out.append(f"  {a} {arrow}|{tag}| {b}")

    dim = [ids[n] for n in sorted(sg.boundary) if n in ids]
    if dim:
        out.append("  classDef boundary stroke-dasharray: 4 3")
        out.append(f"  class {','.join(dim)} boundary")
    return "\n".join(out) + "\n"


def render_schema(triples, layer: str | None = None) -> str:
    """The estate's shape as a kind-to-kind table."""
    title = f"schema — which kinds connect to which{f' ({layer} layer)' if layer else ''}"
    lines = [title, "=" * len(title), ""]
    if not triples:
        return "\n".join([*lines, "(no relationships in this view)"])
    w = max(len(a) for a, _, _, _ in triples)
    v = max(len(r) for _, r, _, _ in triples)
    for a, r, b, n in triples:
        lines.append(f"  {a:<{w}}  --{r:<{v}}-->  {b:<{w}}  {n:>6}")
    return "\n".join(lines) + "\n"


def schema_mermaid(triples, layer: str | None = None) -> str:
    kinds = sorted({k for a, _, b, _ in triples for k in (a, b)})
    ids = {k: f"k{i}" for i, k in enumerate(kinds)}
    out = [f"%% schema{f' ({layer})' if layer else ''}", "flowchart LR"]
    out.extend(f'  {ids[k]}["{k}"]' for k in kinds)
    out.extend(f"  {ids[a]} -->|{r} × {n}| {ids[b]}" for a, r, b, n in triples)
    return "\n".join(out) + "\n"


def render_tree(sg: Subgraph, root_id: str, max_children: int = 8) -> str:
    """Neighbourhood as an indented tree, marking boundary crossings inline.

    A revisited node is labelled ``(already shown)`` rather than followed again: real
    topology is cyclic, and a tree renderer that does not say this either loops
    forever or looks like it lost data.
    """
    adj: dict[str, list[tuple[Row, str]]] = defaultdict(list)
    for e in sg.edges:
        adj[e["from_id"]].append((e, e["to_id"]))
        adj[e["to_id"]].append((e, e["from_id"]))

    lines: list[str] = []
    root = sg.nodes.get(root_id)
    if root is None:
        return f"{root_id}: not in view\n"
    lines.append(f"[{root.get('kind')}] {label(root)}")
    lines.append(f"  {root.get('tenant_id')} / {root.get('region')}")
    seen = {root_id}

    def walk(nid: str, prefix: str, via: str | None = None) -> None:
        # Skip the edge we arrived by. Adjacency is undirected so it appears again as
        # a child of this node, and rendering it would echo every relationship twice —
        # once forward, once straight back to the parent.
        children = sorted(
            (ce for ce in adj.get(nid, ()) if ce[0]["edge_id"] != via),
            key=lambda ce: (ce[0]["rel"], ce[1]),
        )
        shown = children[:max_children]
        for i, (edge, other) in enumerate(shown):
            last = i == len(shown) - 1 and len(children) <= max_children
            branch = "└─" if last else "├─"
            node = sg.nodes.get(other, {"node_id": other})
            direction = "→" if edge["from_id"] == nid else "←"
            note = ""
            if other in sg.boundary:
                note += " (other layer)"
            if node.get("observed_only"):
                note += " (outside scan)"
            note += _markers(edge)
            lines.append(
                f"{prefix}{branch}{edge['rel']}{direction} "
                f"[{node.get('kind', '?')}] {label(node)}{note}"
            )
            if other in seen:
                lines.append(f"{prefix}{'   ' if last else '│  '}  … (already shown)")
                continue
            seen.add(other)
            walk(other, prefix + ("   " if last else "│  "), via=edge["edge_id"])
        if len(children) > max_children:
            lines.append(f"{prefix}└─ … {len(children) - max_children} more")

    walk(root_id, "  ")
    for what, n in sorted(sg.truncated.items()):
        lines.append(f"NOTE: {n} more {what} not shown (raise --depth or --max-nodes)")
    return "\n".join(lines) + "\n"


def _escape(text: str) -> str:
    """Neutralize the characters Mermaid treats as syntax inside a node label."""
    return text.replace('"', "'").replace("[", "(").replace("]", ")").replace("|", "/")
