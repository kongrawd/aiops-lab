"""Layer 0 - the abstraction itself: kinds, their ancestry, and the edge vocabulary.

Three ideas borrowed deliberately:

* **Kind inheritance** (Fix Inventory's Unified Data Model). ``aws_ec2_volume`` and
  ``gcp_disk`` both answer to an abstract ``BlockStorage``. A node carries its whole
  ancestry in ``kinds``, so one query can ask at any altitude: "every BlockStorage"
  or "every AWS::EC2::Volume".
* **Semantic labels over abstract nodes** (Cartography's ontology). The abstraction
  is a LABEL on the provider-specific node, not a separate node. That keeps the
  graph the same size while making it cross-provider queryable. Abstract nodes are
  reserved for things that genuinely must merge across sources - see
  ``topo.workload``.

* **Layers** (this project's own axis). One estate answers four different
  questions - how is it composed, what can reach what, how does the application
  work, who can do what - and each wants a different subgraph. A kind declares the
  layers where it is a primary citizen; a relationship declares the layers where it
  is meaningful. See :data:`LAYERS` and ``maps/layers.yaml``.

Facets are the fourth axis, taken from OCCI's ``Mixin``: cross-cutting truths
("internet_exposed", "encrypted") that are not type inheritance and would otherwise
force a combinatorial explosion of kinds.

PURE MODULE: no I/O.
"""

from __future__ import annotations

#: Root of the kind hierarchy. Every node is at least a Resource.
ROOT_KIND = "Resource"

#: The four views of one estate. Closed set: a fifth layer is a modelling decision,
#: not a configuration value, because every query pack and every renderer has to
#: mean something in it.
#:
#: ``architecture``  how the estate is composed - accounts, OUs, stacks, VPCs,
#:                   clusters, workloads, and the containment spine between them.
#: ``network``       what can reach what - subnets, interfaces, load balancers,
#:                   firewalls, peerings, DNS, addresses, and the paths between them.
#: ``application``   how the workload works - compute, functions, services, data
#:                   stores, queues, APIs, and the invoke/read/write flows.
#: ``security``      who can do what and what guards what - roles, policies, keys,
#:                   secrets, certificates, firewalls, audit trails.
#:
#: A node is normally in SEVERAL layers, and that is the point: a security group is
#: both a network object and a control, so it appears in both views rather than being
#: forced into one.
LAYERS: tuple[str, ...] = ("architecture", "network", "application", "security")

LAYER_SET: frozenset[str] = frozenset(LAYERS)

#: Sentinel for a resource whose native type we have no mapping for. Loud by
#: design: it shows up in ``topo coverage`` instead of being dropped.
UNKNOWN_KIND = "Unknown"

#: kind -> immediate parent kind. Shallow on purpose: depth you cannot justify is
#: depth you cannot maintain. Every leaf resolves to ROOT_KIND.
KIND_PARENTS: dict[str, str | None] = {
    ROOT_KIND: None,
    UNKNOWN_KIND: ROOT_KIND,
    # --- structural / organizational -------------------------------------
    "Tenant": ROOT_KIND,  # AWSAccount | AzureSubscription | GCPProject
    "Workload": ROOT_KIND,  # abstract grouping node (see topo.workload)
    # --- compute ----------------------------------------------------------
    "Compute": ROOT_KIND,
    "ComputeInstance": "Compute",  # EC2 instance, Azure VM, GCE instance
    "ServerlessFunction": "Compute",  # Lambda, Azure Function, Cloud Function
    "ContainerCluster": "Compute",  # EKS/ECS cluster, AKS, GKE
    "ContainerService": "Compute",  # ECS service, K8s Deployment
    # --- storage ----------------------------------------------------------
    "Storage": ROOT_KIND,
    "ObjectStorage": "Storage",  # S3 bucket, Blob container, GCS bucket
    "BlockStorage": "Storage",  # EBS volume, Managed Disk, PD
    "FileStorage": "Storage",  # EFS, Azure Files, Filestore
    # --- data -------------------------------------------------------------
    "Database": ROOT_KIND,  # RDS, DynamoDB, Cosmos, Cloud SQL
    # --- messaging --------------------------------------------------------
    "Messaging": ROOT_KIND,
    "Queue": "Messaging",  # SQS, Service Bus queue, Pub/Sub subscription
    "Topic": "Messaging",  # SNS, Event Grid, Pub/Sub topic
    "Stream": "Messaging",  # Kinesis, Event Hubs
    # --- network ----------------------------------------------------------
    "Network": ROOT_KIND,  # VPC, VNet
    "Subnet": ROOT_KIND,
    "NetworkInterface": ROOT_KIND,  # ENI, Azure NIC - the real attachment point
    "LoadBalancer": ROOT_KIND,
    "Firewall": ROOT_KIND,  # security group, NSG, WAF, network ACL
    "ApiEndpoint": ROOT_KIND,  # API Gateway, App Gateway
    "DnsRecord": ROOT_KIND,
    "DnsZone": ROOT_KIND,
    "NetworkPeering": ROOT_KIND,  # VPC peering, Transit Gateway attachment
    "IpAddress": ROOT_KIND,  # Elastic IP, public IP
    # --- identity & secrets ----------------------------------------------
    "PermissionRole": ROOT_KIND,  # IAM role, managed identity, service account
    "PermissionPolicy": ROOT_KIND,  # IAM policy - attached to roles/users
    "UserAccount": ROOT_KIND,  # IAM user, Entra user
    "Secret": ROOT_KIND,
    "EncryptionKey": ROOT_KIND,
    # --- operational ------------------------------------------------------
    "Alarm": ROOT_KIND,  # CloudWatch alarm, Azure Monitor alert
    "EventRule": ROOT_KIND,  # EventBridge rule, Event Grid subscription
    "Pipeline": ROOT_KIND,  # CodePipeline, CodeBuild, Glue job
    "Deployment": ROOT_KIND,  # CloudFormation stack, ARM deployment
    "Certificate": ROOT_KIND,
    "AuditLog": ROOT_KIND,  # CloudTrail trail, VPC flow log
    "ContainerImage": ROOT_KIND,  # ECR repository
    "Analytics": ROOT_KIND,  # Athena workgroup, Glue database, data catalog
}


def ancestry(kind: str) -> tuple[str, ...]:
    """All kinds a node of ``kind`` answers to, most specific first.

    ``ancestry("ComputeInstance") == ("ComputeInstance", "Compute", "Resource")``

    An unrecognised kind still resolves to ``(kind, "Unknown", "Resource")`` rather
    than raising: an unmappable resource must still land in the graph, flagged.
    """
    if kind not in KIND_PARENTS:
        return (kind, UNKNOWN_KIND, ROOT_KIND)
    out: list[str] = []
    cur: str | None = kind
    seen: set[str] = set()
    while cur is not None and cur not in seen:
        out.append(cur)
        seen.add(cur)
        cur = KIND_PARENTS.get(cur)
    return tuple(out)


def is_a(kind: str, ancestor: str) -> bool:
    """True when ``kind`` is ``ancestor`` or inherits from it."""
    return ancestor in ancestry(kind)



# ---------------------------------------------------------------------------
# Edge vocabulary
# ---------------------------------------------------------------------------
# Naming follows GCP Cloud Asset Inventory's relationship convention in spirit
# ({Source}_{ACTION}_{Dest}) but collapsed to the ACTION alone, since the endpoint
# kinds are already recoverable from the nodes. Directional unless listed in
# SYMMETRIC_RELS.

RELS: frozenset[str] = frozenset(
    {
        "CONTAINS",  # Tenant -> resource, Network -> Subnet
        "ATTACHED_TO",  # BlockStorage -> ComputeInstance
        "ROUTES_TO",  # LoadBalancer -> Compute, Subnet -> Gateway
        "ASSUMES",  # Compute -> PermissionRole
        "HAS_POLICY",  # PermissionRole/UserAccount -> PermissionPolicy
        "MONITORS",  # Alarm/AuditLog -> the resource it observes
        "USES_SECRET",  # Compute -> Secret
        "ENCRYPTED_BY",  # Storage -> EncryptionKey
        "MEMBER_OF",  # Compute -> target group / cluster
        "PROTECTED_BY",  # Compute -> Firewall
        "RESOLVES_TO",  # DnsRecord -> anything
        "PEERED_WITH",  # Network <-> Network  (symmetric)
        "INVOKES",  # Compute -> Compute / ApiEndpoint
        "READS_FROM",  # Compute -> Storage / Database
        "WRITES_TO",  # Compute -> Storage / Database
        "PART_OF",  # resource -> Workload
        "RELATED_TO",  # honest fallback for a mapped-but-unclassified relationship
    }
)

#: Relationships with no meaningful direction. Stored ONCE with endpoints ordered
#: lexicographically, so a VPC peering observed from both accounts yields one edge
#: rather than two mirrored ones.
SYMMETRIC_RELS: frozenset[str] = frozenset({"PEERED_WITH"})

#: Relationships expressing GROUPING rather than dependency. They terminate on
#: synthetic nodes (a Workload belongs to no account and no cloud), so counting them
#: in the cross-account / cross-region / cross-provider metrics would inflate every
#: number with artefacts of our own modelling. Excluded from those metrics and from
#: reachability walks; kept in the graph because membership is what makes a workload
#: queryable.
#: (CONTAINS is deliberately NOT here: "instance in VPC" is a real dependency
#: between real resources, and a VPC in another account is exactly the kind of
#: cross-account fact we must not filter away.)
STRUCTURAL_RELS: frozenset[str] = frozenset({"PART_OF"})

#: Kinds that are PLACES, not conduits: a path may END at one, or START from one, but
#: must not pass THROUGH one.
#:
#: A VPC in a real account has ~100 CONTAINS edges, so entering it and leaving by a
#: different child puts any two resources in that VPC two hops apart. Those hops are
#: co-location, not a dependency: "the NLB and this Lambda's security group are both in
#: vpc-02f0a1" says nothing about whether one reaches the other. Measured on a real
#: estate, allowing hub transit inflated 4-hop reachability from 51 nodes to 159, almost
#: all of it VPC membership — which makes a blast radius report the VPC's inventory.
#:
#: The CONTAINS edge itself stays a first-class, queryable fact; this constrains only
#: multi-hop TRAVERSAL. Same rule as :data:`STRUCTURAL_RELS`, applied to the node.
CONTAINER_KINDS: frozenset[str] = frozenset(
    {
        "Tenant",
        "Network",
        "Subnet",
        "Deployment",
        "ContainerCluster",
        "Workload",
    }
)


def is_transitable(kind: str) -> bool:
    """True when a multi-hop path may continue THROUGH a node of this kind."""
    return kind not in CONTAINER_KINDS


#: Providers that exist only inside this model, never in a cloud.
SYNTHETIC_PROVIDERS: frozenset[str] = frozenset({"topo"})

#: Fallback when a native relationship name has no mapping. Recorded in coverage.
UNKNOWN_REL = "RELATED_TO"


def orient(from_id: str, to_id: str, rel: str) -> tuple[str, str]:
    """Endpoint ordering for an edge, canonicalizing symmetric relationships."""
    if rel in SYMMETRIC_RELS and to_id < from_id:
        return to_id, from_id
    return from_id, to_id
