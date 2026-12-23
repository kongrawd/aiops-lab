"""JSON Lines read/write, in one place.

Every stage persists intermediate state as JSONL: it streams, it diffs readably in
review, and DuckDB/Athena can read it directly without a schema. This module is the
single implementation so the argument order cannot drift between call sites - it
previously existed three times with two different signatures, which is exactly the
kind of defect a shared helper prevents.
"""

from __future__ import annotations

import json
import os
from typing import Any

Row = dict[str, Any]


def write(path: str, rows: list[Row]) -> None:
    """Write ``rows`` as JSONL, creating parent directories as needed.

    Keys are sorted so re-running an unchanged pipeline produces byte-identical
    files - which is what makes the output reviewable in a diff.
    """
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, default=str, sort_keys=True) + "\n")


def read(path: str) -> list[Row]:
    """Read JSONL. A missing file yields no rows.

    Absence is a normal state, not an error: an adapter legitimately produces no
    edges for a scope, and failing there would turn an empty account into a crash.
    """
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]
