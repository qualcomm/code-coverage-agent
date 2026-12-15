# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

from typing import Any, Callable

from codecoverage_agent.plan import AnalysisPlan

from .nodes import (
    adjudicate_wrappers_node,
    aggregate_node,
    build_evidence_node,
    build_overlay_node,
    find_wrapper_candidates_node,
    load_codegraph_node,
    run_bfs_node,
    validate_and_parse_gtests_node,
    write_outputs_node,
)
from .state import WorkflowState

PipelineNode = Callable[[WorkflowState], dict[str, Any]]

PIPELINE: tuple[PipelineNode, ...] = (
    validate_and_parse_gtests_node,
    load_codegraph_node,
    build_overlay_node,
    run_bfs_node,
    find_wrapper_candidates_node,
    build_evidence_node,
    adjudicate_wrappers_node,
    aggregate_node,
    write_outputs_node,
)


def _apply_update(state: WorkflowState, update: dict[str, Any]) -> None:
    for key, value in update.items():
        if key in {"diagnostics", "trace"}:
            state.setdefault(key, []).extend(value)
        else:
            state[key] = value


def analyze(plan: AnalysisPlan) -> WorkflowState:
    """Run the deterministic coverage pipeline and return its final state."""
    state: WorkflowState = {"plan": plan, "diagnostics": [], "trace": []}
    for node in PIPELINE:
        _apply_update(state, node(state))
    return state
