"""Architectural constraints, enforced mechanically.

The "adding a cloud is cheap" and "lightweight by default" claims are only true while
these hold, and both are the kind of thing that erodes one convenient import at a time.
"""

from __future__ import annotations

import ast
import os
import pathlib
import re
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
PKG = ROOT / "topo"

#: Layer -> the topo modules it is allowed to import. Dependencies point ONE way.
ALLOWED: dict[str, set[str]] = {
    # Layer 0: the model knows nothing about anything.
    "topo/model": {"topo.model"},
    # Layer 1: adapters see the model and the collector contract. NOT the maps: an
    # adapter that classifies is an adapter that has taken Layer 2's job.
    "topo/providers": {"topo.model", "topo.providers"},
    # Layer 2: the abstraction. Reads the model, never a provider.
    "topo/maps": {"topo.model", "topo.maps"},
    "topo/canonicalize.py": {"topo.model", "topo.maps"},
    # Layer 3: graph assembly.
    "topo/graph.py": {"topo.model", "topo.canonicalize"},
    "topo/workload.py": {"topo.model", "topo.graph", "topo.maps"},
    # Layer 4: persistence and transport.
    "topo/store.py": {"topo.model"},
    "topo/sink.py": set(),
    "topo/config.py": set(),
    # Layer 5: presentation. Pure with respect to the store. It may read the MODEL
    # (downward, the allowed direction) — traversal has to know which kinds are
    # containers, and duplicating that set here is how the two definitions drift apart.
    "topo/view.py": {"topo.model"},
    "topo/queries": set(),
}

#: Modules that must not appear at import time anywhere except their own adapter.
#: Keeping them lazy is what makes `pip install topo` work with no compiled dependency.
OPTIONAL_DEPS = {
    "boto3": "topo/providers/aws_config.py",
    "botocore": "topo/providers/aws_config.py",
    "duckdb": "topo/export.py",
}


def _module_imports(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text())
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
    return found


def _topo_files() -> list[pathlib.Path]:
    return sorted(p for p in PKG.rglob("*.py") if "__pycache__" not in str(p))


@pytest.mark.parametrize("scope", sorted(ALLOWED))
def test_layer_dependencies_point_one_way(scope):
    target = PKG.parent / scope
    files = [target] if target.is_file() else _files_under(target)
    assert files, f"{scope} has no python files — did a module move?"

    allowed = ALLOWED[scope]
    for path in files:
        for imported in _module_imports(path):
            if not imported.startswith("topo"):
                continue
            root = ".".join(imported.split(".")[:2])
            if root == "topo":  # `import topo` alone carries no coupling
                continue
            assert any(root == a or imported.startswith(a + ".") for a in allowed), (
                f"{path.relative_to(ROOT)} imports {imported}, which inverts the layer "
                f"direction. Allowed here: {sorted(allowed) or 'nothing under topo'}"
            )


def _files_under(d: pathlib.Path) -> list[pathlib.Path]:
    return sorted(p for p in d.rglob("*.py") if "__pycache__" not in str(p))


@pytest.mark.parametrize("dep,owner", sorted(OPTIONAL_DEPS.items()))
def test_optional_dependencies_are_imported_lazily(dep, owner):
    """A default install has neither boto3 nor duckdb. Importing either at module
    scope outside its owner turns an optional extra into a hard requirement."""
    for path in _topo_files():
        rel = str(path.relative_to(ROOT.parent / ROOT.name))
        if rel == owner:
            continue
        assert dep not in _module_imports(path), f"{rel} imports {dep} at module scope"


def test_the_optional_dependency_is_lazy_even_inside_its_owner():
    """`import boto3` must be inside a function, so `topo --help` works without it."""
    for dep, owner in OPTIONAL_DEPS.items():
        tree = ast.parse((ROOT / owner).read_text())
        top_level = {
            a.name
            for node in tree.body
            if isinstance(node, ast.Import)
            for a in node.names
        }
        assert dep not in top_level, f"{owner} imports {dep} at module scope"


def test_the_cli_runs_with_no_optional_dependency_installed():
    """The strongest form of the claim: a subprocess that cannot import them at all."""
    stub = ROOT / "tests" / "_no_optional_deps"
    stub.mkdir(exist_ok=True)
    for dep in OPTIONAL_DEPS:
        (stub / f"{dep}.py").write_text("raise ImportError('blocked by test')\n")

    env = {**os.environ, "PYTHONPATH": f"{stub}{os.pathsep}{ROOT}"}
    out = subprocess.run(
        [sys.executable, "-m", "topo.cli", "--help"],
        capture_output=True, text=True, env=env, cwd=ROOT,
    )
    assert out.returncode == 0, out.stderr
    assert "topo" in out.stdout


def test_pure_modules_do_no_io():
    """Layer 0 and the renderer take values and return values. Nothing else."""
    forbidden = {"open", "urllib", "urllib.request", "sqlite3", "socket", "subprocess"}
    for rel in ("topo/model", "topo/view.py"):
        target = PKG.parent / rel
        for path in [target] if target.is_file() else _files_under(target):
            leaked = _module_imports(path) & forbidden
            assert not leaked, f"{path.name} imports {leaked}; it is documented as pure"


def test_the_sql_container_list_matches_the_taxonomy():
    """SQL cannot import Python, so the one duplicated definition gets a guard.

    `blast_radius` and `workload_exposure` inline the container kinds to stop the
    recursion transiting them. If the taxonomy gains a container and the SQL does not,
    those queries silently go back to reporting a VPC's inventory as a blast radius.
    """
    from topo.model.taxonomy import CONTAINER_KINDS
    from topo.queries import QUERIES

    expected = {f"'{k}'" for k in CONTAINER_KINDS}
    for name in ("blast_radius", "workload_exposure"):
        sql = QUERIES[name]
        assert "cur.kind NOT IN" in sql, f"{name} no longer guards hub transit"
        listed = set(re.findall(r"'([A-Za-z]+)'", sql.split("cur.kind NOT IN")[1]))
        assert {f"'{k}'" for k in listed} == expected, (
            f"{name}'s container list has drifted from taxonomy.CONTAINER_KINDS: "
            f"sql={sorted(listed)} taxonomy={sorted(CONTAINER_KINDS)}"
        )


def test_the_core_declares_no_heavy_dependency():
    """Lightweight is a promise in pyproject.toml, so assert on the file."""
    text = (ROOT / "pyproject.toml").read_text()
    core = text.split("[project.optional-dependencies]")[0]
    for heavy in ("boto3", "duckdb", "pandas", "pyarrow", "networkx", "neo4j"):
        assert heavy not in core, f"{heavy} leaked into the core dependencies"
