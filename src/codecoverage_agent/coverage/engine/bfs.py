# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

from codecoverage_agent.coverage.contracts.coverage import PathStep, TestEntryPath

from ...codegraph import GraphEdge, is_bridge, is_under_paths
from .overlay import OverlayGraph

# coverage.json keeps the shortest entries per API and counts the rest, so a
# suite where every test reaches a common API stays a bounded artifact.
MAX_ENTRY_PATHS_PER_API = 20
MAX_ENTRY_PATHS_TOTAL = 5000


@dataclass(slots=True)
class BfsPathResult:
    api_name: str
    api_node_id: str
    status: str
    relation: str | None = None
    test_instance_id: str | None = None
    edge_count: int | None = None
    path: list[PathStep] | None = None


@dataclass(slots=True)
class BfsResult:
    roots: list[str]
    visited_node_ids: set[str]
    depth_by_node_id: dict[str, int]
    results: list[BfsPathResult]
    predecessors: dict[str, tuple[str | None, GraphEdge | None, str]]
    test_entry_paths_by_api: dict[str, list[TestEntryPath]] = field(default_factory=dict)
    test_entry_counts_by_api: dict[str, int] = field(default_factory=dict)

    def reconstruct_ids(self, target: str) -> list[str] | None:
        if target not in self.predecessors:
            return None
        result: list[str] = []
        current: str | None = target
        while current:
            result.append(current)
            current = self.predecessors[current][0]
        return list(reversed(result))


def _incoming_edge(edge: GraphEdge) -> dict[str, Any]:
    value: dict[str, Any] = {
        "kind": edge.kind,
        "provenance": edge.provenance,
        "line": edge.line,
        "column": edge.column,
        "phase": edge.phase,
        "buildActivity": edge.build_activity,
    }
    if is_bridge(edge.provenance) and edge.metadata:
        # A cross-language step names its mechanism and where the link was read.
        for key in ("bridge", "confidence", "evidence"):
            if key in edge.metadata:
                value[key] = edge.metadata[key]
    return value


def forward_bfs(overlay: OverlayGraph, max_depth: int, test_paths: tuple[str, ...]) -> BfsResult:
    adjacency: dict[str, list[GraphEdge]] = defaultdict(list)
    for edge in overlay.edges:
        adjacency[edge.source].append(edge)
    for edges in adjacency.values():
        edges.sort(
            key=lambda edge: (
                edge.target,
                edge.kind,
                edge.line or 0,
                edge.column or 0,
                edge.provenance or "",
                edge.phase or "",
                edge.build_activity,
                str(edge.id),
            )
        )
    roots = sorted(
        (item for item in overlay.test_instances if item.selected_as_bfs_root),
        key=lambda item: (item.file_path, item.start_line, item.test_instance_id),
    )
    queue: deque[str] = deque()
    predecessors: dict[str, tuple[str | None, GraphEdge | None, str]] = {}
    depths: dict[str, int] = {}
    for root in roots:
        predecessors[root.test_instance_id] = (None, None, root.test_instance_id)
        depths[root.test_instance_id] = 0
        queue.append(root.test_instance_id)
    while queue:
        current = queue.popleft()
        if depths[current] >= max_depth:
            continue
        for edge in adjacency.get(current, []):
            if edge.target in predecessors:
                continue
            predecessors[edge.target] = (current, edge, predecessors[current][2])
            depths[edge.target] = depths[current] + 1
            queue.append(edge.target)

    def serialize(
        target: str,
        paths: dict[str, tuple[str | None, GraphEdge | None, str]],
    ) -> tuple[list[PathStep], list[GraphEdge], str] | None:
        if target not in paths:
            return None
        ids: list[str] = []
        edges: list[GraphEdge] = []
        current: str | None = target
        root = paths[target][2]
        while current:
            ids.append(current)
            previous, incoming, _ = paths[current]
            if incoming:
                edges.append(incoming)
            current = previous
        ids.reverse()
        edges.reverse()
        steps: list[PathStep] = []
        for index, node_id in enumerate(ids):
            node = overlay.nodes[node_id]
            incoming = edges[index - 1] if index else None
            steps.append(
                PathStep(
                    node_id=node_id,
                    label=node.label,
                    kind=node.kind,
                    file_path=node.file_path,
                    start_line=node.start_line,
                    incoming_edge=_incoming_edge(incoming) if incoming else None,
                )
            )
        return steps, edges, root

    results: list[BfsPathResult] = []
    for api in overlay.api_nodes:
        api_label = overlay.api_labels_by_node_id.get(api.id, api.name)
        serialized = serialize(api.id, predecessors)
        if not serialized:
            results.append(BfsPathResult(api_label, api.id, "no_candidate_path_within_budget"))
            continue
        steps, path_edges, root = serialized
        last_source = overlay.nodes.get(path_edges[-1].source) if path_edges else None
        relation = (
            "direct"
            if last_source and is_under_paths(last_source.file_path, test_paths)
            else "indirect"
        )
        results.append(
            BfsPathResult(
                api_name=api_label,
                api_node_id=api.id,
                status="candidate_path_found",
                relation=relation,
                test_instance_id=root,
                edge_count=len(path_edges),
                path=steps,
            )
        )
    # Keep the existing multi-source verdict, representative path and wrapper
    # metrics unchanged. A separate search per entry must not merge roots at a
    # shared helper. Retain only one root's predecessor map at a time.
    targets = {item.api_node_id for item in results if item.status == "candidate_path_found"}
    entry_paths, entry_counts = _entry_paths(
        overlay, adjacency, roots, targets, max_depth, test_paths, serialize
    )
    for api in overlay.api_nodes:
        entry_paths.setdefault(api.id, [])
        entry_counts.setdefault(api.id, 0)

    return BfsResult(
        roots=[root.test_instance_id for root in roots],
        visited_node_ids=set(predecessors),
        depth_by_node_id=depths,
        results=results,
        predecessors=predecessors,
        test_entry_paths_by_api=entry_paths,
        test_entry_counts_by_api=entry_counts,
    )


def _entry_cap(target_count: int) -> int:
    return max(1, min(MAX_ENTRY_PATHS_PER_API, MAX_ENTRY_PATHS_TOTAL // max(1, target_count)))


def _entry_paths(
    overlay: OverlayGraph,
    adjacency: dict[str, list[GraphEdge]],
    roots: list[Any],
    targets: set[str],
    max_depth: int,
    test_paths: tuple[str, ...],
    serialize: Any,
) -> tuple[dict[str, list[TestEntryPath]], dict[str, int]]:
    """Count every test entry reaching each target and keep the shortest few.

    Each root is searched on its own, only through nodes that can still reach a
    target within the remaining depth. Nodes on a shortest root-to-target path
    always qualify, and so do their BFS predecessors, so pruning changes neither
    which entries are found nor which tied path is chosen.
    """

    reverse: dict[str, list[str]] = defaultdict(list)
    for edge in overlay.edges:
        reverse[edge.target].append(edge.source)
    distance = {target: 0 for target in targets}
    queue: deque[str] = deque(sorted(targets))
    while queue:
        current = queue.popleft()
        if distance[current] >= max_depth:
            continue
        for source in reverse.get(current, []):
            if source not in distance:
                distance[source] = distance[current] + 1
                queue.append(source)

    cap = _entry_cap(len(targets))
    kept: dict[str, list[tuple[int, int, TestEntryPath]]] = defaultdict(list)
    counts: dict[str, int] = defaultdict(int)
    for order, root in enumerate(roots):
        root_id = root.test_instance_id
        if distance.get(root_id, max_depth + 1) > max_depth:
            continue
        paths: dict[str, tuple[str | None, GraphEdge | None, str]] = {
            root_id: (None, None, root_id),
        }
        entry_depths = {root_id: 0}
        pending = targets - {root_id}
        search: deque[str] = deque([root_id])
        while search and pending:
            current = search.popleft()
            depth = entry_depths[current] + 1
            if depth > max_depth:
                continue
            for edge in adjacency.get(current, []):
                if (
                    edge.target in paths
                    or distance.get(edge.target, max_depth + 1) > max_depth - depth
                ):
                    continue
                paths[edge.target] = (current, edge, root_id)
                entry_depths[edge.target] = depth
                search.append(edge.target)
                pending.discard(edge.target)
        for target in sorted(targets - pending):
            counts[target] += 1
            steps, path_edges, _ = serialize(target, paths)
            last_source = overlay.nodes[path_edges[-1].source] if path_edges else None
            relation = (
                "direct"
                if last_source and is_under_paths(last_source.file_path, test_paths)
                else "indirect"
            )
            entries = kept[target]
            entries.append(
                (
                    len(path_edges),
                    order,
                    TestEntryPath(test_node_id=root_id, relation=relation, call_chain=steps),
                )
            )
            if len(entries) >= 2 * cap:
                entries.sort(key=lambda item: item[:2])
                del entries[cap:]
    selected = {
        target: [item[2] for item in sorted(entries, key=lambda item: item[:2])[:cap]]
        for target, entries in kept.items()
    }
    return selected, dict(counts)
