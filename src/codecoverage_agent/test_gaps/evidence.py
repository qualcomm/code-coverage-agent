# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Bounded, hash-verified evidence for AI test-gap suggestions."""

from __future__ import annotations

import heapq
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from ..artifacts import sha256_file
from ..codegraph import CodeGraphSnapshot, GraphNode, is_under_paths, load_codegraph
from ..errors import TestGapAnalysisError
from ..plan import AnalysisPlan
from ..snapshots import SOURCE_SUFFIXES
from .source_context import (
    IDENTIFIER,
    MAX_INITIAL_SOURCE_CHARS,
    MAX_SOURCE_CHARS,
    TEST_MACRO,
    SourceContext,
    symbol_score,
)

MAX_API_COUNT = 12
MAX_TEST_FILES = 6
MAX_GRAPH_NEIGHBORS = 12
MAX_CALL_DEPTH = 3
CALLABLE_KINDS = {"function", "method"}


def _node_key(node: GraphNode) -> tuple:
    return node.file_path, node.start_line or 0, node.id


def verified_graph(plan: AnalysisPlan) -> CodeGraphSnapshot:
    plan.verify_integrity()
    if sha256_file(plan.codegraph_db) != plan.graph_db_hash:
        raise TestGapAnalysisError("Frozen CodeGraph database changed before AI analysis")
    return load_codegraph(plan.codegraph_db)


def _related_nodes(selected: str, nodes: dict[str, GraphNode], outgoing, incoming):
    """Prefer callee implementations; a wrapper's implementation may be two hops away."""
    root = nodes.get(selected)
    if root is None:
        return [], []
    pending = [(False, 0, _node_key(root))]
    seen = set()
    callees: list[GraphNode] = []
    while pending and len(callees) < MAX_GRAPH_NEIGHBORS:
        _, depth, (_, _, current) = heapq.heappop(pending)
        if current in seen:
            continue
        seen.add(current)
        if current != selected:
            callees.append(nodes[current])
        if depth >= MAX_CALL_DEPTH:
            continue
        candidates = [nodes[item] for item in outgoing[current] if item in nodes]
        candidates.sort(key=lambda node: (node.file_path != root.file_path, _node_key(node)))
        for node in candidates:
            if node.id in seen or node.kind not in CALLABLE_KINDS:
                continue
            if Path(node.file_path).suffix.lower() not in SOURCE_SUFFIXES:
                continue
            heapq.heappush(pending, (node.file_path != root.file_path, depth + 1, _node_key(node)))
    callers = sorted((nodes[item] for item in incoming[selected] if item in nodes), key=_node_key)[
        :MAX_GRAPH_NEIGHBORS
    ]
    return callees, callers


def _test_candidates(context: SourceContext, symbols: set[str]) -> list[str]:
    scored = []
    for path in sorted(context.plan.source.files):
        if (
            not is_under_paths(path, context.plan.test_paths)
            or Path(path).suffix.lower() not in SOURCE_SUFFIXES
        ):
            continue
        # Ranking reads each test once; an edited or unreadable test is skipped,
        # not fatal, since the next step may be writing a new test.
        text = context.unchanged_text(path)
        if text is None:
            continue
        has_tests = bool(TEST_MACRO.search(text))
        score = symbol_score(text, symbols)
        if has_tests or score:
            scored.append((-has_tests, -bool(score), -score, path))
    return [item[-1] for item in sorted(scored)[:MAX_TEST_FILES]]


def select_uncovered_apis(
    plan: AnalysisPlan,
    coverage: dict[str, Any],
    selected_api_node_ids: tuple[str, ...],
) -> tuple[str, ...]:
    """Return the distinct selected IDs, each an exact not-covered API of the plan."""
    selected = tuple(dict.fromkeys(item.strip() for item in selected_api_node_ids if item.strip()))
    if not selected or len(selected) > MAX_API_COUNT:
        raise TestGapAnalysisError(f"Select between 1 and {MAX_API_COUNT} uncovered APIs")
    classifications = {
        item.get("api_node_id"): item for item in coverage.get("classifications", [])
    }
    targets = {item.node_id for item in plan.api_targets}
    if any(
        node_id not in targets
        or node_id not in classifications
        or classifications[node_id].get("coverage") != "not_covered"
        for node_id in selected
    ):
        raise TestGapAnalysisError("Only exact not-covered API node IDs may be analyzed")
    return selected


def build_evidence_bundle(
    plan: AnalysisPlan,
    coverage: dict[str, Any],
    selected_api_node_ids: tuple[str, ...],
    *,
    graph: CodeGraphSnapshot | None = None,
) -> dict[str, Any]:
    """Collect implementation, contract, and test lifecycle evidence before asking AI.

    ``graph`` must come from :func:`verified_graph` for this plan.
    """
    plan.verify_integrity()
    selected = select_uncovered_apis(plan, coverage, selected_api_node_ids)
    classifications = {
        item.get("api_node_id"): item for item in coverage.get("classifications", [])
    }
    targets = {item.node_id: item for item in plan.api_targets}
    graph = verified_graph(plan) if graph is None else graph
    nodes = {node.id: node for node in graph.nodes}
    outgoing: dict[str, set[str]] = defaultdict(set)
    incoming: dict[str, set[str]] = defaultdict(set)
    for edge in graph.edges:
        outgoing[edge.source].add(edge.target)
        incoming[edge.target].add(edge.source)
    context = SourceContext(plan, character_limit=MAX_INITIAL_SOURCE_CHARS, nodes=graph.nodes)
    relationships = {item: _related_nodes(item, nodes, outgoing, incoming) for item in selected}
    symbols = {
        name
        for item in selected
        for name in (targets[item].name, *(node.name for node in relationships[item][0]))
        if name and re.fullmatch(r"[A-Za-z_]\w*", name)
    }
    paths = list(dict.fromkeys(targets[item].file_path for item in selected))
    # Existing tests may use another public wrapper from the same translation unit.
    symbols.update(
        node.name for node in graph.nodes if node.kind in CALLABLE_KINDS and node.file_path in paths
    )
    api_items = []
    for node_id in selected:
        target = targets[node_id]
        node = nodes.get(node_id)
        ref = context.node(node, "target_api") if node else None
        api_items.append(
            {
                "apiNodeId": node_id,
                "apiLabel": target.label,
                "filePath": target.file_path,
                "wrapperStatus": classifications[node_id].get("wrapper_status"),
                "sourceEvidenceRefs": [ref] if ref else [],
                "graphNeighbors": [
                    {
                        "nodeId": other.id,
                        "label": other.label,
                        "kind": other.kind,
                        "filePath": other.file_path or None,
                    }
                    for other in [*relationships[node_id][0], *relationships[node_id][1]]
                ],
            }
        )

    tests = _test_candidates(context, symbols)
    # Reserve space for a usable fixture before deeper implementation details.
    if tests:
        context.test_context(tests[0], symbols)
    # Follow actual fixture calls back into the API's translation unit, including
    # release/stop helpers that are not outbound edges of the selected API.
    test_text = "\n".join(
        item["content"]
        for item in context.items
        if item["role"] in {"test_candidate", "test_fixture"}
    )
    test_calls = set(re.findall(r"\b([A-Za-z_]\w*)\s*\(", test_text))
    lifecycle_nodes = sorted(
        (
            node
            for node in graph.nodes
            if node.kind in CALLABLE_KINDS and node.name in test_calls and node.file_path in paths
        ),
        key=_node_key,
    )[:MAX_GRAPH_NEIGHBORS]
    context.contracts(
        paths, {targets[item].name for item in selected} | {node.name for node in lifecycle_nodes}
    )
    for node in lifecycle_nodes:
        context.node(node, "fixture_dependency")
        for child_id in sorted(outgoing[node.id]):
            child = nodes.get(child_id)
            if child and child.kind in CALLABLE_KINDS and child.file_path == node.file_path:
                context.node(child, "fixture_dependency")
    # Round-robin prevents the first selected API from using all neighbor slots.
    for index in range(MAX_GRAPH_NEIGHBORS):
        for node_id in selected:
            callees = relationships[node_id][0]
            if index < len(callees):
                context.node(callees[index], "callee_implementation")
    for path in tests[1:]:
        context.test_context(path, symbols)
    for node_id in selected:
        for caller in relationships[node_id][1][:2]:
            context.node(caller, "caller_example")

    if not context.items:
        raise TestGapAnalysisError("No frozen source evidence is available for the selected APIs")
    return {
        "schemaVersion": "test-gap-evidence/1.1",
        "project": {
            "productPaths": list(plan.project.product_paths),
            "testPaths": list(plan.test_paths),
            "defines": plan.defines,
        },
        "apis": api_items,
        "evidence": context.items,
        "evidenceManifest": context.manifest(),
        "evidenceOmissions": context.omissions,
        "sourceCharacterLimit": MAX_SOURCE_CHARS,
        "sourceInterpretation": (
            "Verbatim source excerpts may contain conditional branches. Use the supplied defines "
            "and source conditions; do not assume every shown branch is active or an external "
            "service is available. An omitted excerpt is not proof that repository code is absent."
        ),
    }


def supplement_evidence_bundle(
    plan: AnalysisPlan,
    bundle: dict[str, Any],
    missing_evidence: tuple[str, ...],
    *,
    graph: CodeGraphSnapshot | None = None,
) -> dict[str, Any]:
    """Resolve named missing symbols once, within the same frozen manifest and budget."""
    graph = verified_graph(plan) if graph is None else graph
    requested = set(IDENTIFIER.findall(" ".join(missing_evidence)))
    known = " ".join(item["content"] for item in bundle["evidence"])
    known += " " + " ".join(
        neighbor["label"] for api in bundle["apis"] for neighbor in api["graphNeighbors"]
    )
    requested.intersection_update(IDENTIFIER.findall(known))
    if not requested:
        return bundle
    context = SourceContext(plan, bundle["evidence"])
    paths = {item["filePath"] for item in bundle["apis"]}
    matches = sorted(
        (
            node
            for node in graph.nodes
            if node.name in requested
            and node.kind in CALLABLE_KINDS | {"class", "struct"}
            and node.file_path in plan.source.files
            and Path(node.file_path).suffix.lower() in SOURCE_SUFFIXES
        ),
        key=lambda node: (
            node.file_path not in paths,
            not is_under_paths(node.file_path, plan.test_paths),
            _node_key(node),
        ),
    )[:MAX_GRAPH_NEIGHBORS]
    for node in matches:
        context.node(node, "supplemental_symbol")
    context.contracts(sorted(paths), {node.name for node in matches})
    if len(context.items) == len(bundle["evidence"]):
        return bundle
    return {
        **bundle,
        "evidence": context.items,
        "evidenceManifest": context.manifest(),
        "evidenceOmissions": [*bundle.get("evidenceOmissions", []), *context.omissions],
    }
