"""Layer 0: identity, merge algebra, and the content hash.

Merge must be commutative and associative or the graph depends on the order accounts
happened to be scanned — and that merge is also the mechanism that manufactures
cross-account topology, so an order-dependent merge produces a different set of
cross-account edges on every run.
"""

from __future__ import annotations

import itertools

from topo.canonicalize import merge_edges, merge_nodes
from topo.model.canonical import make_edge, make_node
from topo.model.identity import GLOBAL_REGION, SourceRef, native_key, node_id, normalize_region
from topo.model.taxonomy import ROOT_KIND, ancestry, is_a, orient

# ---------------------------------------------------------------------------
# identity
# ---------------------------------------------------------------------------


def test_arn_wins_over_the_synthetic_urn():
    """The provider's own id is what every other system already uses for this thing."""
    arn = "arn:aws:ec2:eu-west-1:111122223333:volume/vol-1"
    assert node_id("aws", "111122223333", "eu-west-1", "AWS::EC2::Volume", "vol-1", arn) == arn


def test_a_blank_arn_falls_back_to_the_urn():
    for blank in (None, "", "   "):
        got = node_id("aws", "1", "eu-west-1", "T", "x", blank)
        assert got.startswith("urn:topo:")


def test_missing_region_never_produces_an_empty_id_segment():
    """An empty segment makes two different resources collide on one id."""
    a = node_id("aws", "1", None, "AWS::IAM::Role", "r")
    b = node_id("aws", "1", "", "AWS::IAM::Role", "r")
    assert a == b
    assert f":{GLOBAL_REGION}:" in a
    # The type name legitimately contains "::", so check the region slot positionally
    # rather than scanning the whole id for an empty segment.
    assert a.split(":")[4] == GLOBAL_REGION


def test_the_same_native_id_in_two_accounts_yields_two_ids():
    """A shared name pattern (a `default` VPC) must not merge across accounts."""
    a = node_id("aws", "111111111111", "eu-west-1", "AWS::EC2::VPC", "vpc-default")
    b = node_id("aws", "222222222222", "eu-west-1", "AWS::EC2::VPC", "vpc-default")
    assert a != b


def test_normalize_region_is_total():
    assert normalize_region(None) == GLOBAL_REGION
    assert normalize_region("  ") == GLOBAL_REGION
    assert normalize_region(" eu-west-1 ") == "eu-west-1"


def test_native_key_tolerates_absent_fields():
    """Providers under-specify their own relationships; the key must still form."""
    assert native_key("aws", None, None, None, "vpc-1") == "aws|*|global|*|vpc-1"


# ---------------------------------------------------------------------------
# taxonomy
# ---------------------------------------------------------------------------


def test_ancestry_is_most_specific_first_and_reaches_the_root():
    assert ancestry("ComputeInstance") == ("ComputeInstance", "Compute", ROOT_KIND)


def test_an_unknown_kind_still_resolves_rather_than_raising():
    """An unmappable resource must land in the graph flagged, not crash the run."""
    assert ancestry("MadeUpKind") == ("MadeUpKind", "Unknown", ROOT_KIND)


def test_is_a_walks_the_hierarchy():
    assert is_a("BlockStorage", "Storage") and is_a("BlockStorage", ROOT_KIND)
    assert not is_a("BlockStorage", "Compute")


def test_symmetric_relationships_get_one_canonical_ordering():
    """A peering reported from both sides must collapse to a single edge."""
    assert orient("b", "a", "PEERED_WITH") == ("a", "b")
    assert orient("a", "b", "PEERED_WITH") == ("a", "b")
    assert orient("b", "a", "CONTAINS") == ("b", "a")


# ---------------------------------------------------------------------------
# merge algebra
# ---------------------------------------------------------------------------


def _node(**kw):
    base = dict(
        node_id="n1", provider="aws", tenant_id="1", native_type="T", kind="ComputeInstance"
    )
    return make_node(**{**base, **kw})


def test_merge_is_commutative_on_every_pair():
    variants = [
        _node(name="a", tags={"x": "1"}, layers=frozenset({"application"})),
        _node(status="RUNNING", facets=frozenset({"internet_exposed"})),
        _node(observed_only=True, region="eu-west-1"),
        _node(props={"k": "v"}, provenance=(_src("run1"),)),
    ]
    for a, b in itertools.permutations(variants, 2):
        assert merge_nodes(a, b).as_row() == merge_nodes(b, a).as_row()


def test_merge_is_associative():
    a = _node(name="a", layers=frozenset({"application"}))
    b = _node(status="RUNNING", facets=frozenset({"internet_exposed"}))
    c = _node(props={"k": "v"}, region="eu-west-1")
    assert merge_nodes(merge_nodes(a, b), c).as_row() == merge_nodes(a, merge_nodes(b, c)).as_row()


def test_merge_is_idempotent():
    a = _node(name="a", tags={"x": "1"}, provenance=(_src("run1"),))
    assert merge_nodes(a, a).as_row() == a.as_row()


def test_a_real_observation_beats_a_placeholder_either_way_round():
    real = _node(name="real", observed_only=False)
    ph = _node(name=None, observed_only=True, kind="Unknown")
    for merged in (merge_nodes(real, ph), merge_nodes(ph, real)):
        assert merged.name == "real"
        assert merged.observed_only is False
        assert merged.kind == "ComputeInstance"


def test_merge_unions_layers_so_a_facet_contributed_once_is_not_lost():
    a = _node(layers=frozenset({"application"}))
    b = _node(layers=frozenset({"security"}), facets=frozenset({"internet_exposed"}))
    assert merge_nodes(a, b).layers == {"application", "security"}


def test_merge_drops_the_collection_timestamp_from_provenance():
    """Otherwise provenance grows without bound and merge stops being idempotent."""
    a = _node(provenance=(_src("run1", "T1"),))
    b = _node(provenance=(_src("run1", "T2"),))
    assert len(merge_nodes(a, b).provenance) == 1


def test_merging_two_reports_of_one_edge_keeps_the_confident_direction():
    x, y = _node(node_id="x"), _node(node_id="y")
    guessed = make_edge(from_node=x, to_node=y, rel="INVOKES", direction_inferred=True)
    stated = make_edge(from_node=x, to_node=y, rel="INVOKES", direction_inferred=False)
    assert merge_edges(guessed, stated).direction_inferred is False
    assert merge_edges(stated, guessed).direction_inferred is False


# ---------------------------------------------------------------------------
# content hash
# ---------------------------------------------------------------------------


def test_content_hash_ignores_provenance():
    """Provenance carries a run id and a timestamp that differ on every scan.

    Including them would mark every node changed every run and make the delta push
    meaningless.
    """
    a = _node(provenance=(_src("run1", "T1"),))
    b = _node(provenance=(_src("run2", "T2"),))
    assert a.content_hash == b.content_hash


def test_content_hash_is_stable_across_dict_ordering():
    a = _node(tags={"a": "1", "b": "2"}, props={"x": 1, "y": 2})
    b = _node(tags={"b": "2", "a": "1"}, props={"y": 2, "x": 1})
    assert a.content_hash == b.content_hash


def test_content_hash_covers_every_stored_column():
    """Derived from the row by construction, so it cannot drift from what we persist.

    A hand-listed hash omits derived columns, which means changing how one is computed
    leaves the stale value in the store behind a hash that still matches. That bug was
    real: `crosses_region` kept its old value across a logic change because only its
    inputs were hashed.
    """
    from topo.model.canonical import _UNHASHED_COLUMNS, _hash, _hashable

    for obj in (_node(), _sample_edge()):
        row = obj.as_row()
        assert "content_hash" in row
        # The two exclusions must be real columns, or the exclusion list has gone stale.
        assert _UNHASHED_COLUMNS <= set(row), f"stale exclusions: {_UNHASHED_COLUMNS - set(row)}"
        # And the stored hash must be exactly the hash of the rest of the row.
        assert row["content_hash"] == _hash(_hashable(obj._core_row()))


def test_changing_a_derived_column_changes_the_hash():
    """The specific regression: crosses_region is derived, and must be covered."""
    a = _node(node_id="a", region="ap-southeast-1")
    b_same = _node(node_id="b", region="ap-southeast-1")
    b_other = _node(node_id="b", region="ap-southeast-7")
    e1 = make_edge(from_node=a, to_node=b_same, rel="READS_FROM")
    e2 = make_edge(from_node=a, to_node=b_other, rel="READS_FROM")
    assert e1.crosses_region != e2.crosses_region
    assert e1.content_hash != e2.content_hash


def _sample_edge():
    x, y = _node(node_id="x"), _node(node_id="y")
    return make_edge(from_node=x, to_node=y, rel="INVOKES")


def test_content_hash_reacts_to_every_state_field():
    base = _node()
    for change in (
        {"name": "renamed"},
        {"status": "STOPPED"},
        {"native_status": "stopping"},
        {"region": "eu-west-1"},
        {"zone": "eu-west-1a"},
        {"tags": {"env": "prod"}},
        {"props": {"size": 8}},
        {"facets": frozenset({"internet_exposed"})},
        {"layers": frozenset({"security"})},
        {"observed_only": True},
    ):
        assert _node(**change).content_hash != base.content_hash, change


def test_edge_id_is_stable_and_independent_of_mutable_state():
    """A refresh must not churn edge ids, or every sync re-adds every edge."""
    x, y = _node(node_id="x"), _node(node_id="y")
    a = make_edge(from_node=x, to_node=y, rel="INVOKES", native_rel="one")
    b = make_edge(from_node=x, to_node=y, rel="INVOKES", native_rel="other")
    assert a.edge_id == b.edge_id
    assert a.content_hash != b.content_hash


def test_an_edge_touching_a_global_resource_does_not_cross_a_region():
    """A global resource exists in every region, so there is no boundary to cross.

    Comparing "global" to a region name is technically a difference and practically
    noise: on a real org it made 40 of 42 cross-region edges be compute assuming a
    global IAM role — the most ordinary relationship in AWS.
    """
    compute = _node(node_id="c", region="ap-southeast-1")
    role = _node(node_id="r", region=None, kind="PermissionRole")
    assert role.region == GLOBAL_REGION
    for a, b in ((compute, role), (role, compute)):
        assert make_edge(from_node=a, to_node=b, rel="ASSUMES").crosses_region is False


def test_two_genuinely_different_regions_still_cross():
    a = _node(node_id="a", region="ap-southeast-1")
    b = _node(node_id="b", region="ap-southeast-7")
    assert make_edge(from_node=a, to_node=b, rel="READS_FROM").crosses_region is True


def test_two_global_endpoints_do_not_cross():
    a = _node(node_id="a", region=None)
    b = _node(node_id="b", region=None)
    assert make_edge(from_node=a, to_node=b, rel="HAS_POLICY").crosses_region is False


def test_edge_rows_precompute_the_boundary_crossings():
    a = _node(node_id="a", tenant_id="1", region="eu-west-1", provider="aws")
    b = _node(node_id="b", tenant_id="2", region="us-east-1", provider="azure")
    row = make_edge(from_node=a, to_node=b, rel="READS_FROM").as_row()
    assert row["crosses_tenant"] and row["crosses_region"] and row["crosses_provider"]


def _src(run_id: str, at: str = "T") -> SourceRef:
    return SourceRef(
        provider="aws", adapter="a", api="x", run_id=run_id, collected_at=at, scope=None
    )
