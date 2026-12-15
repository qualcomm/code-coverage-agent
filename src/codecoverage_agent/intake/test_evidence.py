# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Test-to-header discovery evidence, separate from coverage classification."""

from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..codegraph import normalize_relative_path, read_call_edges, read_node_rows
from .models import HeaderCandidate


@dataclass(frozen=True, slots=True)
class _Node:
    label: str
    file_path: str
    start_line: int | None


def attach_test_calls(
    db_path: str | Path,
    headers: tuple[HeaderCandidate, ...],
    test_paths: tuple[str, ...],
    *,
    rows: Iterable[Mapping[str, Any]] | None = None,
) -> tuple[HeaderCandidate, ...]:
    """Find shortest static call paths from selected test files to declared APIs.

    These clues include helpers and unfiltered tests. They guide scope discovery;
    B remains responsible for choosing test entry points and coverage classification.
    ``rows`` reuses node rows the caller already read from the same graph.
    """
    if not test_paths:
        return headers
    nodes = {
        str(row["id"]): _Node(
            label=row.get("qualified_name") or str(row["name"] or "") or str(row["id"]),
            file_path=normalize_relative_path(row.get("file_path")),
            start_line=row.get("start_line"),
        )
        for row in (read_node_rows(db_path) if rows is None else rows)
    }
    parents = tuple(normalize_relative_path(path).strip("/") for path in test_paths)
    roots = sorted(
        node_id
        for node_id, node in nodes.items()
        if any(node.file_path == path or node.file_path.startswith(path + "/") for path in parents)
    )
    adjacency: dict[str, set[str]] = defaultdict(set)
    for source, target in read_call_edges(db_path):
        if source in nodes and target in nodes:
            adjacency[source].add(target)
    previous: dict[str, str | None] = dict.fromkeys(roots)
    depths = dict.fromkeys(roots, 0)
    queue = deque(roots)
    while queue:
        current = queue.popleft()
        for target in sorted(adjacency.get(current, ())):
            if target not in previous:
                previous[target] = current
                depths[target] = depths[current] + 1
                queue.append(target)
    result = []
    for header in headers:
        reached = sorted(
            (node_id for node_id in header.api_node_ids if depths.get(node_id, 0) > 0),
            key=lambda node_id: (depths[node_id], node_id),
        )
        examples = []
        for node_id in reached[:3]:
            path = []
            cursor: str | None = node_id
            while cursor is not None:
                path.append(cursor)
                cursor = previous[cursor]
            path.reverse()
            root = nodes[path[0]]
            bounded = path if len(path) <= 8 else path[:4] + path[-4:]
            examples.append(
                {
                    "api_node_id": node_id,
                    "api": nodes[node_id].label,
                    "test_file": root.file_path,
                    "test_symbol": root.label,
                    "distance": depths[node_id],
                    "omitted_nodes": len(path) - len(bounded),
                    "path": [
                        {
                            "node_id": item,
                            "symbol": nodes[item].label,
                            "file": nodes[item].file_path,
                            "line": nodes[item].start_line,
                        }
                        for item in bounded
                    ],
                }
            )
        result.append(
            replace(header, test_reached_api_count=len(reached), test_call_evidence=tuple(examples))
        )
    return tuple(result)
