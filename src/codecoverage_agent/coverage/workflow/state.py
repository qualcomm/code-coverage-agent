# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

from typing import Any, TypedDict

from codecoverage_agent.codegraph import CodeGraphSnapshot
from codecoverage_agent.coverage.contracts.coverage import CoverageReport
from codecoverage_agent.coverage.engine.bfs import BfsResult
from codecoverage_agent.coverage.engine.gtest_parser import AstFileFacts
from codecoverage_agent.coverage.engine.overlay import OverlayGraph
from codecoverage_agent.coverage.engine.wrapper_candidates import WrapperCandidate
from codecoverage_agent.plan import AnalysisPlan


class WorkflowState(TypedDict, total=False):
    plan: AnalysisPlan
    ast_files: list[AstFileFacts]
    codegraph: CodeGraphSnapshot
    overlay: OverlayGraph
    bfs: BfsResult
    wrapper_candidates: list[WrapperCandidate]
    evidence_bundles: list[dict[str, Any]]
    task_run_id: str
    agent_results: list[dict[str, Any]]
    report: CoverageReport
    diagnostics: list[dict[str, Any]]
    trace: list[str]
