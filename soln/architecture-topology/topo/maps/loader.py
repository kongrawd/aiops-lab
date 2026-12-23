"""Load and validate the mapping tables that define the abstraction.

The maps are data, not code, so that adding a cloud or a resource type is a YAML
edit reviewable by someone who knows that cloud - not a Python change. This module
is the only thing that reads them, and it validates them eagerly: a typo'd kind or
an unknown canonical rel fails at load time, not three layers downstream.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import yaml

from topo.model.taxonomy import (
    KIND_PARENTS,
    LAYER_SET,
    RELS,
    SYMMETRIC_RELS,
    UNKNOWN_KIND,
    UNKNOWN_REL,
    ancestry,
)

_HERE = os.path.dirname(os.path.abspath(__file__))

#: Closed set of canonical status values. Anything else in status.yaml is a typo.
CANONICAL_STATUS = frozenset(
    {"RUNNING", "STOPPED", "PENDING", "TERMINATED", "AVAILABLE", "FAILED", "UNKNOWN"}
)


class MapError(ValueError):
    """A mapping table is invalid. Raised at load time, never swallowed."""


@dataclass(frozen=True, slots=True)
class TypeRule:
    kind: str
    facets: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class RelRule:
    rel: str
    flip: bool = False
    inferred: bool = False

    @property
    def symmetric(self) -> bool:
        return self.rel in SYMMETRIC_RELS


@dataclass(frozen=True, slots=True)
class Layering:
    """kind/rel/facet -> layers, as loaded from ``layers.yaml``."""

    kinds: dict[str, frozenset[str]]
    rels: dict[str, frozenset[str]]
    facets: dict[str, frozenset[str]]


@dataclass(frozen=True, slots=True)
class Maps:
    """The loaded, validated abstraction."""

    types: dict[str, dict[str, TypeRule]]
    rels: dict[str, dict[str, RelRule]]
    status: dict[str, dict[str, str]]
    layering: Layering

    # -- type -> kind ------------------------------------------------------
    def kind_for(self, provider: str, native_type: str) -> tuple[str, frozenset[str], bool]:
        """Return ``(kind, facets, mapped)``.

        ``mapped=False`` means we have no rule: the caller records it in coverage
        and the node still lands in the graph as ``Unknown``. Refusing to emit it
        would hide a blind spot; guessing a kind would invent one.
        """
        rule = self.types.get(provider, {}).get(native_type)
        if rule is None:
            return UNKNOWN_KIND, frozenset(), False
        return rule.kind, rule.facets, True

    # -- native rel -> canonical rel --------------------------------------
    def rel_for(self, provider: str, native_rel: str) -> tuple[RelRule, bool]:
        """Return ``(rule, mapped)``. Unmapped relationships still produce an edge
        (as RELATED_TO) because the *existence* of a dependency is the valuable
        part; only its label is uncertain."""
        rule = self.rels.get(provider, {}).get(native_rel)
        if rule is None:
            return RelRule(rel=UNKNOWN_REL, inferred=True), False
        return rule, True

    # -- native status -> canonical status --------------------------------
    def status_for(self, kind: str, native_status: str | None) -> tuple[str | None, bool]:
        """Resolve a raw status through the kind's ancestry, then the ``*`` table.

        Returns ``(canonical_or_None, mapped)``. An unmapped status yields None -
        never a fabricated value - and is counted.
        """
        if not native_status:
            return None, True  # absence of status is not a mapping failure
        for k in (*ancestry(kind), "*"):
            table = self.status.get(k)
            if table and native_status in table:
                return table[native_status], True
        return None, False

    # -- kind/rel -> layers ------------------------------------------------

    def layers_for_kind(self, kind: str, facets: frozenset[str] = frozenset()) -> frozenset[str]:
        """Layers a node of ``kind`` is a primary citizen of.

        Resolved through the kind's ancestry, so a kind with no explicit entry
        inherits its parent's layers rather than falling out of every view - the
        failure mode that would make a new resource type invisible. ``Resource`` is
        the backstop and is in ``architecture``, so the result is never empty.

        Facets ADD layers: an ``internet_exposed`` load balancer is a security
        concern as well as a network one.
        """
        out: frozenset[str] = frozenset()
        for k in ancestry(kind):
            found = self.layering.kinds.get(k)
            if found:
                out = found
                break
        for facet in facets:
            out |= self.layering.facets.get(facet, frozenset())
        return out or frozenset({"architecture"})

    def layers_for_rel(self, rel: str) -> frozenset[str]:
        """Layers in which ``rel`` is a meaningful relationship.

        An unlisted rel is a taxonomy bug rather than user input (RELS is a closed
        set validated at load time), so the empty fallback exists only to keep a
        half-finished taxonomy edit from crashing a scan.
        """
        return self.layering.rels.get(rel) or frozenset({"architecture"})


def _load_yaml(name: str) -> dict[str, Any]:
    path = os.path.join(_HERE, name)
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise MapError(f"{name}: expected a mapping at top level")
    return data


def _parse_types(raw: dict[str, Any]) -> dict[str, dict[str, TypeRule]]:
    out: dict[str, dict[str, TypeRule]] = {}
    for provider, block in raw.items():
        if not isinstance(block, dict):
            raise MapError(f"types.yaml: provider '{provider}' must map type -> rule")
        rules: dict[str, TypeRule] = {}
        for native_type, rule in block.items():
            if not isinstance(rule, dict) or "kind" not in rule:
                raise MapError(f"types.yaml: {provider}/{native_type} needs a 'kind'")
            kind = rule["kind"]
            if kind not in KIND_PARENTS:
                raise MapError(
                    f"types.yaml: {provider}/{native_type} -> unknown kind '{kind}'. "
                    f"Add it to taxonomy.KIND_PARENTS or fix the typo."
                )
            rules[native_type] = TypeRule(kind=kind, facets=frozenset(rule.get("facets") or ()))
        out[provider] = rules
    return out


def _parse_rels(raw: dict[str, Any]) -> dict[str, dict[str, RelRule]]:
    out: dict[str, dict[str, RelRule]] = {}
    for provider, block in raw.items():
        if not isinstance(block, dict):
            raise MapError(f"rels.yaml: provider '{provider}' must map name -> rule")
        rules: dict[str, RelRule] = {}
        for native_rel, rule in block.items():
            if not isinstance(rule, dict) or "rel" not in rule:
                raise MapError(f"rels.yaml: {provider}/{native_rel} needs a 'rel'")
            rel = rule["rel"]
            if rel not in RELS:
                raise MapError(
                    f"rels.yaml: {provider}/{native_rel} -> unknown rel '{rel}'. "
                    f"Add it to taxonomy.RELS or fix the typo."
                )
            rules[str(native_rel)] = RelRule(
                rel=rel, flip=bool(rule.get("flip")), inferred=bool(rule.get("inferred"))
            )
        out[provider] = rules
    return out


def _parse_status(raw: dict[str, Any]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for kind, block in raw.items():
        if kind != "*" and kind not in KIND_PARENTS:
            raise MapError(f"status.yaml: unknown kind '{kind}'")
        if not isinstance(block, dict):
            raise MapError(f"status.yaml: '{kind}' must map raw -> canonical")
        for native, canonical in block.items():
            if canonical not in CANONICAL_STATUS:
                raise MapError(
                    f"status.yaml: {kind}/{native} -> '{canonical}' is not a canonical "
                    f"status. Allowed: {sorted(CANONICAL_STATUS)}"
                )
        out[kind] = {str(k): str(v) for k, v in block.items()}
    return out


def _parse_layers(raw: dict[str, Any]) -> Layering:
    """Validate ``layers.yaml`` against the closed layer set and the taxonomy.

    Every rel in :data:`RELS` must be assigned, because a relationship in no layer is
    an edge that silently vanishes from every view - the exact class of bug this
    eager check exists to prevent. Kinds are allowed to be absent (they inherit
    through ancestry), rels are not.
    """

    def block(name: str, keys_must_be: frozenset[str] | None) -> dict[str, frozenset[str]]:
        section = raw.get(name) or {}
        if not isinstance(section, dict):
            raise MapError(f"layers.yaml: '{name}' must be a mapping")
        out: dict[str, frozenset[str]] = {}
        for key, layers in section.items():
            if not isinstance(layers, list) or not layers:
                raise MapError(f"layers.yaml: {name}/{key} must be a non-empty list of layers")
            unknown = set(layers) - LAYER_SET
            if unknown:
                raise MapError(
                    f"layers.yaml: {name}/{key} -> unknown layer(s) {sorted(unknown)}. "
                    f"Allowed: {list(LAYER_SET)}"
                )
            if keys_must_be is not None and key not in keys_must_be:
                raise MapError(f"layers.yaml: {name}/{key} is not a known {name[:-1]}")
            out[str(key)] = frozenset(layers)
        return out

    kinds = block("kinds", frozenset(KIND_PARENTS))
    rels = block("rels", RELS)
    facets = block("facets", None)

    missing = RELS - set(rels)
    if missing:
        raise MapError(
            f"layers.yaml: rels {sorted(missing)} have no layer. An edge in no layer is "
            f"invisible in every view - assign it explicitly."
        )
    if "Resource" not in kinds:
        raise MapError("layers.yaml: kinds must define 'Resource' as the ancestry backstop")
    return Layering(kinds=kinds, rels=rels, facets=facets)


@lru_cache(maxsize=1)
def load_maps() -> Maps:
    """Load, validate and cache the mapping tables."""
    return Maps(
        types=_parse_types(_load_yaml("types.yaml")),
        rels=_parse_rels(_load_yaml("rels.yaml")),
        status=_parse_status(_load_yaml("status.yaml")),
        layering=_parse_layers(_load_yaml("layers.yaml")),
    )
