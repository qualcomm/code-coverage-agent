# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

# nosemgrep: python.lang.compatibility.python37.python37-compatibility-importlib2
from importlib.resources import files
from typing import Any

from codecoverage_agent.codegraph import is_bridge, is_probable_bridge, load_codegraph
from codecoverage_agent.coverage.adjudication.evidence_tools import EvidenceToolbox
from codecoverage_agent.coverage.adjudication.task_store import AdjudicationTaskStore
from codecoverage_agent.coverage.adjudication.validator import VALIDATOR_VERSION
from codecoverage_agent.coverage.adjudication.wrapper_model import (
    PROMPT_VERSION,
    adjudicate_bundles,
)
from codecoverage_agent.coverage.contracts.coverage import (
    ApiClassification,
    CoverageReport,
    PathStep,
)
from codecoverage_agent.coverage.engine.bfs import forward_bfs
from codecoverage_agent.coverage.engine.evidence import build_evidence_bundles, hash_object
from codecoverage_agent.coverage.engine.gtest_parser import parse_gtest_sources
from codecoverage_agent.coverage.engine.overlay import OverlayGraph, build_overlay
from codecoverage_agent.coverage.engine.wrapper_candidates import collect_wrapper_candidates
from codecoverage_agent.plan import AnalysisPlan

from ...artifacts import sha256_file
from ...snapshots import verify_sources
from .state import WorkflowState

PROMPT_PATH = files("codecoverage_agent.coverage.resources").joinpath("prompts", "wrapper-agent.md")


def _check_plan(plan: AnalysisPlan) -> None:
    if not plan.project_root.is_dir():
        raise FileNotFoundError(f"Project root does not exist: {plan.project_root}")
    if not plan.codegraph_db or not plan.codegraph_db.is_file():
        raise FileNotFoundError(f"CodeGraph database does not exist: {plan.codegraph_db}")
    plan.verify_integrity()
    if sha256_file(plan.codegraph_db) != plan.graph_db_hash:
        raise ValueError("Frozen Plan CodeGraph hash no longer matches its snapshot")


def validate_plan_node(state: WorkflowState) -> dict[str, Any]:
    plan = state["plan"]
    _check_plan(plan)
    verify_sources(plan.project_root, plan.source.files)
    return {"diagnostics": [], "trace": ["validate_plan"]}


def validate_and_parse_gtests_node(state: WorkflowState) -> dict[str, Any]:
    """Check the sources while the tests parse: one mostly reads disk, the other computes.

    Nothing is published from the parse unless the check passes, and
    ``write_outputs_node`` checks the sources again before publishing.
    """
    plan = state["plan"]
    _check_plan(plan)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="source-check") as executor:
        check = executor.submit(verify_sources, plan.project_root, plan.source.files)
        try:
            parsed = parse_gtests_node(state)
        except BaseException:
            check.result()  # Changed sources explain a parse failure better than the parser.
            raise
        check.result()
    return {**parsed, "trace": ["validate_plan", *parsed["trace"]]}


def parse_gtests_node(state: WorkflowState) -> dict[str, Any]:
    plan = state["plan"]
    ast_files = parse_gtest_sources(plan.project_root, plan.test_paths, plan.defines)
    return {
        "ast_files": ast_files,
        "diagnostics": [
            diagnostic for file_facts in ast_files for diagnostic in file_facts.diagnostics
        ],
        "trace": ["parse_gtests"],
    }


def load_codegraph_node(state: WorkflowState) -> dict[str, Any]:
    return {
        "codegraph": load_codegraph(state["plan"].codegraph_db),
        "trace": ["load_codegraph"],
    }


def build_overlay_node(state: WorkflowState) -> dict[str, Any]:
    overlay = build_overlay(
        state["codegraph"],
        state["ast_files"],
        state["plan"].api_targets,
        include_disabled=state["plan"].include_disabled,
        current_build_only=state["plan"].current_build_only,
        test_paths=state["plan"].test_paths,
    )
    denominator_errors = [
        diagnostic
        for diagnostic in overlay.diagnostics
        if diagnostic.get("code")
        in {
            "TARGET_API_NOT_FOUND",
            "TARGET_API_AMBIGUOUS",
            "TARGET_API_DUPLICATE",
        }
    ]
    if denominator_errors:
        raise ValueError(
            "API denominator resolution failed: "
            + json.dumps(denominator_errors, ensure_ascii=False, sort_keys=True)
        )
    return {
        "overlay": overlay,
        "diagnostics": overlay.diagnostics,
        "trace": ["build_overlay"],
    }


def run_bfs_node(state: WorkflowState) -> dict[str, Any]:
    plan = state["plan"]
    return {
        "bfs": forward_bfs(state["overlay"], plan.max_depth, plan.test_paths),
        "trace": ["run_bfs"],
    }


def find_wrapper_candidates_node(state: WorkflowState) -> dict[str, Any]:
    return {
        "wrapper_candidates": collect_wrapper_candidates(state["overlay"], state["bfs"]),
        "trace": ["find_wrapper_candidates"],
    }


def build_evidence_node(state: WorkflowState) -> dict[str, Any]:
    plan = state["plan"]
    source_commit = plan.source_commit
    bundles, issues = build_evidence_bundles(
        state["overlay"],
        state["wrapper_candidates"],
        plan.project_root,
        max_function_lines=plan.max_wrapper_function_lines,
        defines=plan.defines,
        current_build_only=plan.current_build_only,
        source_commit=source_commit,
        max_preloaded_functions=plan.agent.max_preloaded_functions,
        max_preloaded_source_lines=plan.agent.max_preloaded_source_lines,
        max_preloaded_constant_definitions=plan.agent.max_preloaded_constant_definitions,
    )
    return {
        "evidence_bundles": bundles,
        "diagnostics": issues,
        "trace": ["build_evidence"],
    }


def adjudicate_wrappers_node(state: WorkflowState) -> dict[str, Any]:
    plan = state["plan"]
    task_store_path = plan.task_store_path or plan.output_dir / "wrapper_tasks.sqlite3"
    run_key = hash_object(
        {
            "schemaVersion": "wrapper-task-run-key/1.0",
            "projectRoot": str(plan.project_root),
            "evidenceBundleHashes": [
                item.get("evidenceBundleHash") for item in state["evidence_bundles"]
            ],
            "modelRevision": plan.agent.model,
            "promptVersion": PROMPT_VERSION,
            "validatorVersion": VALIDATOR_VERSION,
            "agentOptions": plan.agent.model_dump(mode="json"),
        }
    )
    task_run_id = AdjudicationTaskStore(
        task_store_path, lease_seconds=plan.agent.task_lease_seconds
    ).start_or_resume_run(
        run_key,
        {
            "projectRoot": str(plan.project_root),
            "modelRevision": plan.agent.model,
            "promptVersion": PROMPT_VERSION,
            "validatorVersion": VALIDATOR_VERSION,
            "bundleCount": len(state["evidence_bundles"]),
            "agentOptions": plan.agent.model_dump(mode="json"),
        },
    )
    toolbox = EvidenceToolbox(
        plan.project_root,
        state["overlay"],
        max_source_lines=plan.agent.max_supplemental_source_lines,
    )
    stored_results = adjudicate_bundles(
        state["evidence_bundles"],
        plan.agent,
        prompt_path=PROMPT_PATH,
        records_path=plan.output_dir / "wrapper_equivalence_records.jsonl",
        task_store_path=task_store_path,
        task_run_id=task_run_id,
        task_stage="judgment",
        toolbox=toolbox,
    )
    resolved_bundles: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    for index, stored_result in enumerate(stored_results):
        result = dict(stored_result)
        resolved_bundles.append(result.pop("_evidenceBundle", state["evidence_bundles"][index]))
        results.append(result)
    return {
        "evidence_bundles": resolved_bundles,
        "agent_results": results,
        "task_run_id": task_run_id,
        "trace": ["adjudicate_wrappers"],
    }


def _possible_cross_language_paths(
    overlay: OverlayGraph, plan: AnalysisPlan, covered: set[str]
) -> dict[str, dict[str, Any]]:
    """Not-covered APIs a probable cross-language link would reach.

    The links are walked once more on their own, so they can point at a path to
    confirm but never change a coverage result.
    """
    if not overlay.probable_bridge_edges:
        return {}
    widened = replace(overlay, edges=[*overlay.edges, *overlay.probable_bridge_edges])
    found: dict[str, dict[str, Any]] = {}
    for result in forward_bfs(widened, plan.max_depth, plan.test_paths).results:
        if result.status != "candidate_path_found" or result.api_node_id in covered:
            continue
        steps = result.path or []
        for index, step in enumerate(steps):
            edge = step.incoming_edge or {}
            if is_probable_bridge(edge.get("provenance")):
                found[result.api_node_id] = {
                    "bridge": edge.get("bridge"),
                    "evidence": edge.get("evidence"),
                    "fromFunction": steps[index - 1].label,
                    "viaFunction": step.label,
                }
                break
    return found


def _is_cross_language(path: list[PathStep]) -> bool:
    return any(is_bridge((step.incoming_edge or {}).get("provenance")) for step in path)


def aggregate_node(state: WorkflowState) -> dict[str, Any]:
    plan = state["plan"]
    overlay = state["overlay"]
    reached = {
        result.api_node_id: result
        for result in state["bfs"].results
        if result.status == "candidate_path_found"
    }
    possible = _possible_cross_language_paths(overlay, plan, set(reached))
    wrapper_results: dict[str, list[dict[str, Any]]] = {}
    for result in state.get("agent_results", []):
        node_id = str(result.get("candidateApiNodeId") or "")
        wrapper_results.setdefault(node_id, []).append(result)
    classifications: list[ApiClassification] = []
    for selector in plan.api_targets:
        api_name = selector.label
        path = reached.get(selector.node_id)
        if path:
            classifications.append(
                ApiClassification(
                    api_name=api_name,
                    api_node_id=path.api_node_id,
                    coverage="covered",
                    relation=path.relation,
                    basis="bfs_reachable",
                    call_chain=path.path or [],
                    test_entry_paths=state["bfs"].test_entry_paths_by_api[path.api_node_id],
                    test_entry_count=state["bfs"].test_entry_counts_by_api[path.api_node_id],
                )
            )
            continue
        results = wrapper_results.get(selector.node_id, [])
        if any(item.get("decision") == "equivalent" for item in results):
            status = "equivalent"
        elif any(item.get("decision") == "insufficient_evidence" for item in results):
            status = "unknown"
        elif any(item.get("status") == "agent_error" for item in results):
            status = "agent_error"
        elif any(item.get("status") == "decision_rejected" for item in results):
            status = "decision_rejected"
        elif results and all(item.get("decision") == "not_equivalent" for item in results):
            status = "not_equivalent"
        else:
            status = "not_evaluated"
        node = overlay.nodes.get(selector.node_id)
        classifications.append(
            ApiClassification(
                api_name=api_name,
                api_node_id=node.id if node else None,
                coverage="not_covered",
                wrapper_status=status,
                wrapper_results=results,
                possible_cross_language_path=possible.get(selector.node_id),
                test_entry_paths=[],
                test_entry_count=0,
            )
        )
    coverage_counts = Counter(item.coverage for item in classifications)
    relation_counts = Counter(item.relation for item in classifications if item.relation)
    wrapper_counts = Counter(item.wrapper_status for item in classifications if item.wrapper_status)
    root_ids = set(state["bfs"].roots)
    entry_point_counts = Counter(
        "googletest" if item.macro_kind not in {"function", "file"} else item.macro_kind
        for item in overlay.test_instances
        if item.test_instance_id in root_ids
    )
    report = CoverageReport(
        test_entry_paths_complete=True,
        plan_id=plan.plan_id,
        plan_hash=plan.confirmation.plan_hash,
        snapshot_id=plan.graph.snapshot_id,
        project_root=str(plan.project_root),
        source_commit=plan.source_commit,
        codegraph_version=plan.graph.codegraph_version,
        summary={
            "targetApiCount": len(plan.api_targets),
            "parsedCppFiles": len(state["ast_files"]),
            "testInstances": len(overlay.test_instances),
            "bfsRootTestInstances": len(state["bfs"].roots),
            "testEntryPoints": {
                kind: entry_point_counts.get(kind, 0) for kind in ("googletest", "function", "file")
            },
            "bfsVisitedNodes": len(state["bfs"].visited_node_ids),
            "wrapperCandidates": len(state["wrapper_candidates"]),
            "wrapperEvidenceBundles": len(state["evidence_bundles"]),
            "excludedInactiveBuildEdges": overlay.excluded_inactive_build_edges,
            "includedInactiveBuildEdges": overlay.included_inactive_build_edges,
            "crossLanguageEdges": {
                "exact": sum(is_bridge(edge.provenance) for edge in overlay.edges),
                "probable": len(overlay.probable_bridge_edges),
            },
            "apisReachedViaBridge": sum(
                _is_cross_language(item.call_chain)
                for item in classifications
                if item.coverage == "covered"
            ),
            "possibleCrossLanguagePaths": sum(
                item.possible_cross_language_path is not None for item in classifications
            ),
            "coverageCategories": dict(coverage_counts),
            "pathRelations": dict(relation_counts),
            "wrapperStatusesWithinNotCovered": dict(wrapper_counts),
        },
        classifications=classifications,
        diagnostics=state.get("diagnostics", []),
        workflow_trace=[*state.get("trace", []), "aggregate"],
    )
    return {"report": report, "trace": ["aggregate"]}


def write_outputs_node(state: WorkflowState) -> dict[str, Any]:
    validate_plan_node(state)  # Refuse to publish results if inputs changed during analysis.
    plan = state["plan"]
    plan.output_dir.mkdir(parents=True, exist_ok=True)
    report = state["report"]
    (plan.output_dir / "wrapper_evidence_bundles.json").write_text(
        json.dumps(
            {
                "schemaVersion": "wrapper-evidence-bundles/1.1",
                "meaning": "Audit evidence plus deterministic compact agent contexts; no wrapper equivalence or coverage verdict is made.",
                "sourceCommit": report.source_commit,
                "bundles": state["evidence_bundles"],
                "issues": [
                    item
                    for item in state.get("diagnostics", [])
                    if item.get("code", "").startswith("wrapper_evidence")
                    or item.get("code") in {"analysis_budget_exceeded", "source_commit_unavailable"}
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (plan.output_dir / "wrapper_agent_results.json").write_text(
        json.dumps(state.get("agent_results", []), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    if state.get("task_run_id"):
        AdjudicationTaskStore(
            plan.task_store_path or plan.output_dir / "wrapper_tasks.sqlite3",
            lease_seconds=plan.agent.task_lease_seconds,
        ).complete_run(state["task_run_id"])
    temporary = plan.output_dir / "coverage.json.tmp"
    temporary.write_text(report.model_dump_json(indent=2, by_alias=True) + "\n", encoding="utf-8")
    temporary.replace(plan.output_dir / "coverage.json")
    return {"trace": ["write_outputs"]}
