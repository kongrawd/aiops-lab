"""The AWS adapter's payload helpers, and the collector's retry classification.

Every case here came out of running the adapter against a real 5-account organization,
not from reading the API docs. The ARN-attribution one in particular turned 0
cross-account edges into 11.
"""

from __future__ import annotations

import pytest

from topo.model.raw import RawResource
from topo.providers import base
from topo.providers.aws_config import (
    CONFIG_ATTR_EDGES,
    _as_id_list,
    _dig,
    _ref,
    _tags,
    is_global_type,
    parse_arn,
    parse_regions,
    relationship_name,
    short_type,
)

# ---------------------------------------------------------------------------
# a stubbed boto3, so the adapter's own wiring is testable with no credentials
# ---------------------------------------------------------------------------


class _Client:
    """Records the region it was built for, which is the thing under test."""

    def __init__(self, name: str, region: str | None) -> None:
        self.name, self.region = name, region

    def get_caller_identity(self):
        return {"Account": "111111111111"}

    def get_paginator(self, _name: str):
        raise AssertionError("no API calls expected in these tests")


class _Session:
    _default_region = "ap-southeast-1"

    def __init__(self, profile_name=None, region_name=None, **_kw) -> None:
        self.region_name = region_name or type(self)._default_region

    def client(self, name: str, region_name: str | None = None):
        return _Client(name, region_name or self.region_name)


@pytest.fixture
def fake_boto3(monkeypatch):
    import sys
    import types

    mod = types.ModuleType("boto3")
    mod.Session = _Session
    monkeypatch.setitem(sys.modules, "boto3", mod)
    return mod


def _provider(**kw):
    from topo.providers.aws_config import AwsConfigProvider

    return AwsConfigProvider(run_id="test", **kw)


@pytest.fixture
def aws_local_multiregion(fake_boto3):
    return _provider(regions="ap-southeast-1,ap-southeast-7")


@pytest.fixture
def aws_local_default_region(fake_boto3):
    return _provider()


@pytest.fixture
def aws_aggregated_with_regions(fake_boto3):
    return _provider(aggregator="agg", regions="ap-southeast-1,ap-southeast-7")


@pytest.fixture
def aws_stub_items(monkeypatch, fake_boto3):
    """Build a local-mode provider whose Config query returns the given items.

    Patches ``_select`` rather than the paginator: the region handling under test lives
    in ``resources()``, and going through the real pager would only be testing the stub.
    """

    def make(items, region="ap-southeast-1"):
        from topo.model.identity import Scope, Tenant

        provider = _provider(regions=region)
        monkeypatch.setattr(provider, "_select", lambda _scope: iter(items))
        tenant = Tenant(provider="aws", tenant_id="111111111111")
        return provider, Scope(tenant=tenant, region=region)

    return make


def _res(**kw) -> RawResource:
    base_ = dict(
        provider="aws",
        tenant_id="111111111111",
        native_type="AWS::EC2::Instance",
        native_id="i-1",
        region="eu-west-1",
    )
    return RawResource(**{**base_, **kw})


# ---------------------------------------------------------------------------
# ARN attribution: the fix that made cross-account edges appear at all
# ---------------------------------------------------------------------------


def test_an_arns_own_account_beats_the_referencing_resources():
    """An ARN is the one place AWS tells us a dependency leaves the account.

    Inheriting the source's account instead relabels every cross-account reference as
    local, silently erasing exactly the edges this tool exists to find.
    """
    arn = "arn:aws:wafv2:eu-west-1:999999999999:regional/managedruleset/x"
    ref = _ref("aws", _res(), "AWS::WAFv2::WebACL", arn)
    assert ref.tenant_id == "999999999999"
    assert ref.arn == arn


def test_a_bare_id_inherits_the_source_account_and_region():
    """Config relationships are overwhelmingly account-local, so that is the default.

    The Resolver widens the search when the default misses.
    """
    ref = _ref("aws", _res(), "AWS::EC2::VPC", "vpc-1")
    assert (ref.tenant_id, ref.region) == ("111111111111", "eu-west-1")
    assert ref.arn is None


def test_a_region_less_arn_on_a_REGIONAL_type_keeps_the_sources_region():
    """An S3 bucket ARN carries no region, yet buckets are regional.

    So an empty region segment must not be read as "global" — which is exactly why
    ``is_global_type`` is an explicit set rather than derived from the ARN. (An IAM role
    *is* global and is region-less by that rule, not by this one.)
    """
    ref = _ref("aws", _res(), "AWS::S3::Bucket", "arn:aws:s3:::my-bucket")
    assert ref.region == "eu-west-1"
    # An S3 ARN has no '/', so the bare-id fallback keeps the whole ARN. Harmless: the
    # Resolver indexes ARNs exactly, so this still matches the collected bucket.
    assert ref.arn == "arn:aws:s3:::my-bucket"


def test_an_arn_also_yields_a_bare_native_id_for_the_resolver():
    """Config names most resources by bare id, so give the Resolver a way to match."""
    ref = _ref("aws", _res(), "AWS::IAM::Role", "arn:aws:iam::222222222222:role/my-role")
    assert ref.native_id == "my-role"


@pytest.mark.parametrize(
    "arn,expected",
    [
        ("arn:aws:ec2:eu-west-1:111111111111:volume/vol-1", ("111111111111", "eu-west-1")),
        ("arn:aws:iam::111111111111:role/r", ("111111111111", None)),
        ("arn:aws:s3:::my-bucket", (None, None)),
        ("not-an-arn", (None, None)),
        ("arn:aws:too:short", (None, None)),
    ],
)
def test_parse_arn(arn, expected):
    assert parse_arn(arn) == expected


# ---------------------------------------------------------------------------
# Config's relationship-name quirks
# ---------------------------------------------------------------------------


def test_a_generic_verb_is_qualified_with_its_target_type():
    """Config emits both `"Contains "` + resourceType and `"Contains Subnet"`.

    Folding them gives one map entry per concept instead of two.
    """
    assert relationship_name("Contains ", "AWS::EC2::Subnet") == "Contains Subnet"
    assert relationship_name("Contains Subnet", "AWS::EC2::Subnet") == "Contains Subnet"


def test_a_container_source_is_qualified_by_the_SOURCE_type_instead():
    """Stack membership is membership whether the member is a function or a bucket.

    Target-qualifying produced 39 keys against a real estate, and read as
    "Stack INVOKES Function" — wrong, and it hid the best workload-grouping signal.
    """
    for target in ("AWS::Lambda::Function", "AWS::S3::Bucket", "AWS::SQS::Queue"):
        assert (
            relationship_name("Contains ", target, "AWS::CloudFormation::Stack")
            == "Stack Contains"
        )


def test_a_specific_relationship_name_is_left_alone():
    assert relationship_name("Is peered with Vpc", "AWS::EC2::VPC") == "Is peered with Vpc"


def test_an_absent_relationship_name_gets_an_honest_generic():
    assert relationship_name(None, None) == "Is associated with"
    assert relationship_name("   ", None) == "Is associated with"


def test_short_type():
    assert short_type("AWS::EC2::Subnet") == "Subnet"
    assert short_type("") == ""


def test_derived_attribute_rels_are_distinct_from_configs_prose_names():
    """Sharing a key would make retuning a reported relationship retune a derived one,
    even though the two carry different evidence."""
    for native_rel, _target in CONFIG_ATTR_EDGES.values():
        assert native_rel.startswith("attr:")


def test_every_derived_attribute_rel_is_mapped(maps):
    """A derived edge with no mapping is silently downgraded to RELATED_TO."""
    for native_rel, _target in CONFIG_ATTR_EDGES.values():
        _rule, mapped = maps.rel_for("aws", native_rel)
        assert mapped, f"{native_rel} has no entry in rels.yaml"


# ---------------------------------------------------------------------------
# payload shapes AWS uses interchangeably
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ({"env": "prod"}, {"env": "prod"}),
        ([{"key": "env", "value": "prod"}], {"env": "prod"}),
        ([{"Key": "env", "Value": "prod"}], {"env": "prod"}),
        ('{"env": "prod"}', {"env": "prod"}),
        ("not json", {}),
        (None, {}),
        ([{"key": "env"}], {"env": ""}),
    ],
)
def test_tags_normalizes_configs_several_encodings(raw, expected):
    assert _tags(raw) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        ("sg-1", ["sg-1"]),
        (["sg-1", "sg-2"], ["sg-1", "sg-2"]),
        ([{"groupId": "sg-1"}], ["sg-1"]),
        ([{"GroupId": "sg-1"}, {"subnetId": "sn-1"}], ["sg-1", "sn-1"]),
        (None, []),
        (42, []),
        ([{"unrecognised": "x"}], []),
    ],
)
def test_as_id_list_coerces_the_three_encodings(value, expected):
    assert _as_id_list(value) == expected


def test_dig_follows_a_dotted_path_and_tolerates_absence():
    payload = {"vpcConfig": {"vpcId": "vpc-1"}}
    assert _dig(payload, "vpcConfig.vpcId") == "vpc-1"
    assert _dig(payload, "vpcConfig.missing") is None
    assert _dig(payload, "missing.vpcId") is None
    assert _dig("a string", "vpcId") is None


# ---------------------------------------------------------------------------
# global resource types
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "native_type",
    [
        "AWS::IAM::Role",
        "AWS::IAM::Policy",
        "AWS::IAM::User",
        "AWS::CloudFront::Distribution",
        "AWS::Route53::HostedZone",
        "AWS::Organizations::Account",
        "AWS::GlobalAccelerator::Accelerator",
        "AWS::WAF::WebACL",
        "AWS::S3::AccountPublicAccessBlock",
    ],
)
def test_global_types_are_recognised(native_type):
    assert is_global_type(native_type)


@pytest.mark.parametrize(
    "native_type",
    [
        # An S3 bucket ARN carries no region either, yet buckets are regional — which
        # is why the global set is explicit rather than derived from the ARN.
        "AWS::S3::Bucket",
        "AWS::EC2::Instance",
        # Prefix boundaries: these must NOT be caught by AWS::Route53:: / AWS::WAF::
        "AWS::Route53Resolver::ResolverRule",
        "AWS::WAFRegional::WebACL",
        # WAFv2 is genuinely both, depending on scope, so it is left alone.
        "AWS::WAFv2::WebACL",
        "",
    ],
)
def test_regional_types_are_not_mistaken_for_global(native_type):
    assert not is_global_type(native_type)


def test_a_global_resources_reported_region_is_discarded(aws_stub_items):
    """Config records global types in a REGIONAL recorder and reports that region.

    Believing it fabricates cross-region edges (a Lambda in one region "crossing" to a
    role in another) and duplicates the role once per recorder — both observed on a
    real Control Tower org.
    """
    provider, scope = aws_stub_items(
        [
            {"resourceType": "AWS::IAM::Role", "resourceId": "r-1",
             "arn": "arn:aws:iam::111111111111:role/r-1"},
            {"resourceType": "AWS::EC2::Instance", "resourceId": "i-1"},
        ]
    )
    by_type = {r.native_type: r for r in provider.resources(scope)}
    assert by_type["AWS::IAM::Role"].region is None, "global type kept a region"
    assert by_type["AWS::EC2::Instance"].region == "ap-southeast-1"


def test_one_global_resource_seen_by_two_recorders_is_one_node(aws_stub_items):
    """Region is part of the synthetic node id, so a region left on a global resource
    turns one role into two nodes that never merge."""
    from topo.canonicalize import resource_node_id

    item = {"resourceType": "AWS::IAM::Role", "resourceId": "r-1"}
    ids = set()
    for region in ("ap-southeast-1", "ap-southeast-7"):
        provider, scope = aws_stub_items([item], region=region)
        ids.update(resource_node_id(r) for r in provider.resources(scope))
    assert len(ids) == 1, f"the same role became {len(ids)} nodes: {ids}"


def test_a_reference_to_a_global_type_is_region_less(aws_stub_items):
    """Otherwise the most precise lookup key carries the REFERRER's region, and only
    the Resolver's widening saves the match — one silent step from a dangling edge."""
    ref = _ref("aws", _res(region="ap-southeast-7"), "AWS::IAM::Role", "my-role")
    assert ref.region is None
    arn_ref = _ref(
        "aws", _res(region="ap-southeast-7"), "AWS::IAM::Role",
        "arn:aws:iam::222222222222:role/my-role",
    )
    assert arn_ref.region is None
    assert arn_ref.tenant_id == "222222222222", "ARN account attribution must still win"


# ---------------------------------------------------------------------------
# multi-region
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        ("ap-southeast-1,ap-southeast-7", ["ap-southeast-1", "ap-southeast-7"]),
        (" ap-southeast-1 , ap-southeast-7 ", ["ap-southeast-1", "ap-southeast-7"]),
        (["ap-southeast-1", "ap-southeast-7"], ["ap-southeast-1", "ap-southeast-7"]),
        ("ap-southeast-1,,ap-southeast-1", ["ap-southeast-1"]),
        ("", []),
        (None, []),
    ],
)
def test_parse_regions_accepts_both_a_csv_string_and_a_list(value, expected):
    """The option arrives from the CLI as a string and from config.yaml as a list.

    One parser for both, because two is how they drift. Order preserved, duplicates
    dropped.
    """
    assert parse_regions(value) == expected


def test_local_mode_yields_one_scope_per_region(aws_local_multiregion):
    """Config is regional: each region is a separate call against a separate recorder.

    One scope per region is what gives per-region failure isolation and a per-region
    delete sweep — re-scanning ap-southeast-1 must not delete ap-southeast-7's rows.
    """
    tenant = next(iter(aws_local_multiregion.tenants()))
    scopes = list(aws_local_multiregion.scopes(tenant))
    assert [s.region for s in scopes] == ["ap-southeast-1", "ap-southeast-7"]
    assert [str(s) for s in scopes] == [
        "aws/111111111111/ap-southeast-1",
        "aws/111111111111/ap-southeast-7",
    ]


def test_each_region_gets_its_own_config_client(aws_local_multiregion):
    """Keying the client cache by account alone would answer every region with the
    first region's recorder and label the rows with the wrong region."""
    a = aws_local_multiregion._config_client_for("111111111111", "ap-southeast-1")
    b = aws_local_multiregion._config_client_for("111111111111", "ap-southeast-7")
    assert a is not b
    # ...and each is cached, so a paged sweep does not rebuild it per page.
    assert aws_local_multiregion._config_client_for("111111111111", "ap-southeast-7") is b


def test_regions_defaults_to_the_profile_region(aws_local_default_region):
    assert aws_local_default_region.regions == ["ap-southeast-1"]


def test_aggregated_mode_ignores_regions(aws_aggregated_with_regions):
    """The aggregator already spans its own regions; fanning out would issue N
    redundant queries and each resource's true region arrives on its own field."""
    tenant = next(iter(aws_aggregated_with_regions.tenants()))
    scopes = list(aws_aggregated_with_regions.scopes(tenant))
    assert len(scopes) == 1
    assert scopes[0].region is None


def test_local_mode_without_any_region_fails_loudly(fake_boto3, monkeypatch):
    """A regional query with no region is unanswerable; guessing one would be worse."""
    from topo.providers.aws_config import AwsConfigProvider

    monkeypatch.setattr(fake_boto3.Session, "_default_region", None, raising=False)
    with pytest.raises(SystemExit, match="no region"):
        AwsConfigProvider(run_id="t", region=None, regions=None, profile="no-region")


# ---------------------------------------------------------------------------
# retry classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        "ThrottlingException: Rate exceeded",
        "TooManyRequestsException",
        "An error occurred (RequestLimitExceeded)",
        "ServiceUnavailable",
        "EndpointConnectionError: could not connect",
        "HTTP 503",
    ],
)
def test_transient_failures_are_retryable(message):
    assert base.is_retryable(RuntimeError(message))


@pytest.mark.parametrize(
    "message",
    [
        "AccessDeniedException: not authorized",
        "ValidationException: bad expression",
        "NoSuchConfigurationAggregatorException",
    ],
)
def test_permanent_failures_are_not_retried(message):
    """Retrying AccessDenied turns a clear error message into a slow one."""
    assert not base.is_retryable(RuntimeError(message))


def test_with_retry_gives_up_after_the_attempt_budget(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    calls = []

    def always_throttled():
        calls.append(1)
        raise RuntimeError("ThrottlingException")

    with pytest.raises(RuntimeError):
        base.with_retry(always_throttled, attempts=3)
    assert len(calls) == 3


def test_with_retry_succeeds_after_a_transient_failure(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    state = {"n": 0}

    def flaky():
        state["n"] += 1
        if state["n"] < 3:
            raise RuntimeError("SlowDown")
        return "ok"

    assert base.with_retry(flaky) == "ok"
    assert state["n"] == 3


def test_with_retry_does_not_retry_a_permanent_failure():
    calls = []

    def denied():
        calls.append(1)
        raise RuntimeError("AccessDeniedException")

    with pytest.raises(RuntimeError):
        base.with_retry(denied, attempts=4)
    assert len(calls) == 1
