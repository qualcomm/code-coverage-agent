# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

# CodeGraph names C and C++ ``c`` and ``cpp``; graphs without a language are C/C++ only.
C_FAMILY_LANGUAGES = frozenset({"c", "cpp"})
# Cross-language links added to snapshots. Probable links are never walked.
BRIDGE_PROVENANCE_PREFIX = "bridge/"
PROBABLE_BRIDGE_PROVENANCE_PREFIX = "bridge-probable/"


def is_c_family(language: str | None) -> bool:
    return not language or language.lower() in C_FAMILY_LANGUAGES


def is_probable_bridge(provenance: str | None) -> bool:
    return bool(provenance) and provenance.startswith(PROBABLE_BRIDGE_PROVENANCE_PREFIX)


def is_bridge(provenance: str | None) -> bool:
    return bool(provenance) and (
        provenance.startswith(BRIDGE_PROVENANCE_PREFIX) or is_probable_bridge(provenance)
    )


def normalize_relative_path(value: str | None) -> str:
    return (value or "").replace("\\", "/").removeprefix("./").rstrip("/")


def is_under_paths(file_path: str | None, paths: tuple[str, ...]) -> bool:
    """Case-insensitive containment; an empty or ``.`` path is the whole build root."""
    key = normalize_relative_path(file_path).casefold()
    return any(
        root in {"", "."} or key == root or key.startswith(f"{root}/")
        for root in (normalize_relative_path(path).casefold() for path in paths)
    )


@dataclass(frozen=True, slots=True)
class GraphNode:
    id: str
    kind: str
    name: str
    qualified_name: str | None
    file_path: str
    language: str | None
    start_line: int | None
    end_line: int | None
    start_column: int | None
    end_column: int | None
    signature: str | None
    origin: str = "codegraph"

    @property
    def label(self) -> str:
        return self.qualified_name or self.name or self.id


@dataclass(frozen=True, slots=True)
class GraphEdge:
    id: str
    source: str
    target: str
    kind: str
    line: int | None = None
    column: int | None = None
    provenance: str | None = None
    metadata: dict[str, Any] | None = None
    origin: str = "codegraph"
    phase: str | None = None
    build_activity: str = "active_or_not_build_conditioned"


@dataclass(slots=True)
class CodeGraphSnapshot:
    nodes: list[GraphNode]
    edges: list[GraphEdge]


def _metadata(value: str | None) -> dict[str, Any] | None:
    if not value:
        return None
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except json.JSONDecodeError:
        return {"raw": value}


def connect_codegraph(db_path: Path) -> sqlite3.Connection:
    """Open a validated graph read-only, including Windows UNC paths."""
    if not db_path.is_file():
        raise FileNotFoundError(f"CodeGraph database not found: {db_path}")
    # SQLite URI parsing treats the server component of a Windows UNC path as
    # an unsupported URI authority. Open the already-validated path directly
    # and enforce read-only behavior at the connection level instead.
    connection = sqlite3.connect(str(db_path))
    connection.execute("PRAGMA query_only = ON")
    connection.row_factory = sqlite3.Row
    return connection


def read_node_rows(
    db_path: str | Path, node_ids: Iterable[str] | None = None
) -> list[dict[str, Any]]:
    """Read every node, or only ``node_ids`` when given."""
    connection = connect_codegraph(Path(db_path))
    try:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(nodes)")}
        if not {"id", "kind", "name"}.issubset(columns):
            raise ValueError("CodeGraph nodes require id, kind and name")
        if node_ids is None:
            return [dict(row) for row in connection.execute("SELECT * FROM nodes")]
        wanted = sorted(set(node_ids))
        rows: list[dict[str, Any]] = []
        # Stay below SQLite's bound-parameter limit on older builds.
        for start in range(0, len(wanted), 500):
            batch = wanted[start : start + 500]
            placeholders = ", ".join("?" * len(batch))
            rows.extend(
                dict(row)
                # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
                for row in connection.execute(
                    f"SELECT * FROM nodes WHERE CAST(id AS TEXT) IN ({placeholders})", batch
                )
            )
        return rows
    finally:
        connection.close()


def read_call_edges(db_path: str | Path) -> list[tuple[str, str]]:
    """Return ``(source, target)`` for every ``calls`` edge, without edge details.

    Probable cross-language links are left out: they are flagged, never followed.
    """
    connection = connect_codegraph(Path(db_path))
    try:
        _, edge_columns = graph_columns(connection)
        unconfirmed = (
            f" AND (provenance IS NULL OR provenance NOT LIKE "
            f"'{PROBABLE_BRIDGE_PROVENANCE_PREFIX}%')"
            if "provenance" in edge_columns
            else ""
        )
        return [
            (str(source), str(target))
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            for source, target in connection.execute(
                f"SELECT source, target FROM edges WHERE kind = 'calls'{unconfirmed}"
            )
        ]
    finally:
        connection.close()


def graph_columns(connection: sqlite3.Connection) -> tuple[list[str], list[str]]:
    """Return node and edge column names, rejecting graphs that lack required columns."""
    node_columns = [row[1] for row in connection.execute("PRAGMA table_info(nodes)")]
    edge_columns = [row[1] for row in connection.execute("PRAGMA table_info(edges)")]
    required_node_columns = {"id", "kind", "name"}
    required_edge_columns = {"source", "target", "kind"}
    if not required_node_columns.issubset(node_columns):
        raise ValueError(
            "CodeGraph nodes table is missing required columns: "
            + ", ".join(sorted(required_node_columns - set(node_columns)))
        )
    if not required_edge_columns.issubset(edge_columns):
        raise ValueError(
            "CodeGraph edges table is missing required columns: "
            + ", ".join(sorted(required_edge_columns - set(edge_columns)))
        )
    return node_columns, edge_columns


def load_codegraph(db_path: Path) -> CodeGraphSnapshot:
    connection = connect_codegraph(db_path)
    try:
        node_list, edge_list = graph_columns(connection)
        node_columns, edge_columns = set(node_list), set(edge_list)

        def optional(columns: set[str], name: str) -> str:
            return name if name in columns else f"NULL AS {name}"

        node_projection = ", ".join(
            [
                "id",
                "kind",
                "name",
                optional(node_columns, "qualified_name"),
                optional(node_columns, "file_path"),
                optional(node_columns, "language"),
                optional(node_columns, "start_line"),
                optional(node_columns, "end_line"),
                optional(node_columns, "start_column"),
                optional(node_columns, "end_column"),
                optional(node_columns, "signature"),
            ]
        )
        nodes = [
            GraphNode(
                id=str(row["id"]),
                kind=str(row["kind"]),
                name=str(row["name"] or ""),
                qualified_name=row["qualified_name"],
                file_path=normalize_relative_path(row["file_path"]),
                language=row["language"],
                start_line=row["start_line"],
                end_line=row["end_line"],
                start_column=row["start_column"],
                end_column=row["end_column"],
                signature=row["signature"],
            )
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            for row in connection.execute(f"SELECT {node_projection} FROM nodes")
        ]
        edge_projection = ", ".join(
            [
                "id" if "id" in edge_columns else "rowid AS id",
                "source",
                "target",
                "kind",
                optional(edge_columns, "line"),
                optional(edge_columns, "col"),
                optional(edge_columns, "provenance"),
                optional(edge_columns, "metadata"),
            ]
        )
        edges = [
            GraphEdge(
                id=f"codegraph-edge:{row['id']}",
                source=str(row["source"]),
                target=str(row["target"]),
                kind=str(row["kind"]),
                line=row["line"],
                column=row["col"],
                provenance=row["provenance"],
                metadata=_metadata(row["metadata"]),
            )
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            for row in connection.execute(
                f"SELECT {edge_projection} FROM edges WHERE kind = 'calls'"
            )
        ]
        return CodeGraphSnapshot(nodes=nodes, edges=edges)
    finally:
        connection.close()
