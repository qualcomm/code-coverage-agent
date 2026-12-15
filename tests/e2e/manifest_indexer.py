# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""CodeGraph stand-in that writes a checked-in manifest into a real SQLite db."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from codecoverage_agent.artifacts import sha256_file
from codecoverage_agent.intake import IndexResult
from codecoverage_agent.serialization import utc_now
from codecoverage_agent.snapshots import source_manifest

MANIFEST_NAME = "codegraph-manifest.json"
NODE_COLUMNS = (
    "id",
    "kind",
    "name",
    "qualified_name",
    "file_path",
    "language",
    "start_line",
    "end_line",
    "signature",
    "is_exported",
)
EDGE_COLUMNS = ("source", "target", "kind", "line", "provenance")


def load_manifest(project_root: Path) -> dict:
    return json.loads((project_root / MANIFEST_NAME).read_text(encoding="utf-8"))


def manifest_drift(project_root: Path, manifest: dict | None = None) -> list[str]:
    """Return every manifest fact that no longer matches the fixture sources."""
    manifest = manifest or load_manifest(project_root)
    problems: list[str] = []
    ids = set()
    nodes = {node["id"]: node for node in manifest["nodes"]}
    for node in manifest["nodes"]:
        ids.add(node["id"])
        path = project_root / node["file_path"]
        if not path.is_file():
            problems.append(f"{node['id']}: missing file {node['file_path']}")
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        start, end = node["start_line"], node["end_line"]
        if not 1 <= start <= end <= len(lines):
            problems.append(f"{node['id']}: span {start}-{end} outside {len(lines)} lines")
            continue
        if not re.search(rf"\b{re.escape(node['name'])}\b", lines[start - 1]):
            problems.append(f"{node['id']}: {node['name']!r} not on line {start}")
        if node.get("signature") and node["signature"] not in lines[start - 1]:
            problems.append(f"{node['id']}: signature not on line {start}")
        # Python bodies end by indentation; a body-less declaration (a Java
        # ``native`` method, a Rust ``extern`` fn) ends with ``;``.
        last = lines[end - 1].rstrip()
        if node.get("language") != "python" and "}" not in last and not last.endswith(";"):
            problems.append(f"{node['id']}: line {end} does not close the body")
    for edge in manifest["edges"]:
        for end_name in ("source", "target"):
            if edge[end_name] not in ids:
                problems.append(f"edge {edge}: unknown {end_name}")
        source, target = nodes.get(edge["source"]), nodes.get(edge["target"])
        if source is None or target is None or edge.get("line") is None:
            continue
        if not source["start_line"] <= edge["line"] <= source["end_line"]:
            problems.append(f"edge {edge}: line outside {source['id']}")
            continue
        lines = (project_root / source["file_path"]).read_text(encoding="utf-8").splitlines()
        if target["name"] not in lines[edge["line"] - 1]:
            problems.append(f"edge {edge}: {target['name']!r} not called on line {edge['line']}")
    return problems


class ManifestCodeGraphIndexer:
    """Implements the indexer protocol from ``codegraph-manifest.json``."""

    def __init__(self) -> None:
        self.calls = 0

    def index(self, project_root: Path, *, progress=None) -> IndexResult:
        self.calls += 1
        project_root = Path(project_root)
        manifest = load_manifest(project_root)
        drift = manifest_drift(project_root, manifest)
        if drift:
            raise RuntimeError("Manifest drifted from fixture sources: " + "; ".join(drift))
        if progress:
            progress("Writing manifest graph")
        graph_dir = project_root / ".codegraph"
        graph_dir.mkdir(exist_ok=True)
        db_path = graph_dir / "codegraph.db"
        if db_path.exists():
            db_path.unlink()
        connection = sqlite3.connect(db_path)
        try:
            connection.executescript(
                """
                CREATE TABLE nodes (
                    id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT,
                    file_path TEXT, language TEXT, start_line INTEGER, end_line INTEGER,
                    signature TEXT, is_exported INTEGER
                );
                CREATE TABLE edges (
                    source TEXT, target TEXT, kind TEXT, line INTEGER, provenance TEXT
                );
                """
            )
            connection.executemany(
                f"INSERT INTO nodes VALUES ({', '.join('?' for _ in NODE_COLUMNS)})",
                [tuple(node.get(column) for column in NODE_COLUMNS) for node in manifest["nodes"]],
            )
            connection.executemany(
                f"INSERT INTO edges VALUES ({', '.join('?' for _ in EDGE_COLUMNS)})",
                [tuple(edge.get(column) for column in EDGE_COLUMNS) for edge in manifest["edges"]],
            )
            connection.commit()
        finally:
            connection.close()
        return IndexResult(
            db_path=str(db_path),
            db_hash=sha256_file(db_path),
            indexed_at=utc_now(),
            source_commit=None,
            source_files=source_manifest(project_root),
        )
