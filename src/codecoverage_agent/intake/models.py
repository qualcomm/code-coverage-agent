# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Domain values owned by Intake and Plan freshness workflows."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Mapping

if TYPE_CHECKING:
    from ..memory.models import MemoryContext


class IntakeState(StrEnum):
    PATH_PENDING = "PATH_PENDING"
    INDEXING = "INDEXING"
    CLARIFYING = "CLARIFYING"
    PLAN_REVIEW = "PLAN_REVIEW"
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"


class IndexJobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    MISSING = "missing"


class ChangeImpact(StrEnum):
    REUSABLE = "reusable"
    REVIEW = "review"
    INVALID = "invalid"


@dataclass(frozen=True)
class IntakeRequest:
    profile_id: str
    project_id: str
    project_name: str | None = None
    profile_name: str | None = None
    parent_run_id: str | None = None


@dataclass(frozen=True)
class PathConfig:
    project_root: str
    product_paths: tuple[str, ...]
    test_paths: tuple[str, ...]


@dataclass(frozen=True)
class SessionIntent:
    headers: tuple[str, ...]


@dataclass(frozen=True)
class ClarificationAnswer:
    question_key: str
    answer_source: str
    value: Mapping[str, Any]
    candidate_id: str | None = None


@dataclass(frozen=True)
class ClarificationInput:
    text: str = ""
    draft: SessionIntent | None = None
    rejected_candidate_ids: tuple[str, ...] = ()
    history: tuple[Mapping[str, str], ...] = ()
    suggestions_only: bool = False


@dataclass(frozen=True)
class ClarificationContext:
    repository_catalog: Mapping[str, Any]
    memory_context: MemoryContext
    current_intent: Mapping[str, Any] | None = None
    path_config: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class ClarificationCandidate:
    candidate_id: str
    label: str
    source: str
    evidence_count: int
    reason: str
    draft: SessionIntent
    test_call_evidence: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class ClarificationQuestion:
    key: str
    prompt: str
    option_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ClarificationProposal:
    mode: str
    candidates: tuple[ClarificationCandidate, ...]
    question: ClarificationQuestion | None
    draft: SessionIntent | None
    notice: str | None = None


@dataclass(frozen=True)
class ConfigurePaths:
    path_config: PathConfig


@dataclass(frozen=True)
class DefineIntent:
    intent: SessionIntent
    clarification_answers: tuple[ClarificationAnswer, ...] = ()


@dataclass(frozen=True)
class ConfirmPlan:
    pass


@dataclass(frozen=True)
class RetryIndex:
    pass


IntakeCommand = ConfigurePaths | DefineIntent | ConfirmPlan | RetryIndex


@dataclass(frozen=True)
class DomainCandidate:
    candidate_id: str
    label: str
    source: str
    evidence_count: int


@dataclass(frozen=True)
class HeaderCandidate:
    candidate_id: str
    label: str
    source: str
    evidence_count: int
    path: str
    declarations: tuple[str, ...]
    api_node_ids: tuple[str, ...]
    unresolved_declarations: tuple[str, ...] = ()
    diagnostics: tuple[str, ...] = ()
    declaration_count: int = 0
    test_references: tuple[str, ...] = ()
    test_reached_api_count: int = 0
    test_call_evidence: tuple[Mapping[str, Any], ...] = ()
    # Signatures recovered from source definitions for graph nodes that omit one.
    recovered_signatures: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RepositoryDomainCatalog:
    symbol_count: int
    exported_symbol_count: int
    file_count: int
    languages: tuple[str, ...]
    category_candidates: tuple[DomainCandidate, ...]
    header_candidates: tuple[HeaderCandidate, ...]
    generated_at: datetime


@dataclass(frozen=True)
class IndexResult:
    db_path: str
    db_hash: str
    indexed_at: datetime
    source_files: Mapping[str, str]
    source_commit: str | None = None
    codegraph_version: str | None = None


@dataclass(frozen=True)
class IntakeView:
    session_id: str
    profile_id: str
    project_id: str
    run_id: str
    state: IntakeState
    revision: int
    path_config: Mapping[str, Any] | None
    session_intent: Mapping[str, Any] | None
    repository_catalog: Mapping[str, Any] | None
    memory_context: MemoryContext
    plan_preview: Mapping[str, Any] | None
    frozen_plan: Mapping[str, Any] | None
    error: str | None
    warning: str | None
    clarification_answers: tuple[Mapping[str, Any], ...] = ()
    parent_run_id: str | None = None
    review_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkspaceSession:
    session_id: str
    project_id: str
    project_name: str
    run_id: str
    state: IntakeState
    revision: int
    graph_status: str
    updated_at: str
    error: str | None


@dataclass(frozen=True)
class WorkspaceProject:
    project_id: str
    project_name: str
    graph_status: str
    indexed_at: str | None
    frozen_run_id: str | None
    frozen_run_status: str | None


@dataclass(frozen=True)
class WorkspaceView:
    resumable_sessions: tuple[WorkspaceSession, ...]
    projects: tuple[WorkspaceProject, ...]


@dataclass(frozen=True)
class IndexJobView:
    session_id: str
    job_id: str | None
    state: IndexJobState
    attempt: int
    progress: str
    error: str | None
    updated_at: str | None
    started_at: str | None = None


@dataclass(frozen=True)
class RepositoryState:
    git_available: bool
    baseline_commit: str | None
    current_commit: str | None
    changed_paths: tuple[str, ...] = ()
    dirty: bool = False


@dataclass(frozen=True)
class PlanFreshnessAssessment:
    run_id: str
    project_id: str
    impact: ChangeImpact
    reasons: tuple[str, ...]
    affected_fields: tuple[str, ...]
    baseline_commit: str | None
    current_commit: str | None
    changed_paths: tuple[str, ...]
    dirty: bool
    graph_changed: bool


@dataclass(frozen=True)
class PlanFreshnessStart:
    assessment: PlanFreshnessAssessment
    intake: IntakeView | None = None
