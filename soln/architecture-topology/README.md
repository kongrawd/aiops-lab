# topo

**Cross-cloud infrastructure topology as a local graph, viewable in four layers.**

Discovers cloud resources and how they relate, then answers the questions a
single-account console cannot — at whichever altitude you're working:

```bash
uv venv --python 3.12 .venv && uv pip install -e ".[dev]"
.venv/bin/topo init                    # synthetic 3-cloud estate, no credentials

.venv/bin/topo view security           # the security layer
.venv/bin/topo show checkout-api-1     # one resource's neighbourhood
.venv/bin/topo query cross_account     # what leaves its account
```

Against real AWS:

```bash
topo init --provider aws --regions ap-southeast-1,ap-southeast-7
topo sync                              # re-scan; reports only what changed
```

---

## The four layers

| Layer | Answers |
|---|---|
| **architecture** | How is the estate composed? Accounts, OUs, stacks, VPCs, clusters, workloads. |
| **network** | What can reach what? Subnets, interfaces, load balancers, peerings, DNS, addresses. |
| **application** | How does the workload work? Compute, data stores, queues, APIs, and the flows between them. |
| **security** | Who can do what, and what guards what? Roles, policies, keys, secrets, firewalls, audit trails. |

Every node and edge lands in at least one layer. Assignment is **data**, not code —
`topo/maps/layers.yaml`, validated at load time, so a cloud specialist can review the
abstraction without reading Python:

```yaml
kinds:
  Firewall:       [network, security]      # the genuine overlap
  Network:        [architecture, network]
  LoadBalancer:   [network, application]
  PermissionRole: [security]
rels:
  ASSUMES:        [security]
  ROUTES_TO:      [network]
  READS_FROM:     [application]
facets:
  internet_exposed: [security, network]    # promotes anything it's on
```

Multi-membership is the point: a security group is a network object *and* a control, so
it appears in both views instead of being forced into one.

### The one rule worth reading twice

```
edges = every edge whose `rel` declares this layer
nodes = every node whose `kind` declares this layer,
        PLUS both endpoints of those edges (flagged `boundary`)
```

Driving views from **edge** layers, then pulling endpoints in, is what keeps cross-layer
facts visible. `Compute -ASSUMES-> Role` belongs to the security layer; a `Compute` node
does not. Intersecting node layers instead — the design that looks correct — would drop
that edge from the security view *and every other view*, hiding exactly what a security
reviewer opened the view to find.

```
$ topo view security

fixture / 100000000001   (10 resources)
  AuditLog             prod-audit-trail
  ComputeInstance      checkout-api-1 ~        <- boundary: primary to `application`
  Firewall             checkout-sg
  LoadBalancer         checkout-alb            <- pulled in by internet_exposed
  PermissionRole       checkout-task-role

fixture / 999999999999   (1 resources)
  PermissionRole       role-ghost-audit *      <- referenced, never scanned

relationships (9)
  checkout-api-1   --ASSUMES--> checkout-task-role
  checkout-logs    --ENCRYPTED_BY--> shared-cmk       [CROSS-ACCOUNT CROSS-REGION]
  checkout-worker  --USES_SECRET--> shared-db-password [CROSS-ACCOUNT]
```

Narrowing with `--tenant` deliberately keeps the edges that *leave* the filter: you scope
to an account precisely to see what it reaches outside itself.

---

## Local first, central later

```
.topo/
  config.yaml   what to scan, where to push
  state.db      the graph + change history + the unsynced queue
  raw/          immutable per-scope JSONL: the provenance a rebuild replays
  exports/      generated artifacts, safe to delete
```

One SQLite file. No server, no daemon, no credentials for anything but the scan.

Three decisions make sync work, and each rules out a tempting alternative:

**Content hashes, not timestamps.** A node is *changed* when its hash differs, so
re-scanning an unchanged estate produces an **empty** delta. A `lastupdated` timestamp
can't tell "seen again" from "changed", so every sync would push everything.

**Scope-limited delete sweep.** Rows unseen in a run are removed — but only within the
scopes that run actually scanned, and never within a scope that **errored**. A global
"delete anything not seen" sweep empties the graph the first time somebody scans one
account, and reads an `AccessDenied` as "the resources are gone."

**Idempotent, ordered delta.** `topo sync --push` POSTs NDJSON: node upserts → edge
upserts → edge removals → node removals, so a receiver enforcing referential integrity
never sees an edge whose endpoint hasn't arrived or has already gone. Upserts carry the
full row, so a push that times out *after* the server committed is safe to retry. Nothing
leaves the queue until the sink confirms it.

```
{"type":"header","run_id":"6d76…","schema_version":1,"counts":{"node_upsert":35,…}}
{"type":"node","op":"upsert","id":"arn:aws:ec2:…","body":{…}}
{"type":"edge","op":"remove","id":"2e09ff63f016…"}
{"type":"footer","items":86}
```

The sink is backend-agnostic on purpose — whatever is on the other end (Neptune, Neo4j, a
warehouse loader, a queue) isn't this tool's decision. `kind: file` writes the same bytes
to disk for inspection or out-of-band loading.

```yaml
# .topo/config.yaml — empty url means local-only, which is the default
sink: { kind: http, url: "", token_env: TOPO_SINK_TOKEN }
```

A cloud has no filesystem event to subscribe to, so `topo sync --watch --interval 900`
polls. Calling that a watcher would be a lie.

---

## Commands

```
topo init                     create .topo/, scan and build in one step
topo scan                     collect raw provider data  (the only stage touching a cloud)
topo build                    canonicalize raw -> the graph  (offline, no credentials)
topo sync [--push] [--watch]  scan + build + report the delta (+ send it)
topo push                     send queued changes to the central sink

topo status                   counts, per-layer census, last run, pending queue
topo layers                   per-layer census
topo coverage                 what the abstraction could not map

topo view <layer> [--schema] [--tenant T] [--kind K] [--mermaid]
topo show <name|id> [--depth N] [--layer L] [--mermaid]
topo path <a> <b>             shortest dependency paths between two resources
topo find <text>              full-text search over names, types and tags
topo query [name] [--layer L] [--arg V] [--json]

topo export --format jsonl|csv|mermaid|parquet [--layer L]
topo athena-ddl --s3 s3://bucket/prefix    prints DDL; does not execute it
topo serve                    read-only web UI on loopback
```

### The web UI

```bash
topo serve            # http://127.0.0.1:8777
```

Four layer tabs, a layered SVG diagram, clickable resources with their in- and out-edges,
prefix search, every query pack, and the coverage report. Filters for account, node cap
and how many nodes to draw, because on a real estate every layer view truncates.

**The diagram is laid out server-side** (`topo/layout.py`) so its two guarantees are
proved by tests rather than eyeballed:

- **no box overlaps another box**
- **no edge passes through a box**

It is the Sugiyama pipeline reduced to what a bounded diagram needs — break cycles,
assign layers, break long edges over virtual waypoints, reduce crossings by barycenter
ordering, then assign coordinates. Deliberately *not* a force simulation: those settle
differently on every reload, guarantee nothing about overlap, and are the thing most
likely to hang on a large graph. Each waypoint reserves a row slot, and that reserved
slot is the clearance an edge crosses the layer through.

**Hover does connectivity highlighting** — the hovered resource, its relationships and
its immediate neighbours stay lit while everything else fades to 10%. Click opens the
resource.

**A truncated node is never drawn as isolated.** "Connects to nothing" is a finding here
(`topo query isolated`), so a box with no visible edges is a claim. When the cap severs a
relationship, the node gets a `+N` stub with the exact count, and clicking through lists
every relationship regardless of the cap.

Measured on a real 5-account org, at the default 60 drawn nodes:

| layer | drawn | edges | crossings | overlaps | edges through a box |
|---|---|---|---|---|---|
| architecture | 60 | 98 | 444 | **0** | **0** |
| network | 60 | 129 | 884 | **0** | **0** |
| application | 60 | 40 | 6 | **0** | **0** |
| security | 60 | 37 | 15 | **0** | **0** |

The cap defaults to 60 rather than higher because cloud topology is hub-and-spoke — one
VPC contains fifty things, so a single layer holds most of the drawn nodes and the canvas
grows straight down. At 120 that was a 3,400px column with 4,500 crossings. Raise it in
the UI when you want it; the tables always list everything.

It reads `state.db` directly, so it works the moment `build` finishes — nothing to
export first. One stdlib HTTP server, one embedded HTML page, **no npm, no build step,
no CDN**: a `Content-Security-Policy` of `default-src 'none'` forbids every external
load, because this page displays account ids, ARNs and resource names and must work with
no network at all. Only GET is routed — everything else is 405 — and there is no
filesystem path routing, so traversal is not a class of bug that can exist.

`scan` and `build` are split deliberately: raw output is written once and treated as
immutable provenance, so **iterating on the mapping tables is a `build` away** — offline,
in seconds. Fusing collection and transformation makes every mapping fix a fresh sweep of
every account.

### Query packs

```
summary               census incl. every cross-boundary count
layer_census          nodes / kinds / accounts per layer
kind_census           resources per cloud per abstract kind          [--layer]
cross_account         relationships leaving their account            [--layer]
cross_region          relationships leaving their region             [--layer]
cross_cloud           relationships leaving their cloud
cross_org             relationships leaving their OU / management group
shared_dependencies   resources depended on by more than one account

network_paths         reachability hops, and the boundaries they cross
internet_exposure     what carries internet_exposed, and what it fronts
access_paths          who can assume what, and what that unlocks
unencrypted_storage   storage/databases with no discovered key relationship
application_flows     invoke / read / write between components

dangling              references outside the scanned estate
isolated              resources with no relationships: inventory, not topology
unknown_kinds         resource types with no mapping yet
workloads             accounts / regions / clouds per workload
blast_radius <name>   bounded recursive reachability
workload_exposure <name>   reachable resources in other accounts
recent_changes        what the last few runs added or altered
```

---

## The model

Identity follows the OpenTelemetry `cloud.*` semantic conventions, so a node reconciles
with telemetry emitted by the same workload:

| model field | OTel attribute | AWS | Azure | GCP |
|---|---|---|---|---|
| `provider` | `cloud.provider` | `aws` | `azure` | `gcp` |
| `tenant_id` | `cloud.account.id` | account | subscription | project |
| `region` | `cloud.region` | `ap-southeast-1` | `westeurope` | `us-central1` |
| `node_id` | `cloud.resource_id` | ARN | Fully Qualified Resource ID | full resource name |

Every node carries **both** the provider's truth and the normalized view:

```
native_type   AWS::EC2::Volume      kind    BlockStorage
native_status in-use                status  RUNNING
props         {…verbatim payload…}  kinds   (BlockStorage, Storage, Resource)
                                    layers  (application)
```

Normalization is **additive** — it never replaces the original. An abstraction that
discards data is a trap; one that adds a normalized view alongside the raw record is safe.
`kinds` carries the whole ancestry, so a query can ask at any altitude:
`kind = 'BlockStorage'` (every cloud) or `native_type = 'AWS::EC2::Volume'` (one).

Edges precompute their boundary crossings and layers, so headline questions are
single-table scans:

```sql
SELECT rel, from_tenant, to_tenant FROM edges
WHERE crosses_tenant AND NOT structural;
```

### Multi-hop tracing: containers are places, not conduits

A path may **end** at a VPC, subnet, stack or cluster, but never passes **through** one.
A real VPC has ~100 `CONTAINS` edges, so transiting it puts every resource in that VPC two
hops from every other — and those hops are co-location, not dependency. Measured on a real
estate, allowing hub transit inflated 4-hop reachability from 51 nodes to 159, almost all
of it VPC membership, which turns a blast radius into the VPC's inventory.

```bash
topo path <nlb-arn> my-lambda                        # a real dependency chain, or nothing
topo path <nlb-arn> my-lambda --through-containers    # ...or "is there ANY chain at all"
```

"No path" is a real answer and says so, rather than printing nothing and reading like a
bug. The rule applies to `show`, `topo path`, `blast_radius` and `workload_exposure`;
`CONTAINS` remains a first-class queryable fact everywhere else. The kinds are listed in
`taxonomy.CONTAINER_KINDS`, and a test asserts the SQL packs' inlined copy has not drifted
from it.

Each hop records whether it was followed **with** or **against** its stated direction —
"what could reach this" is as valid a question as "what does this reach", but a path that
turns around mid-way is a weaker claim and is marked as one.

### Three things that are easy to get wrong

**Cross-account edges create nodes you never scanned.** A dependency on a role in an
account outside your scan becomes an `observed_only` placeholder, not a dropped edge —
dropping it would truncate the graph at exactly the boundary this project exists to see
across. It survives *deletion* too: a still-referenced resource that stops being
collected degrades to a placeholder rather than vanishing. `topo query dangling` lists
them.

**Unmapped input is loud, not lost.** An unknown type becomes `kind = 'Unknown'` and is
counted; an unknown status becomes `NULL`, never a guess; an unknown relationship still
produces an edge, because the *existence* of a dependency is the valuable part and only
its label is uncertain. `topo coverage` is the blind-spot report — read it before trusting
the graph.

**Synthetic nodes are excluded from cross-boundary counts.** A `Workload` belongs to no
account, region or cloud, so every `PART_OF` edge "crosses" every boundary. Those edges
are flagged `structural` and excluded from the counts, the boundary markers, and
neighbourhood traversal — so reported numbers describe discovered topology, not our own
modelling. (`topo show <workload>` still lists its members: structural edges may be
*entered* from the root, just never traversed *through*.)

---

## Architecture

Dependencies point one way only, and `tests/unit/test_boundaries.py` enforces it
mechanically — the "adding a cloud is cheap" claim holds only while it does.

| Layer | Module | Responsibility | Touches a cloud? |
|---|---|---|---|
| 0 | `topo/model/` | Frozen dataclasses, `node_id()`, kind taxonomy, content hashes | never |
| 1 | `topo/providers/` | **The only per-cloud code.** 4 methods, no judgement | yes |
| 2 | `topo/canonicalize.py`, `topo/maps/` | Raw → canonical; layers; reference resolution | never |
| 3 | `topo/graph.py`, `topo/workload.py` | Idempotent merge, grouping, census | never |
| 4 | `topo/store.py`, `sink.py`, `config.py` | SQLite, delta, transport, workspace | never |
| 5 | `topo/view.py`, `layout.py`, `queries/`, `export.py`, `web.py` | Rendering, geometry, SQL, the local UI | never |

**Weight.** Core dependency: **`pyyaml`**. The store is stdlib `sqlite3`, the sink stdlib
`urllib`, the renderer stdlib. `boto3` and `duckdb` are optional extras, imported lazily,
and a test runs the CLI in a subprocess where importing either *raises* — so the claim is
checked, not asserted. ~3,600 lines of code and ~1,000 of docstrings across 22 modules.

---

## Multi-cloud: what is real today

The model, mapping tables and whole pipeline are provider-neutral, and the fixture estate
proves it across **three** clouds with real Azure ARM type names, real GCP Cloud Asset
Inventory asset types, cross-cloud edges, and Azure FQRIs / GCP full resource names as
node ids.

**Collection** is another matter:

| Cloud | Adapter | Status |
|---|---|---|
| AWS | `aws_config` | **Implemented and verified** against a real organization. |
| Azure | — | Modelled in `types.yaml` / `rels.yaml`, exercised via fixtures. Adapter not written. |
| GCP | — | Modelled in `types.yaml` / `rels.yaml`, exercised via fixtures. Adapter not written. |

Writing them touches `topo/providers/` and `topo/maps/` only — the claim the
layer-boundary test and conformance suite exist to keep true. Both clouds have a single
org-wide API that maps onto the `ResourceProvider` contract almost directly:

- **Azure Resource Graph** — one paged KQL query (`Microsoft.ResourceGraph/resources`)
  returns every resource across every subscription in a tenant. Free.
- **GCP Cloud Asset Inventory** — `searchAllResources` over an org, folder or project
  returns assets plus a `relationships` map. Relationship data requires Security Command
  Center Premium/Enterprise; without it you get resources and parent links only, which
  the coverage report will show you.

---

## The AWS adapter

Org-wide prerequisites are usually missing in exactly the accounts you want to look at
first, so the adapter degrades rather than refusing to run.

| Mode | Trigger | Scope |
|---|---|---|
| `aggregated` | `--aggregator NAME` | One `SelectAggregateResourceConfig` query spans every account and region the aggregator covers. |
| `local` | no aggregator | Each account's own Config recorder via `SelectResourceConfig`, per region in `--regions`. |

```bash
# one account, two regions
topo init --provider aws --regions ap-southeast-1,ap-southeast-7

# whole org, from a management or delegated-admin profile
topo init --provider aws --profile management \
          --assume-role OrganizationAccountAccessRole \
          --regions ap-southeast-1,ap-southeast-7

# org-wide via a Config aggregator (regions come from the aggregator)
topo init --provider aws --aggregator my-org-aggregator
```

`--regions` defaults to the profile's region. In `local` mode each `(account, region)`
pair is its own scope with its own Config client, so one region failing costs only that
region — and the delete sweep is scoped to it, so re-scanning one region never deletes
another's resources.

Without `--assume-role`, only the caller's own account is collected —
`SelectResourceConfig` ignores which account you ask about and always answers for the
caller, so emitting a scope per org account would return the caller's resources N times,
each batch mislabelled with a different `tenant_id`. The mode is recorded on every
`SourceRef`, because `local` is a genuinely narrower view.

Throttles and transient 5xx retry with backoff; `AccessDenied` and `ValidationException`
do not — retrying them turns a clear error message into a slow one. A scope that fails is
recorded and the run continues.

### Prerequisites

- Config recording enabled in each account **and region** you want to see. An account
  with no recorder yields 0 resources; `topo scan` prints per-scope counts so that shows
  up instead of hiding behind a successful run.
- `organizations:ListAccounts` + `ListParents` for OU paths. Without them the adapter
  falls back to the caller's account with an **empty** `parent_path` — honest, since the
  OU is genuinely unknown, and `cross_org` correctly returns nothing.
- `sts:AssumeRole` on the target role when using `--assume-role`.

All calls are read-only: `config:SelectResourceConfig` /
`config:SelectAggregateResourceConfig`, `organizations:ListAccounts` / `ListParents`,
`sts:GetCallerIdentity` / `AssumeRole`. Nothing is created, modified or deleted.

### Verified behaviour (real 5-account org, ap-southeast-1)

| | |
|---|---|
| Resources / relations collected | 1,527 / 1,510 across 5 accounts in ~18s |
| Graph | 1,603 nodes, 910 edges |
| Mapping coverage | **0 unmapped types, rels or statuses** |
| Cross-account edges found | 11 (WAF managed rule sets, an AWS-owned load balancer) |
| Layers 2–5 changes needed | **none** — only `providers/` and `maps/` |

**Two corrections that came out of running it**, both regression-tested:

1. Config's relationship *names* aren't what you'd guess. It emits generic verbs with a
   trailing space (`"Contains "`) with the target type in a sibling field, and spells the
   same type both `Vpc` and `VPC`. `relationship_name()` folds the forms into one map key.
   A container's generic `"Contains "` means *membership* regardless of member type, so
   `"Stack Contains"` is one entry rather than the 39 target-qualified keys a real estate
   produced — the earlier reading gave "Stack INVOKES Function", which was wrong and hid
   the best workload-grouping signal.
2. Config sometimes puts a full **ARN** in a relationship target. The ARN's own account
   must win over the referencing resource's, or every cross-account reference is
   relabelled as local. Fixing this turned 0 cross-account edges into 11.

`CONFIG_ATTR_EDGES` additionally derives edges from configuration attributes (`vpcId`,
`subnetId`, `kmsKeyId`, …) for types where Config reports no relationship. Always read
`topo coverage` before treating a graph as complete.

---

## Where the graph lives

SQLite on local disk by default — zero cost when idle, runs offline, nothing to provision.
`topo export --format parquet` plus `topo athena-ddl` registers the same two tables in
Athena/Trino for a managed surface. The central sink is for when a *shared* graph is
genuinely needed; until then local isn't a limitation, it's the design.

## Tests

```bash
.venv/bin/python -m pytest        # no credentials required
.venv/bin/ruff check .
```

| Suite | What it guards |
|---|---|
| `unit/test_layers.py` | the boundary-node rule; eager validation of `layers.yaml` |
| `unit/test_store.py` | empty delta on no change; scope-limited sweep; failed scope never swept |
| `unit/test_sink.py` | referential ordering; idempotency; 4xx vs 5xx; batching |
| `unit/test_view.py` | views stay bounded; no hub traversal; no duplicated edges |
| `unit/test_model.py` | `node_id()`; merge is commutative + associative; hash excludes provenance |
| `unit/test_aws_config.py` | ARN account attribution; Config's name quirks; multi-region scopes; retries |
| `unit/test_paths.py` | paths are dependency chains, not co-location; bounded on cyclic and dense graphs |
| `unit/test_layout.py` | no box overlaps, no edge crosses a box — geometrically, on real data and on adversarial shapes |
| `unit/test_web.py` | every endpoint; read-only over the wire; no external assets; the threaded-SQLite regression |
| `unit/test_boundaries.py` | layer dependency direction; optional deps stay lazy *and* unimported |
| `conformance/` | the contract every adapter must satisfy (AWS runs on a stubbed session) |
| `golden/` | the full pipeline and every CLI stage on the fixture estate |

The fixture estate deliberately contains every awkward case — a peering reported from
both sides, a reference into an unscanned account, an unmapped type, status and
relationship, a region-less resource, cross-cloud edges, and a cross-*layer* edge — so a
passing suite demonstrates behaviour rather than merely the absence of crashes.
