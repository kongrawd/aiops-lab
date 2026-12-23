"""Layer 1 - AWS adapter over an AWS Config organization aggregator.

Chosen over per-service ``Describe*`` calls because a Config aggregator is the one
AWS interface that is already org-wide, already multi-region and already
multi-service: a single ``SelectAggregateResourceConfig`` SQL statement returns
configuration items from every account and region the aggregator covers. That maps
almost exactly onto this project's objective, so the adapter stays thin.

Prerequisites, which are org-level decisions rather than code:

* AWS Config recording enabled in each account and region you want visibility into.
* A configuration aggregator (organization-wide, or with explicit account/region
  sources) in the account this runs from.
* ``config:SelectAggregateResourceConfig`` plus ``organizations:ListAccounts`` /
  ``ListParents`` for the OU hierarchy.

KNOWN LIMITATION -- read before trusting the edge count. AWS reduced the set of
relationships reported in Config configuration items, so ``relationships[]`` alone
under-reports real topology. This adapter therefore derives edges from two sources:
the reported relationships, and a table of well-known configuration attributes
(``vpcId``, ``subnetId``, ``kmsKeyId``, ...). Verify coverage for your own resource
types with ``topo coverage`` before treating the graph as complete.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from topo.model.identity import ResourceRef, Scope, Tenant
from topo.model.raw import RawEdge, RawResource
from topo.providers.base import source_for

#: Configuration-item fields common to both query modes. Selected explicitly rather
#: than via `SELECT *` to keep responses small and the payload shape predictable.
#: ``accountId``/``awsRegion`` are NOT here: they exist only on the aggregate API and
#: are added by :meth:`AwsConfigProvider._select` in aggregated mode.
SELECT_FIELDS = (
    "resourceType",
    "resourceId",
    "resourceName",
    "arn",
    "availabilityZone",
    "resourceCreationTime",
    "configurationItemStatus",
    "tags",
    "relationships",
    "configuration",
)

#: Edges recoverable from configuration attributes when Config does not report them
#: as relationships. Keyed by the attribute path inside ``configuration``; the value
#: names the synthetic relationship and the resource type the id refers to.
#:
#: Names are prefixed ``attr:`` and are DISTINCT from Config's own prose relationship
#: names. Sharing a key would mean retuning a reported relationship silently retunes a
#: derived one, even though the two carry different evidence - and it made derived
#: edges duplicate reported ones with a different direction. They still resolve through
#: ``maps/rels.yaml`` like everything else, so no downstream layer special-cases them.
CONFIG_ATTR_EDGES: dict[str, tuple[str, str]] = {
    "vpcId": ("attr:vpcId", "AWS::EC2::VPC"),
    "subnetId": ("attr:subnetId", "AWS::EC2::Subnet"),
    "kmsKeyId": ("attr:kmsKey", "AWS::KMS::Key"),
    "kmsKeyArn": ("attr:kmsKey", "AWS::KMS::Key"),
    "dbSubnetGroup.vpcId": ("attr:vpcId", "AWS::EC2::VPC"),
    "iamInstanceProfile.arn": ("attr:role", "AWS::IAM::Role"),
    "role": ("attr:role", "AWS::IAM::Role"),
    "roleArn": ("attr:role", "AWS::IAM::Role"),
    "vpcConfig.vpcId": ("attr:vpcId", "AWS::EC2::VPC"),
    "loadBalancerArn": ("attr:loadBalancer", "AWS::ElasticLoadBalancingV2::LoadBalancer"),
}

#: Relationship names AWS Config emits WITHOUT a type suffix, e.g. ``"Contains "``
#: (note the trailing space) where the target's type lives in the sibling
#: ``resourceType`` field instead.
#:
#: Observed in real Config data: the same logical relationship appears both as
#: ``"Contains Subnet"`` and as ``"Contains "`` + ``resourceType=AWS::EC2::Subnet``,
#: depending on resource type. :func:`relationship_name` folds the two forms into one
#: so ``maps/rels.yaml`` needs a single entry rather than two per relationship.
#:
#: Normalizing here rather than in the canonicalizer is deliberate: this is a quirk of
#: one provider's API, and Layer 2 must not accumulate per-cloud special cases.
GENERIC_RELATIONSHIP_NAMES = frozenset(
    {"Contains", "Is contained in", "Is associated with", "Is attached to"}
)


def short_type(native_type: str) -> str:
    """Last segment of an AWS type name: ``AWS::EC2::Subnet`` -> ``Subnet``."""
    return native_type.rsplit("::", 1)[-1] if native_type else ""


#: AWS resource types that are GLOBAL, not regional.
#:
#: Config records global types inside a *regional* recorder (that is what
#: ``includeGlobalResourceTypes`` does), and reports them with that recorder's region.
#: Taking that at face value is wrong in two ways:
#:
#: 1. It fabricates cross-region edges. An IAM role reported by the ap-southeast-1
#:    recorder looks like it lives there, so a Lambda in ap-southeast-7 assuming it
#:    registers as CROSS-REGION. Observed on a real Control Tower org.
#: 2. It duplicates the resource. Two recorders that both include global types report
#:    the same role twice, and since region is part of the synthetic node id, one role
#:    becomes two nodes that never merge.
#:
#: Matched on the ``AWS::Service::`` prefix so the boundary is exact:
#: ``AWS::Route53::`` does not catch the regional ``AWS::Route53Resolver::``, and
#: ``AWS::WAF::`` (classic, global) does not catch ``AWS::WAFRegional::`` or
#: ``AWS::WAFv2::`` — WAFv2 is genuinely both, depending on scope, so it is left alone.
GLOBAL_TYPE_PREFIXES: tuple[str, ...] = (
    "AWS::IAM::",
    "AWS::Organizations::",
    "AWS::CloudFront::",
    "AWS::Route53::",
    "AWS::GlobalAccelerator::",
    "AWS::WAF::",
)

#: Individually-named global types that share a prefix with regional ones, so a prefix
#: rule cannot express them. Deliberately short: an over-broad entry here silently
#: relocates a real regional resource, which is worse than the bug it fixes.
GLOBAL_TYPES: frozenset[str] = frozenset(
    {
        "AWS::S3::AccountPublicAccessBlock",
        "AWS::Account::Account",
    }
)


def is_global_type(native_type: str) -> bool:
    """True when this AWS type is global and its reported region should be discarded.

    Note this cannot be inferred from the ARN's region segment being empty: an S3
    bucket ARN carries no region either, yet buckets are firmly regional. So the set is
    explicit rather than derived.
    """
    if not native_type:
        return False
    return native_type in GLOBAL_TYPES or native_type.startswith(GLOBAL_TYPE_PREFIXES)


def parse_regions(value: str | list[str] | None) -> list[str]:
    """Normalize a region option into an ordered, de-duplicated list.

    Accepts a comma-separated string (from the CLI) or a list (from ``config.yaml``),
    because the same option arrives by both routes and having two parsers is how they
    drift. Order is preserved so scan output reads in the order the user asked for.
    """
    if not value:
        return []
    parts = value.split(",") if isinstance(value, str) else list(value)
    return list(dict.fromkeys(p.strip() for p in parts if p and p.strip()))


#: Source types whose generic ``"Contains "`` means MEMBERSHIP rather than a semantic
#: dependency. A CloudFormation stack "contains" a Lambda function because the function
#: is part of the stack - not because the stack invokes it.
#:
#: Without this distinction the same key served both readings, and stack membership was
#: being recorded as INVOKES / READS_FROM / WRITES_TO: wrong edges, and the loss of the
#: single best signal for grouping resources into workloads.
CONTAINER_SOURCE_TYPES = frozenset(
    {
        "AWS::CloudFormation::Stack",
        "AWS::ServiceCatalog::Portfolio",
        "AWS::Backup::BackupPlan",
    }
)


def relationship_name(
    raw_name: str | None, target_type: str | None, source_type: str | None = None
) -> str:
    """Config's relationship name, normalized to an unambiguous map key.

    Trims the stray whitespace Config emits, and qualifies a generic verb with its
    target type so that ``("Contains ", AWS::EC2::Subnet)`` and ``"Contains Subnet"``
    both become ``"Contains Subnet"`` - one key in ``maps/rels.yaml`` per concept.

    Generic verbs from a CONTAINER source are qualified with the SOURCE type and drop
    the target type entirely, because ``"Contains Function"`` means something different
    depending on who said it - and for a container the answer never varies with the
    target. Stack membership is membership whether the member is a function or a bucket,
    so ``"Stack Contains"`` is one map entry rather than the 39 the target-qualified form
    produced against a real estate.
    """
    name = (raw_name or "").strip()
    if not name:
        name = "Is associated with"
    if name not in GENERIC_RELATIONSHIP_NAMES:
        return name

    if source_type in CONTAINER_SOURCE_TYPES:
        return f"{short_type(source_type)} {name}"
    target = short_type(target_type) if target_type else ""
    return f"{name} {target}".strip() if target else name


#: Attribute paths holding a LIST of ids rather than a single one.
CONFIG_ATTR_LIST_EDGES: dict[str, tuple[str, str]] = {
    "securityGroups": ("attr:securityGroup", "AWS::EC2::SecurityGroup"),
    "vpcConfig.securityGroupIds": ("attr:securityGroup", "AWS::EC2::SecurityGroup"),
    "vpcConfig.subnetIds": ("attr:subnetId", "AWS::EC2::Subnet"),
    "subnets": ("attr:subnetId", "AWS::EC2::Subnet"),
}


class AwsConfigProvider:
    """Reads AWS Config through the ResourceProvider contract.

    Runs in one of two modes, because the org-wide prerequisites are frequently
    absent in exactly the accounts people want to inspect first:

    ``aggregated`` (``aggregator`` given)
        ``SelectAggregateResourceConfig`` over an organization aggregator. One query
        spans every account and region the aggregator covers. This is the mode the
        objective actually wants.

    ``local`` (no ``aggregator``)
        ``SelectResourceConfig`` against this account's own Config recorder, in the
        session region only. No aggregator, no Organizations access and no writes
        required - so a member account can produce a real graph immediately.

    The mode is recorded on every ``SourceRef``, because ``local`` is a genuinely
    narrower view - one account, one region. Treating its output as org-wide would be
    a mistake, so the difference is visible in the data and not only in these docs.
    """

    provider = "aws"
    adapter = "aws_config"

    def __init__(
        self,
        run_id: str,
        aggregator: str | None = None,
        region: str | None = None,
        regions: str | list[str] | None = None,
        profile: str | None = None,
        assume_role: str | None = None,
        external_id: str | None = None,
    ) -> None:
        import boto3  # imported lazily so the rest of the tool needs no AWS SDK

        self.run_id = run_id
        self.aggregator = aggregator
        self.mode = "aggregated" if aggregator else "local"
        #: Role name to assume in each member account when fanning out in local mode.
        #: ``OrganizationAccountAccessRole`` exists by default in accounts created
        #: through Organizations. None means "only look at the caller's own account".
        self.assume_role = assume_role
        self.external_id = external_id

        self._session = boto3.Session(profile_name=profile, region_name=region)
        self.region = self._session.region_name
        #: Regions to sweep in ``local`` mode, one scope each. Config is a REGIONAL
        #: service: a client in ap-southeast-1 cannot see ap-southeast-7's recorder, so
        #: multi-region genuinely means multiple clients and multiple scopes rather than
        #: one query with a filter.
        self.regions = parse_regions(regions) or ([self.region] if self.region else [])
        if not self.regions and self.mode == "local":
            raise SystemExit(
                "no region: pass --regions, or set one on the profile "
                "(local mode queries a regional Config recorder)"
            )

        self._config = self._session.client("config")
        self._orgs = self._session.client("organizations")
        self._sts = self._session.client("sts")
        self.caller_account = self._sts.get_caller_identity()["Account"]
        #: (account, region) -> Config client. Keyed by BOTH because Config is regional;
        #: keying by account alone would silently answer every region with the first
        #: region's recorder and label the results with the wrong region.
        self._config_clients: dict[tuple[str, str], Any] = {}
        if self.region:
            self._config_clients[(self.caller_account, self.region)] = self._config

    # -- ResourceProvider ---------------------------------------------------

    def tenants(self) -> Iterable[Tenant]:
        """Org accounts with their OU paths, degrading to just the caller's account.

        The OU path is what turns "cross-org" into a query dimension, so Organizations
        is tried first. But ``ListAccounts`` is only permitted from the management
        account or a delegated admin; from an ordinary member account it returns
        AccessDenied.

        Rather than fail the run, fall back to the single caller account with an EMPTY
        ``parent_path``. Empty is the honest answer: this account's OU is genuinely
        unknown here, and inventing one would silently corrupt every cross-org result.
        The visible consequence is that ``cross_org_relations`` returns nothing -
        correct, because that question is unanswerable with these permissions.
        """
        try:
            found_any = False
            for page in self._orgs.get_paginator("list_accounts").paginate():
                for acct in page["Accounts"]:
                    if acct["Status"] != "ACTIVE":
                        continue
                    found_any = True
                    yield Tenant(
                        provider=self.provider,
                        tenant_id=acct["Id"],
                        name=acct.get("Name"),
                        parent_path=self._org_path(acct["Id"]),
                        status=acct["Status"],
                    )
            if found_any:
                return
        except Exception:  # noqa: BLE001 - degradation IS the behaviour; see docstring
            pass

        yield Tenant(
            provider=self.provider,
            tenant_id=self.caller_account,
            name=None,
            parent_path=(),
            status="ACTIVE",
        )

    def scopes(self, tenant: Tenant) -> Iterable[Scope]:
        """Scopes we can actually read for ``tenant`` - possibly none.

        In ``aggregated`` mode: one scope with ``region=None``, because the aggregator
        already spans every region and each resource's true region arrives on its own
        ``awsRegion`` field. Fanning out per region would issue N redundant queries.

        In ``local`` mode one scope per (tenant, region) in ``self.regions``, and a tenant
        is only in scope if we can reach it: the caller's own account always, others only
        when ``assume_role`` is set.

        One scope PER REGION rather than one scope that sweeps several: Config is a
        regional service, so each region is a separate API call against a separate
        recorder. Making that structure explicit is what gives per-region failure
        isolation (a region with no recorder shows as its own zero-count row) and a
        per-region delete sweep (re-scanning ap-southeast-1 must not delete
        ap-southeast-7's resources).

        Yielding NOTHING for an unreachable account is deliberate. ``SelectResourceConfig``
        ignores the account we are asking about and always answers for the caller, so
        emitting a scope per org account without a role to assume would return the
        caller's resources N times over, each batch mislabelled with a different
        ``tenant_id`` - a graph that looks org-wide and is entirely fictional.
        """
        if self.mode == "aggregated":
            yield Scope(tenant=tenant, region=None)
            return
        if tenant.tenant_id == self.caller_account or self.assume_role:
            for region in self.regions:
                yield Scope(tenant=tenant, region=region)

    def _config_client_for(self, account_id: str, region: str):
        """Config client for one ``(account, region)``, assuming a role when needed.

        Cached per pair: a sweep calls this once per resource page, and re-assuming a
        role each time would triple the API calls for no benefit. The region is part of
        the key because Config is regional - a client built for ap-southeast-1 answers
        with ap-southeast-1's recorder no matter which region you meant to ask about.
        """
        cached = self._config_clients.get((account_id, region))
        if cached is not None:
            return cached

        import boto3

        if account_id == self.caller_account:
            # Our own account in a different region: a plain regional client, no
            # AssumeRole round-trip needed.
            client = self._session.client("config", region_name=region)
        else:
            params = {
                "RoleArn": f"arn:aws:iam::{account_id}:role/{self.assume_role}",
                "RoleSessionName": "topo-collector",
            }
            if self.external_id:
                # Guards against the confused-deputy problem when the collector role is
                # shared with a third party.
                params["ExternalId"] = self.external_id
            creds = self._sts.assume_role(**params)["Credentials"]
            client = boto3.Session(
                aws_access_key_id=creds["AccessKeyId"],
                aws_secret_access_key=creds["SecretAccessKey"],
                aws_session_token=creds["SessionToken"],
                region_name=region,
            ).client("config")

        self._config_clients[(account_id, region)] = client
        return client

    def resources(self, scope: Scope) -> Iterable[RawResource]:
        source = source_for(self, f"config:{self.mode}", self.run_id, str(scope))
        for item in self._select(scope):
            yield RawResource(
                provider=self.provider,
                # Trust the row's own accountId in aggregated mode; local mode omits
                # the field, so the scope's account is the only answer available.
                tenant_id=item.get("accountId") or scope.tenant_id,
                native_type=item["resourceType"],
                native_id=item["resourceId"],
                # Local mode does not return awsRegion (every row is this region).
                # A GLOBAL type's reported region is an artefact of which regional
                # recorder captured it, so it is discarded rather than believed - see
                # is_global_type(). None canonicalizes to "global" downstream.
                region=(
                    None
                    if is_global_type(item["resourceType"])
                    else (item.get("awsRegion") or scope.region)
                ),
                zone=item.get("availabilityZone"),
                arn=item.get("arn"),
                name=item.get("resourceName"),
                status=item.get("configurationItemStatus"),
                created_at=item.get("resourceCreationTime"),
                tags=_tags(item.get("tags")),
                payload=item,
                source=source,
            )

    def relations(self, resource: RawResource) -> Iterable[RawEdge]:
        source = source_for(self, "config:relationships", self.run_id, resource.native_id)
        seen: set[tuple[str, str, str]] = set()

        for ref, native_rel in self._reported_relationships(resource):
            key = (ref.native_type or "", ref.native_id or "", native_rel)
            if key in seen:
                continue
            seen.add(key)
            yield RawEdge(
                provider=self.provider,
                from_ref=resource.self_ref(),
                to_ref=ref,
                native_rel=native_rel,
                source=source,
            )

        for ref, native_rel in self._configuration_relationships(resource):
            key = (ref.native_type or "", ref.native_id or "", native_rel)
            if key in seen:
                continue
            seen.add(key)
            yield RawEdge(
                provider=self.provider,
                from_ref=resource.self_ref(),
                to_ref=ref,
                native_rel=native_rel,
                payload={"derived_from": "configuration"},
                source=source,
            )

    # -- internals ----------------------------------------------------------

    def _select(self, scope: Scope) -> Iterable[dict[str, Any]]:
        """Page a Config advanced query for one scope, yielding parsed items.

        Config returns each result as a JSON *string*, so parsing is required. A row
        that will not parse is skipped rather than aborting the account: one malformed
        item must not cost the other thousands.

        The two modes need different APIs and different fields - ``accountId`` and
        ``awsRegion`` exist only on the aggregate API, and selecting them in local
        mode is a validation error - so the query is built per mode rather than
        filtered afterwards.
        """
        if self.mode == "aggregated":
            fields = ("accountId", "awsRegion", *SELECT_FIELDS)
            expression = (
                f"SELECT {', '.join(fields)} WHERE accountId = '{scope.tenant_id}'"
            )
            paginator = self._config.get_paginator("select_aggregate_resource_config")
            pages = paginator.paginate(
                Expression=expression,
                ConfigurationAggregatorName=self.aggregator,
            )
        else:
            expression = f"SELECT {', '.join(SELECT_FIELDS)}"
            client = self._config_client_for(scope.tenant_id, scope.region or self.region)
            paginator = client.get_paginator("select_resource_config")
            pages = paginator.paginate(Expression=expression)

        for page in pages:
            for row in page.get("Results", []):
                try:
                    yield json.loads(row)
                except (TypeError, ValueError):
                    continue

    def _reported_relationships(
        self, resource: RawResource
    ) -> Iterable[tuple[ResourceRef, str]]:
        """Relationships Config states explicitly on the configuration item."""
        for rel in resource.payload.get("relationships") or []:
            if not isinstance(rel, dict):
                continue
            target_id = rel.get("resourceId")
            if not target_id:
                continue
            target_type = rel.get("resourceType")
            # Config usually gives a bare resourceId here, but for some types (WAF
            # managed rule sets, for instance) it gives a full ARN - which may name a
            # DIFFERENT account. _ref() handles both and lets an ARN's own account win.
            yield (
                _ref(self.provider, resource, target_type, target_id),
                relationship_name(
                    rel.get("relationshipName"), target_type, resource.native_type
                ),
            )

    def _configuration_relationships(
        self, resource: RawResource
    ) -> Iterable[tuple[ResourceRef, str]]:
        """Edges recovered from configuration attributes.

        Compensates for Config's reduced relationship reporting. Only the attribute
        paths in the two tables above are read - this deliberately does not scan the
        payload for anything that looks like an id, because inventing edges from
        coincidental string matches would poison the graph.
        """
        config = resource.payload.get("configuration")
        if isinstance(config, str):
            try:
                config = json.loads(config)
            except (TypeError, ValueError):
                return
        if not isinstance(config, dict):
            return

        for path, (native_rel, target_type) in CONFIG_ATTR_EDGES.items():
            value = _dig(config, path)
            if isinstance(value, str) and value:
                yield _ref(self.provider, resource, target_type, value), native_rel

        for path, (native_rel, target_type) in CONFIG_ATTR_LIST_EDGES.items():
            for value in _as_id_list(_dig(config, path)):
                yield _ref(self.provider, resource, target_type, value), native_rel

    def _org_path(self, account_id: str) -> tuple[str, ...]:
        """Walk ``ListParents`` up to the org root, returning outermost first.

        Returns empty on failure rather than raising: a missing OU path degrades
        cross-org queries but must not cost you the account's resources.
        """
        path: list[str] = []
        current = account_id
        for _ in range(10):  # organizations nest at most 5 deep; 10 bounds any cycle
            try:
                parents = self._orgs.list_parents(ChildId=current).get("Parents", [])
            except Exception:  # noqa: BLE001 - see docstring
                break
            if not parents:
                break
            parent = parents[0]
            path.append(parent["Id"])
            if parent.get("Type") == "ROOT":
                break
            current = parent["Id"]
        return tuple(reversed(path))


# ---------------------------------------------------------------------------
# payload helpers
# ---------------------------------------------------------------------------


def _tags(raw: Any) -> dict[str, str]:
    """Normalize Config's several tag encodings into a flat dict.

    Config returns tags as a dict, or a list of ``{key, value}``, or a JSON string,
    depending on resource type and query shape.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return {}
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items() if v is not None}
    if isinstance(raw, list):
        out: dict[str, str] = {}
        for entry in raw:
            if isinstance(entry, dict):
                key = entry.get("key") or entry.get("Key")
                val = entry.get("value") or entry.get("Value")
                if key is not None:
                    out[str(key)] = str(val) if val is not None else ""
        return out
    return {}


def _dig(obj: Any, dotted_path: str) -> Any:
    """Follow a dotted path into nested dicts, returning None if it does not exist."""
    current = obj
    for part in dotted_path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def _as_id_list(value: Any) -> list[str]:
    """Coerce an attribute holding several ids into a flat list of strings.

    Handles the three encodings AWS uses interchangeably: bare strings, lists of
    strings, and lists of single-key objects such as ``{"groupId": "sg-1"}``.
    """
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for entry in value:
        if isinstance(entry, str):
            out.append(entry)
        elif isinstance(entry, dict):
            for key in ("groupId", "GroupId", "subnetId", "SubnetId", "id", "Id"):
                if entry.get(key):
                    out.append(str(entry[key]))
                    break
    return out


def parse_arn(value: str) -> tuple[str | None, str | None]:
    """Extract ``(account_id, region)`` from an ARN. ``(None, None)`` if not an ARN.

    Either field can be empty in a valid ARN - IAM and S3 ARNs carry no region, S3
    carries no account - so an absent segment is reported as None rather than "".
    """
    if not value.startswith("arn:"):
        return None, None
    parts = value.split(":", 5)
    if len(parts) < 6:
        return None, None
    _arn, _partition, _service, region, account, _resource = parts
    return (account or None), (region or None)


def _ref(provider: str, resource: RawResource, target_type: str | None, value: str) -> ResourceRef:
    """Build a reference to ``value``, accepting either a bare id or a full ARN.

    When ``value`` is an ARN its OWN account and region win over the referencing
    resource's. This matters more than it looks: an ARN is the one place AWS tells us
    a dependency leaves the account, and inheriting the source's account instead would
    relabel every cross-account reference as local - silently erasing exactly the
    edges this project exists to find.

    For a bare id we fall back to the source resource's account and region, which is
    the right default because Config relationships are overwhelmingly account-local,
    and the Resolver widens the search when that default misses.
    """
    # A reference to a global type must be region-less too, or the most precise lookup
    # key carries the REFERRER's region and only the Resolver's widening saves the
    # match. Relying on widening works but is one silent step from a dangling edge.
    global_target = is_global_type(target_type or "")

    if not value.startswith("arn:"):
        return ResourceRef(
            provider=provider,
            tenant_id=resource.tenant_id,
            region=None if global_target else resource.region,
            native_type=target_type,
            native_id=value,
        )

    account, region = parse_arn(value)
    return ResourceRef(
        provider=provider,
        tenant_id=account or resource.tenant_id,
        region=None if global_target else (region or resource.region),
        native_type=target_type,
        # Config identifies most resources by bare id, so use the ARN's trailing
        # segment as native_id to give the Resolver a chance of matching a resource
        # that was collected without its ARN.
        native_id=value.rsplit("/", 1)[-1],
        arn=value,
    )
