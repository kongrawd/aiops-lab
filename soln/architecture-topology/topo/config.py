"""The workspace: ``.topo/`` — config, store, raw provenance, exports, and a lock.

Local-first means the workspace is the product. Everything a run produces lives under
one directory you can delete, copy, or commit, and `topo` finds it by walking up from
the working directory the way git does — so the CLI works from anywhere inside a
project rather than only from its root.

    .topo/
      config.yaml   what to scan, where to push
      state.db      the graph (see topo.store)
      raw/          immutable per-scope JSONL: the provenance a rebuild replays
      exports/      generated artifacts, safe to delete

The lock matters more than it looks. Two concurrent `topo sync` runs against one
SQLite file would interleave their upserts and then each sweep rows the other had
just written, quietly deleting live resources. A single-writer lock is the cheapest
correct answer.
"""

from __future__ import annotations

import datetime as dt
import errno
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any

import yaml

DIRNAME = ".topo"
CONFIG_NAME = "config.yaml"

#: Empty ``url`` means local-only. The token is read from an env var rather than
#: stored in the file, so a workspace can be shared without leaking a credential.
DEFAULT_SINK: dict[str, Any] = {"kind": "http", "url": "", "token_env": "TOPO_SINK_TOKEN"}


@dataclass(slots=True)
class Config:
    """Workspace configuration. Every field has a working default.

    Defaults describe the zero-credential path (the fixture provider), so
    ``topo init`` in an empty directory produces a real graph before any cloud
    access is arranged.
    """

    provider: str = "fixture"
    #: Per-provider adapter options, passed through to the adapter constructor.
    #: Kept as an open dict so an adapter can gain an option without a schema change
    #: here — the adapter validates its own inputs.
    options: dict[str, Any] = field(default_factory=dict)
    grouping: str = "tag"
    grouping_keys: str | None = None
    #: Central graph sink. ``url`` empty means local-only, which is the default:
    #: pushing an estate inventory somewhere must be opted into, never inferred.
    sink: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_SINK))

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "options": self.options,
            "grouping": self.grouping,
            "grouping_keys": self.grouping_keys,
            "sink": self.sink,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> Config:
        base = Config()
        return replace(
            base,
            provider=d.get("provider") or base.provider,
            options=dict(d.get("options") or {}),
            grouping=d.get("grouping") or base.grouping,
            grouping_keys=d.get("grouping_keys"),
            sink={**base.sink, **(d.get("sink") or {})},
        )


@dataclass(frozen=True, slots=True)
class Workspace:
    """Paths inside one ``.topo/`` directory."""

    root: str  # the .topo directory itself

    @property
    def config_path(self) -> str:
        return os.path.join(self.root, CONFIG_NAME)

    @property
    def db_path(self) -> str:
        return os.path.join(self.root, "state.db")

    @property
    def raw_dir(self) -> str:
        return os.path.join(self.root, "raw")

    @property
    def export_dir(self) -> str:
        return os.path.join(self.root, "exports")

    @property
    def lock_path(self) -> str:
        return os.path.join(self.root, "lock")

    def load(self) -> Config:
        if not os.path.exists(self.config_path):
            return Config()
        with open(self.config_path, encoding="utf-8") as fh:
            return Config.from_dict(yaml.safe_load(fh) or {})

    def save(self, cfg: Config) -> None:
        os.makedirs(self.root, exist_ok=True)
        _atomic_write(
            self.config_path,
            yaml.safe_dump(cfg.as_dict(), sort_keys=False, default_flow_style=False),
        )

    def ensure(self) -> Workspace:
        for d in (self.root, self.raw_dir, self.export_dir):
            os.makedirs(d, exist_ok=True)
        # `.topo/` holds account ids, ARNs and full resource payloads. Anyone running
        # this inside a repo would otherwise commit an inventory of their estate on
        # the next `git add -A`, so the workspace excludes itself.
        gi = os.path.join(self.root, ".gitignore")
        if not os.path.exists(gi):
            _atomic_write(gi, "# a full inventory of your estate: never commit it\n*\n")
        return self


def find(start: str | None = None) -> Workspace | None:
    """Nearest ``.topo/`` at or above ``start``. None when there is no workspace."""
    cur = os.path.abspath(start or os.getcwd())
    while True:
        candidate = os.path.join(cur, DIRNAME)
        if os.path.isdir(candidate):
            return Workspace(root=candidate)
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def require(start: str | None = None) -> Workspace:
    ws = find(start)
    if ws is None:
        raise SystemExit("no .topo workspace here — run `topo init` first")
    return ws


def create(at: str | None = None) -> Workspace:
    return Workspace(root=os.path.join(os.path.abspath(at or os.getcwd()), DIRNAME)).ensure()


@contextmanager
def single_writer(ws: Workspace):
    """Exclusive workspace lock for the duration of a write.

    ``O_EXCL`` create is the lock: atomic on every platform we target, and it needs
    no dependency. A stale lock from a killed process is reported with the PID and
    the command to clear it rather than being silently stolen — stealing it is how
    two writers end up sweeping each other's rows.
    """
    os.makedirs(ws.root, exist_ok=True)
    try:
        fd = os.open(ws.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except OSError as e:
        if e.errno != errno.EEXIST:
            raise
        holder = "unknown"
        try:
            with open(ws.lock_path, encoding="utf-8") as fh:
                holder = json.load(fh).get("pid", "unknown")
        except (OSError, ValueError):
            pass
        raise SystemExit(
            f"workspace is locked by pid {holder}. If that process is gone, "
            f"remove {ws.lock_path} and retry."
        ) from e

    try:
        with os.fdopen(fd, "w") as fh:
            json.dump({"pid": os.getpid(), "since": utc_now()}, fh)
        yield
    finally:
        try:
            os.unlink(ws.lock_path)
        except OSError:
            pass


def utc_now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _atomic_write(path: str, text: str) -> None:
    """Write via a temp file and rename, so an interrupted write cannot truncate.

    A half-written ``config.yaml`` is a workspace that no longer loads; rename is
    atomic on POSIX and on Windows via ``os.replace``.
    """
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)
