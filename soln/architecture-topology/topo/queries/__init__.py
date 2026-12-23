"""Layer 5 - the query packs: one named query per question worth asking.

SQLite dialect, run in-process against ``.topo/state.db``. Every query that can be
scoped to a layer takes ``:layer``, and passing NULL means "all layers" — one query
text rather than four near-copies, because four copies drift.

The layer join goes through ``edge_layers`` / ``node_layers`` rather than the JSON
column: it is an index seek, and it keeps the SQL free of JSON functions that differ
between engines if these ever move to a warehouse.
"""

from __future__ import annotations

QUERIES: dict[str, str] = {
    # ---------------------------------------------------------------- census
    # `structural` edges (PART_OF) terminate on synthetic Workload nodes that belong
    # to no account, region or cloud, so every one of them would register as
    # cross-account/region/provider. Excluding them keeps these headline numbers
    # about discovered topology rather than about our own modelling.
    "summary": """
        SELECT 'nodes' AS entity, count(*) AS n FROM nodes
        UNION ALL SELECT 'edges', count(*) FROM edges
        UNION ALL SELECT 'dependency_edges', count(*) FROM edges WHERE NOT structural
        UNION ALL SELECT 'providers', count(DISTINCT provider) FROM nodes
                  WHERE provider <> 'topo'
        UNION ALL SELECT 'tenants', count(DISTINCT tenant_id) FROM nodes
                  WHERE provider <> 'topo'
        UNION ALL SELECT 'regions', count(DISTINCT region) FROM nodes
                  WHERE provider <> 'topo'
        UNION ALL SELECT 'observed_only_nodes', count(*) FROM nodes WHERE observed_only
        UNION ALL SELECT 'cross_account_edges', count(*) FROM edges
                  WHERE crosses_tenant AND NOT structural
        UNION ALL SELECT 'cross_region_edges', count(*) FROM edges
                  WHERE crosses_region AND NOT structural
        UNION ALL SELECT 'cross_cloud_edges', count(*) FROM edges
                  WHERE crosses_provider AND NOT structural
    """,
    "layer_census": """
        SELECT l.layer,
               count(DISTINCT l.node_id)                          AS nodes,
               count(DISTINCT CASE WHEN n.observed_only THEN l.node_id END) AS observed_only,
               count(DISTINCT n.kind)                             AS kinds,
               count(DISTINCT n.tenant_id)                        AS tenants
        FROM node_layers l
        JOIN nodes n ON n.node_id = l.node_id
        GROUP BY l.layer
        ORDER BY nodes DESC
    """,
    "kind_census": """
        SELECT n.provider, n.kind, count(*) AS resources
        FROM nodes n
        WHERE NOT n.observed_only
          AND (:layer IS NULL OR EXISTS (
                SELECT 1 FROM node_layers l
                WHERE l.node_id = n.node_id AND l.layer = :layer))
        GROUP BY n.provider, n.kind
        ORDER BY n.provider, resources DESC
    """,
    # ------------------------------------------------- THE objective queries
    "cross_account": """
        SELECT e.rel, e.from_tenant, e.to_tenant, count(*) AS edges
        FROM edges e
        WHERE e.crosses_tenant AND NOT e.structural
          AND (:layer IS NULL OR EXISTS (
                SELECT 1 FROM edge_layers l
                WHERE l.edge_id = e.edge_id AND l.layer = :layer))
        GROUP BY e.rel, e.from_tenant, e.to_tenant
        ORDER BY edges DESC, e.rel
    """,
    "cross_region": """
        SELECT e.rel, e.from_region, e.to_region, count(*) AS edges
        FROM edges e
        WHERE e.crosses_region AND NOT e.structural
          AND (:layer IS NULL OR EXISTS (
                SELECT 1 FROM edge_layers l
                WHERE l.edge_id = e.edge_id AND l.layer = :layer))
        GROUP BY e.rel, e.from_region, e.to_region
        ORDER BY edges DESC, e.rel
    """,
    # If this returns rows, one canonical model is genuinely spanning two clouds.
    "cross_cloud": """
        SELECT e.rel, e.from_provider, e.to_provider,
               a.name AS from_name, b.name AS to_name
        FROM edges e
        JOIN nodes a ON a.node_id = e.from_id
        JOIN nodes b ON b.node_id = e.to_id
        WHERE e.crosses_provider AND NOT e.structural
        ORDER BY e.rel, from_name
    """,
    # Tenant nodes carry their OU / management-group path, so an org boundary is
    # queryable instead of something a human infers from account numbers.
    #
    # INNER JOIN is intentional. A tenant we never enumerated has no `tenants` row, so
    # its org path is genuinely unknown and the edge is excluded rather than assigned
    # a guessed org. Those edges surface in `dangling` instead.
    "cross_org": """
        SELECT e.rel,
               e.from_tenant, ft.org_root AS from_org,
               e.to_tenant,   tt.org_root AS to_org,
               count(*) AS edges
        FROM edges e
        JOIN tenants ft ON ft.provider = e.from_provider AND ft.tenant_id = e.from_tenant
        JOIN tenants tt ON tt.provider = e.to_provider   AND tt.tenant_id = e.to_tenant
        WHERE NOT e.structural AND ft.org_path <> tt.org_path
        GROUP BY 1, 2, 3, 4, 5
        ORDER BY edges DESC, e.rel
    """,
    "shared_dependencies": """
        -- One resource depended on from more than one account: the shared-service
        -- chokepoints. High fan-in here is concentrated blast radius.
        SELECT e.to_id, n.kind, n.name,
               n.tenant_id AS owner_tenant,
               n.provider  AS owner_provider,
               n.observed_only,
               count(DISTINCT e.from_tenant) AS dependent_tenants,
               count(*)                      AS dependent_edges
        FROM edges e
        JOIN nodes n ON n.node_id = e.to_id
        WHERE NOT e.structural
        GROUP BY e.to_id, n.kind, n.name, n.tenant_id, n.provider, n.observed_only
        HAVING count(DISTINCT e.from_tenant) > 1
        ORDER BY dependent_tenants DESC, dependent_edges DESC
    """,
    # --------------------------------------------------------- layer specific
    # These four are the reason the layer dimension exists: each is the first
    # question somebody opens that layer to ask.
    "network_paths": """
        -- Every reachability hop, with the boundary it crosses. The network layer's
        -- core question: what can reach what, and does the path leave the account?
        --
        -- The edge being in the network layer is not sufficient on its own. CONTAINS
        -- and ATTACHED_TO are network relationships when a VPC contains an instance,
        -- and are not when a CloudFormation stack contains a function or a disk hangs
        -- off a VM. So one END must also be a network citizen. The layer VIEW keeps
        -- those edges (it shows the whole layer's context); this QUERY answers a
        -- narrower question and would be wrong to include them.
        SELECT e.rel, a.kind AS from_kind, a.name AS from_name,
               b.kind AS to_kind, b.name AS to_name,
               e.crosses_tenant, e.crosses_region, e.crosses_provider
        FROM edges e
        JOIN edge_layers l ON l.edge_id = e.edge_id AND l.layer = 'network'
        JOIN nodes a ON a.node_id = e.from_id
        JOIN nodes b ON b.node_id = e.to_id
        WHERE EXISTS (SELECT 1 FROM node_layers nl
                      WHERE nl.layer = 'network'
                        AND nl.node_id IN (e.from_id, e.to_id))
        ORDER BY e.crosses_provider DESC, e.crosses_tenant DESC, e.rel, from_name
    """,
    "internet_exposure": """
        -- Anything carrying the internet_exposed facet, and what it fronts. The
        -- entry points into the estate, which is where a security review starts.
        SELECT n.kind, n.name, n.provider, n.tenant_id, n.region,
               count(e.edge_id) AS reaches
        FROM nodes n
        LEFT JOIN edges e ON e.from_id = n.node_id AND NOT e.structural
        WHERE n.facets LIKE '%internet_exposed%'
        GROUP BY n.node_id, n.kind, n.name, n.provider, n.tenant_id, n.region
        ORDER BY reaches DESC, n.kind
    """,
    "access_paths": """
        -- Who can assume what, and what that identity then unlocks. The security
        -- layer's core question, one hop of privilege at a time.
        SELECT e.rel, a.kind AS actor_kind, a.name AS actor,
               b.kind AS grants_kind, b.name AS grants,
               b.tenant_id AS grant_tenant, e.crosses_tenant
        FROM edges e
        JOIN edge_layers l ON l.edge_id = e.edge_id AND l.layer = 'security'
        JOIN nodes a ON a.node_id = e.from_id
        JOIN nodes b ON b.node_id = e.to_id
        WHERE e.rel IN ('ASSUMES', 'HAS_POLICY', 'USES_SECRET', 'ENCRYPTED_BY')
        ORDER BY e.crosses_tenant DESC, e.rel, actor
    """,
    "unencrypted_storage": """
        -- Storage and databases with no ENCRYPTED_BY edge. Absence of evidence, so
        -- read it as "no key relationship was discovered", not "provably plaintext" —
        -- provider-managed encryption often reports no key at all.
        SELECT n.kind, n.native_type, n.name, n.provider, n.tenant_id, n.region
        FROM nodes n
        WHERE NOT n.observed_only
          -- parenthesized deliberately: AND binds tighter than OR, and without these
          -- the observed_only guard would apply to only one branch of the disjunction.
          AND (n.kinds LIKE '%"Storage"%' OR n.kind = 'Database')
          AND NOT EXISTS (
                SELECT 1 FROM edges e
                WHERE e.from_id = n.node_id AND e.rel = 'ENCRYPTED_BY')
        ORDER BY n.provider, n.tenant_id, n.kind
    """,
    "application_flows": """
        -- Invoke / read / write between application components, including the ones
        -- that leave the account. The application layer's dependency map.
        SELECT e.rel, a.kind AS from_kind, a.name AS from_name,
               b.kind AS to_kind, b.name AS to_name,
               e.crosses_tenant, e.crosses_region
        FROM edges e
        JOIN edge_layers l ON l.edge_id = e.edge_id AND l.layer = 'application'
        JOIN nodes a ON a.node_id = e.from_id
        JOIN nodes b ON b.node_id = e.to_id
        WHERE e.rel IN ('INVOKES', 'READS_FROM', 'WRITES_TO', 'ROUTES_TO')
        ORDER BY e.crosses_tenant DESC, e.rel, from_name
    """,
    # ------------------------------------------------------------- integrity
    "dangling": """
        -- Dependencies pointing outside the scanned estate. NOT errors: these are
        -- real cross-account edges into accounts you did not (or could not) scan,
        -- and they are exactly where an org-wide view is currently blind.
        SELECT n.node_id, n.provider, n.tenant_id, n.native_type, n.kind,
               count(e.edge_id) AS referenced_by
        FROM nodes n
        JOIN edges e ON e.to_id = n.node_id
        WHERE n.observed_only AND NOT e.structural
        GROUP BY n.node_id, n.provider, n.tenant_id, n.native_type, n.kind
        ORDER BY referenced_by DESC
    """,
    "isolated": """
        -- Resources with NO relationships at all: inventory, not topology. A high count
        -- means the provider told us what exists but not how it connects, so the graph
        -- is thinner than its node count implies. Usually a mapping gap worth closing.
        SELECT n.kind, n.native_type, count(*) AS resources
        FROM nodes n
        WHERE NOT n.observed_only AND n.provider <> 'topo'
          AND NOT EXISTS (SELECT 1 FROM edges e
                          WHERE e.from_id = n.node_id OR e.to_id = n.node_id)
        GROUP BY n.kind, n.native_type
        ORDER BY resources DESC
    """,
    "unknown_kinds": """
        SELECT provider, native_type, count(*) AS resources
        FROM nodes
        WHERE kind = 'Unknown' AND NOT observed_only
        GROUP BY provider, native_type
        ORDER BY resources DESC
    """,
    # ------------------------------------------------------------- workloads
    "workloads": """
        SELECT w.name AS workload,
               count(DISTINCT m.node_id)   AS resources,
               count(DISTINCT m.provider)  AS clouds,
               count(DISTINCT m.tenant_id) AS accounts,
               count(DISTINCT m.region)    AS regions,
               group_concat(DISTINCT m.tenant_id) AS account_list
        FROM edges e
        JOIN nodes w ON w.node_id = e.to_id AND w.kind = 'Workload'
        JOIN nodes m ON m.node_id = e.from_id
        WHERE e.rel = 'PART_OF'
        GROUP BY w.name
        ORDER BY resources DESC
    """,
    # Bounded recursive reachability. The depth cap is deliberate: an uncapped walk on
    # a cyclic topology never terminates, and beyond ~4 hops "blast radius" stops
    # meaning anything useful.
    "blast_radius": """
        WITH RECURSIVE seed(node_id) AS (
            SELECT m.node_id
            FROM edges e
            JOIN nodes w ON w.node_id = e.to_id AND w.kind = 'Workload'
            JOIN nodes m ON m.node_id = e.from_id
            WHERE e.rel = 'PART_OF' AND w.name = :workload
        ),
        -- Containers are reached but not transited: a VPC has ~100 CONTAINS edges, so
        -- expanding through one pulls in everything co-located with the workload and
        -- turns a blast radius into the VPC's inventory. See taxonomy.CONTAINER_KINDS.
        reach(node_id, depth) AS (
            SELECT node_id, 0 FROM seed
            UNION
            SELECT e.to_id, r.depth + 1
            FROM reach r
            JOIN nodes cur ON cur.node_id = r.node_id
            JOIN edges e ON e.from_id = r.node_id
            WHERE r.depth < 4 AND NOT e.structural
              AND (r.depth = 0 OR cur.kind NOT IN (
                'Tenant','Network','Subnet','Deployment','ContainerCluster','Workload'))
        )
        SELECT n.node_id, n.kind, n.provider, n.tenant_id, n.region,
               n.name, n.observed_only, min(r.depth) AS hops
        FROM reach r
        JOIN nodes n ON n.node_id = r.node_id
        GROUP BY n.node_id, n.kind, n.provider, n.tenant_id, n.region,
                 n.name, n.observed_only
        ORDER BY hops, n.kind, n.name
    """,
    # Same walk, restricted to what leaves the workload's own accounts - the
    # cross-account exposure a single-account view cannot show you.
    "workload_exposure": """
        WITH RECURSIVE seed(node_id, tenant_id) AS (
            SELECT m.node_id, m.tenant_id
            FROM edges e
            JOIN nodes w ON w.node_id = e.to_id AND w.kind = 'Workload'
            JOIN nodes m ON m.node_id = e.from_id
            WHERE e.rel = 'PART_OF' AND w.name = :workload
        ),
        reach(node_id, depth) AS (
            SELECT node_id, 0 FROM seed
            UNION
            SELECT e.to_id, r.depth + 1
            FROM reach r
            JOIN nodes cur ON cur.node_id = r.node_id
            JOIN edges e ON e.from_id = r.node_id
            WHERE r.depth < 4 AND NOT e.structural
              AND (r.depth = 0 OR cur.kind NOT IN (
                'Tenant','Network','Subnet','Deployment','ContainerCluster','Workload'))
        )
        SELECT n.node_id, n.kind, n.provider, n.tenant_id, n.name, n.observed_only
        FROM reach r
        JOIN nodes n ON n.node_id = r.node_id
        WHERE n.tenant_id NOT IN (SELECT tenant_id FROM seed)
          AND n.kind <> 'Workload'
        ORDER BY n.provider, n.tenant_id, n.kind
    """,
    # ----------------------------------------------------------------- drift
    "recent_changes": """
        -- What the last few runs added or altered. The local answer to "what moved?",
        -- and the same set that gets pushed to a central sink.
        SELECT changed_run AS run_id, kind, name, tenant_id, region,
               CASE WHEN first_seen_run = changed_run THEN 'added' ELSE 'changed' END AS op
        FROM nodes
        WHERE changed_run IN (SELECT run_id FROM runs ORDER BY started_at DESC LIMIT 3)
        ORDER BY run_id DESC, op, kind, name
    """,
}

#: Named parameters each query needs beyond the always-bound ``:layer``.
QUERY_ARGS: dict[str, tuple[str, ...]] = {
    "blast_radius": ("workload",),
    "workload_exposure": ("workload",),
}

#: Queries that accept ``:layer``. Binding it to the others would be a SQLite error
#: ("parameter not used"), so the CLI consults this instead of guessing.
LAYER_AWARE: frozenset[str] = frozenset(
    {"kind_census", "cross_account", "cross_region"}
)
