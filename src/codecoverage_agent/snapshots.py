# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Content-addressed graph artifacts and source input integrity for A and B."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Mapping, Sequence

from .artifacts import sha256_file
from .codegraph import connect_codegraph, graph_columns

if TYPE_CHECKING:
    from .intake.bridges import BridgeEdge

CPP_SOURCE_SUFFIXES = frozenset(
    {
        ".c",
        ".cc",
        ".cpp",
        ".cxx",
        ".c++",
        ".h",
        ".hh",
        ".hpp",
        ".hxx",
        ".inc",
        ".inl",
        ".ipp",
        ".tpp",
    }
)
# Languages a test path can pass through on its way to C/C++. They are
# fingerprinted so that editing a JNI, Rust or Python file makes a plan stale.
BRIDGE_SOURCE_SUFFIXES = frozenset({".java", ".rs", ".py"})
SOURCE_SUFFIXES = CPP_SOURCE_SUFFIXES | BRIDGE_SOURCE_SUFFIXES
IGNORED_DIRECTORIES = frozenset({".git", ".codegraph", ".venv", "__pycache__"})


HASH_WORKERS = min(32, (os.cpu_count() or 1) + 4)


def source_files(root: Path) -> list[tuple[str, Path]]:
    """List source inputs below ``root`` in a stable top-down, name-sorted order.

    Paths are resolved once per directory; only file symlinks are resolved one by
    one. Directory symlinks are refused rather than silently omitted.
    """
    root = root.resolve(strict=True)
    found: list[tuple[str, Path]] = []
    pending = [(root, "")]
    while pending:
        directory, prefix = pending.pop()
        files: list[tuple[str, bool]] = []
        dirs: list[tuple[str, bool]] = []
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    is_dir = entry.is_dir()
                except OSError:
                    is_dir = False
                if is_dir:
                    if entry.name not in IGNORED_DIRECTORIES:
                        dirs.append((entry.name, entry.is_symlink()))
                elif os.path.splitext(entry.name)[1].lower() in SOURCE_SUFFIXES:
                    files.append((entry.name, entry.is_symlink()))
        files.sort()
        dirs.sort()
        inside = directory == root or directory.resolve().is_relative_to(root)
        for name, linked in files:
            path = directory / name
            relative = prefix + name
            if not inside or (linked and not path.resolve().is_relative_to(root)):
                raise ValueError(f"Source input escapes Build Root: {Path(relative)}")
            found.append((relative, path))
        for name, linked in dirs:
            if linked:
                raise ValueError(f"Source directory symlink is unsupported: {Path(prefix + name)}")
        pending.extend((directory / name, f"{prefix}{name}/") for name, _ in reversed(dirs))
    return found


def source_manifest(root: Path, *, progress: Callable[[str], None] | None = None) -> dict[str, str]:
    """Fingerprint source inputs, including new/untracked files, without copying Builds."""
    if progress:
        progress("Checking source files: 0 files")
    files = source_files(root)
    result: dict[str, str] = {}
    # Opening and hashing files releases the GIL, so threads overlap the per-file I/O.
    executor = ThreadPoolExecutor(max_workers=HASH_WORKERS)
    try:
        digests = executor.map(sha256_file, (path for _, path in files))
        for (relative, _), digest in zip(files, digests):
            result[relative] = digest
            if progress:
                progress(f"Checking source files: {len(result)} files")
    finally:
        executor.shutdown(cancel_futures=True)
    return result


def verify_sources(
    root: Path, expected: Mapping[str, str], *, progress: Callable[[str], None] | None = None
) -> None:
    current = source_manifest(root, progress=progress)
    changed = sorted(
        name for name in current.keys() | expected.keys() if current.get(name) != expected.get(name)
    )
    if changed:
        raise ValueError("Source inputs changed; start a new Intake: " + ", ".join(changed[:10]))


# Columns CodeGraph rewrites on every index without changing the graph itself.
VOLATILE_NODE_COLUMNS = frozenset({"updated_at"})


def _copy_call_graph(database: Path, temporary: Path, bridges: Sequence[BridgeEdge] = ()) -> None:
    """Keep only what A and B read: every node and the ``calls`` edges.

    Cross-language links follow CodeGraph's own edges. Rows are copied in a fixed
    order without indexes, so an unchanged graph yields the same bytes and
    therefore the same content-addressed snapshot.
    """
    with closing(connect_codegraph(database)) as source:
        node_columns, edge_columns = graph_columns(source)
    destination = sqlite3.connect(temporary)
    try:
        destination.execute("ATTACH DATABASE ? AS graph", (str(database),))
        nodes = ", ".join(
            _identifier(column) for column in node_columns if column not in VOLATILE_NODE_COLUMNS
        )
        edges = ", ".join(
            ([] if "id" in edge_columns else ["rowid AS id"])
            + [_identifier(column) for column in edge_columns]
        )
        edge_order = "id" if "id" in edge_columns else "rowid"
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        destination.execute(f"CREATE TABLE nodes AS SELECT {nodes} FROM graph.nodes ORDER BY id")
        destination.execute(
            f"CREATE TABLE edges AS SELECT {edges} FROM graph.edges "
            f"WHERE kind = 'calls' ORDER BY {edge_order}"
        )
        if bridges:
            for column in ("line", "provenance", "metadata"):
                if column not in edge_columns:
                    # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
                    destination.execute(f'ALTER TABLE edges ADD COLUMN "{column}"')
            destination.executemany(
                "INSERT INTO edges(id, source, target, kind, line, provenance, metadata) "
                "VALUES (?, ?, ?, 'calls', ?, ?, ?)",
                [
                    (
                        edge.edge_id,
                        edge.source,
                        edge.target,
                        edge.line,
                        edge.provenance,
                        edge.metadata,
                    )
                    for edge in sorted(bridges)
                ],
            )
        destination.commit()
        destination.execute("DETACH DATABASE graph")
    finally:
        destination.close()


def _identifier(name: str) -> str:
    """Quote a column name read from the CodeGraph database for use in SQL."""
    return '"' + name.replace('"', '""') + '"'


def freeze_graph(
    database: Path,
    data_dir: Path,
    root: Path,
    sources: Mapping[str, str],
    bridges: Sequence[BridgeEdge] = (),
) -> tuple[str, Path, str]:
    """Copy the call graph into a snapshot, atomically publish it, and return its identity."""
    directory = data_dir / "snapshots"
    directory.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix="graph-", suffix=".tmp", dir=directory)
    os.close(descriptor)
    temporary = Path(name)
    try:
        temporary.unlink()
        _copy_call_graph(database, temporary, bridges)
        graph_hash = sha256_file(temporary)
        identity = json.dumps(
            {"buildRoot": str(root.resolve()), "files": dict(sources), "graphHash": graph_hash},
            sort_keys=True,
            separators=(",", ":"),
        )
        snapshot_id = "snapshot-" + hashlib.sha256(identity.encode()).hexdigest()
        final = directory / f"{snapshot_id}.db"
        if final.exists():
            if sha256_file(final) != graph_hash:
                raise ValueError("An immutable graph snapshot was modified")
        else:
            os.replace(temporary, final)
        return snapshot_id, final, graph_hash
    finally:
        temporary.unlink(missing_ok=True)
