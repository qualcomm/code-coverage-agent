# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ...codegraph import GraphEdge
from .bfs import BfsResult
from .overlay import OverlayGraph


@dataclass(slots=True)
class ComparatorCandidate:
    candidate_api_node_id: str
    comparator_api_node_id: str
    comparator_api_name: str
    shared_target_node_id: str
    relation: str
    candidate_edge: GraphEdge
    comparator_edge: GraphEdge | None
    forward_witness: dict[str, Any] | None


@dataclass(slots=True)
class WrapperCandidate:
    api_name: str
    api_node_id: str
    comparator_candidates: list[ComparatorCandidate] = field(default_factory=list)


def collect_wrapper_candidates(overlay: OverlayGraph, bfs: BfsResult) -> list[WrapperCandidate]:
    api_by_id = {node.id: node for node in overlay.api_nodes}
    reached_api_ids = {
        result.api_node_id for result in bfs.results if result.status == "candidate_path_found"
    }
    reached_api_edges_by_target: dict[str, list[GraphEdge]] = {}
    for edge in overlay.edges:
        if edge.kind == "calls" and edge.source in reached_api_ids:
            reached_api_edges_by_target.setdefault(edge.target, []).append(edge)
    grouped: dict[str, WrapperCandidate] = {}
    seen: set[tuple] = set()

    def forward_witness(node_id: str) -> dict[str, Any] | None:
        result = next(
            (
                item
                for item in bfs.results
                if item.api_node_id == node_id and item.status == "candidate_path_found"
            ),
            None,
        )
        if not result or not result.path:
            return None
        return {
            "testInstanceId": result.test_instance_id,
            "pathNodeIds": [step.node_id for step in result.path],
            "path": [
                {
                    "nodeId": step.node_id,
                    "label": step.label,
                    "kind": step.kind,
                    "filePath": step.file_path,
                    "startLine": step.start_line,
                    "incomingEdge": step.incoming_edge,
                }
                for step in result.path
            ],
        }

    for edge in overlay.edges:
        candidate_api = api_by_id.get(edge.source)
        if edge.kind != "calls" or not candidate_api or edge.source in reached_api_ids:
            continue
        if edge.target not in bfs.visited_node_ids:
            continue
        candidate = grouped.setdefault(
            candidate_api.id,
            WrapperCandidate(
                api_name=overlay.api_labels_by_node_id.get(candidate_api.id, candidate_api.name),
                api_node_id=candidate_api.id,
            ),
        )
        comparators: list[tuple[str, str, GraphEdge | None]] = []
        if edge.target in reached_api_ids:
            comparators.append((edge.target, "shared_target_is_forward_reached_target_api", None))
        comparators.extend(
            (item.source, "forward_reached_target_api_calls_shared_target", item)
            for item in reached_api_edges_by_target.get(edge.target, [])
        )
        for comparator_id, relation, comparator_edge in comparators:
            key = (
                candidate_api.id,
                comparator_id,
                edge.target,
                edge.line,
                edge.column,
                comparator_edge.line if comparator_edge else None,
            )
            if key in seen:
                continue
            seen.add(key)
            comparator = api_by_id[comparator_id]
            candidate.comparator_candidates.append(
                ComparatorCandidate(
                    candidate_api_node_id=candidate_api.id,
                    comparator_api_node_id=comparator_id,
                    comparator_api_name=overlay.api_labels_by_node_id.get(
                        comparator_id, comparator.name
                    ),
                    shared_target_node_id=edge.target,
                    relation=relation,
                    candidate_edge=edge,
                    comparator_edge=comparator_edge,
                    forward_witness=forward_witness(comparator_id),
                )
            )
    for candidate in grouped.values():
        candidate.comparator_candidates.sort(
            key=lambda item: (
                item.comparator_api_node_id,
                item.shared_target_node_id,
                item.candidate_edge.line or 0,
                item.candidate_edge.column or 0,
                item.comparator_edge.line
                if item.comparator_edge and item.comparator_edge.line
                else 0,
                item.comparator_edge.column
                if item.comparator_edge and item.comparator_edge.column
                else 0,
            )
        )
    return sorted(grouped.values(), key=lambda item: (item.api_node_id, item.api_name))
