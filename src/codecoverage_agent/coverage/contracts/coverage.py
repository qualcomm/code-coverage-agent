# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field


class PathStep(BaseModel):
    node_id: str
    label: str
    kind: str
    file_path: str | None = None
    start_line: int | None = None
    incoming_edge: dict[str, Any] | None = None


class TestEntryPath(BaseModel):
    """One shortest static path from an exact selected test entry to an API."""

    test_node_id: str = Field(min_length=1)
    relation: Literal["direct", "indirect"]
    call_chain: list[PathStep] = Field(min_length=1)


class ApiClassification(BaseModel):
    api_name: str
    api_node_id: str | None = None
    coverage: Literal["covered", "not_covered"]
    relation: Literal["direct", "indirect"] | None = None
    basis: str | None = None
    wrapper_status: (
        Literal[
            "equivalent",
            "not_equivalent",
            "unknown",
            "agent_error",
            "decision_rejected",
            "not_evaluated",
        ]
        | None
    ) = None
    call_chain: list[PathStep] = Field(default_factory=list)
    test_entry_paths: list[TestEntryPath] | None = None
    # Every entry that reaches the API; test_entry_paths holds the shortest ones.
    test_entry_count: int | None = Field(default=None, ge=0)
    wrapper_results: list[dict[str, Any]] = Field(default_factory=list)
    # A not-covered API that only a probable cross-language link reaches.
    possible_cross_language_path: dict[str, Any] | None = None


class CoverageReport(BaseModel):
    schema_version: Literal["coverage/1.0"] = "coverage/1.0"
    generated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    analyzer_version: str = "python-pipeline/0.5.0"
    test_entry_paths_complete: bool = False
    plan_id: str
    plan_hash: str
    snapshot_id: str
    project_root: str
    source_commit: str | None = None
    codegraph_version: str | None = None
    summary: dict[str, Any]
    classifications: list[ApiClassification]
    diagnostics: list[dict[str, Any]] = Field(default_factory=list)
    workflow_trace: list[str] = Field(default_factory=list)
