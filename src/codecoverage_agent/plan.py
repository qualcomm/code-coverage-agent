# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid", frozen=True)


class ApiTargetSelector(Contract):
    """One exact API symbol frozen by Intake as part of the denominator."""

    node_id: str = Field(alias="nodeId")
    name: str | None = None
    qualified_name: str | None = Field(default=None, alias="qualifiedName")
    signature: str | None = None
    file_path: str | None = Field(default=None, alias="filePath")

    @field_validator("node_id", "name", "qualified_name", "signature", "file_path")
    @classmethod
    def normalize_text(cls, value: str | None) -> str | None:
        normalized = value.strip() if value else None
        return normalized or None

    @model_validator(mode="after")
    def require_readable_identity(self) -> "ApiTargetSelector":
        if not self.node_id:
            raise ValueError("Target API nodeId must not be empty")
        if not (self.signature or self.qualified_name or self.name):
            raise ValueError("Target API requires signature, qualifiedName, or name")
        return self

    @property
    def label(self) -> str:
        return self.signature or self.qualified_name or self.name or self.node_id

    @property
    def identity_key(self) -> tuple[str, str | None, str | None, str | None]:
        return (self.node_id, self.qualified_name, self.signature, self.name)


class TargetPlan(Contract):
    headers: tuple[str, ...]
    apis: tuple[ApiTargetSelector, ...]

    @model_validator(mode="after")
    def validate_denominator(self) -> "TargetPlan":
        if not self.headers or len(self.headers) != len(set(self.headers)):
            raise ValueError("target.headers must contain unique selected headers")
        if not self.apis:
            raise ValueError("target.apis must contain at least one API")
        node_ids = [item.node_id for item in self.apis]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("target.apis nodeId values must be unique")
        return self


class ProjectPlan(Contract):
    project_root: Path = Field(alias="projectRoot")
    product_paths: tuple[str, ...] = Field(alias="productPaths")
    test_paths: tuple[str, ...] = Field(alias="testPaths")

    @field_validator("project_root")
    @classmethod
    def absolute_root(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("projectRoot must be absolute")
        return value.resolve()

    @field_validator("product_paths", "test_paths")
    @classmethod
    def normalize_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(
            dict.fromkeys(item.replace("\\", "/").strip("/") for item in value if item)
        )
        if not normalized:
            raise ValueError("Plan paths must not be empty")
        if any(Path(item).is_absolute() or ".." in Path(item).parts for item in normalized):
            raise ValueError("Plan paths must stay inside the Build Root")
        return normalized


class GraphPlan(Contract):
    snapshot_id: str = Field(alias="snapshotId", min_length=1)
    db_path: Path = Field(alias="dbPath")
    db_hash: str = Field(alias="dbHash", min_length=1)
    source_commit: str | None = Field(default=None, alias="sourceCommit")
    codegraph_version: str | None = Field(default=None, alias="codegraphVersion")

    @field_validator("db_path")
    @classmethod
    def absolute_database(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("dbPath must be absolute")
        return value.resolve()


class SourceManifest(Contract):
    build_root: Path = Field(alias="buildRoot")
    files: dict[str, str]

    @field_validator("files")
    @classmethod
    def contained_files(cls, value: dict[str, str]) -> dict[str, str]:
        for name, digest in value.items():
            if Path(name).is_absolute() or ".." in Path(name).parts:
                raise ValueError("Source manifest paths must be relative")
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError("Source manifest requires SHA-256 hashes")
        return value


class AnalysisOptions(Contract):
    defines: dict[str, str] = Field(default_factory=dict)
    include_disabled: bool = Field(default=False, alias="includeDisabled")
    current_build_only: bool = Field(default=False, alias="currentBuildOnly")
    max_depth: int = Field(default=12, alias="maxDepth", ge=1)
    max_wrapper_function_lines: int = Field(default=500, alias="maxWrapperFunctionLines", ge=1)


class HealthCheck(Contract):
    status: Literal["ok", "warn", "block"]
    blockers: tuple[dict[str, Any], ...] = ()
    warnings: tuple[dict[str, Any], ...] = ()


class Confirmation(Contract):
    confirmed_by_profile_id: str = Field(alias="confirmedByProfileId", min_length=1)
    confirmed_at: str = Field(alias="confirmedAt", min_length=1)
    plan_hash: str = Field(alias="planHash", min_length=1)


class AgentOptions(BaseModel):
    enabled: bool = False
    dry_run: bool = False
    model: str = ""
    base_url: str = ""
    timeout_seconds: int = Field(default=90, ge=1)
    max_output_tokens: int = Field(default=5000, ge=1)
    max_rate_limit_retries: int = Field(default=3, ge=0)
    max_decision_repair_retries: int = Field(default=2, ge=0)
    request_interval_ms: int = Field(default=3000, ge=0)
    max_concurrent_requests: int = Field(default=2, ge=1, le=8)
    max_task_attempts: int = Field(default=3, ge=1, le=20)
    task_lease_seconds: int = Field(default=900, ge=30, le=86400)
    reuse_completed_tasks: bool = True
    # Once one comparator proves a candidate equivalent, its other comparators
    # cannot change the candidate's result, so they are not sent to the model.
    stop_after_equivalent: bool = True
    # Sent as the Responses API prompt_cache_key when set; empty sends nothing.
    prompt_cache_key: str = ""
    tool_calling_enabled: bool = True
    max_tool_rounds: int = Field(default=2, ge=0, le=5)
    max_tool_calls: int = Field(default=6, ge=1, le=20)
    max_tool_candidates: int = Field(default=6, ge=1, le=50)
    max_total_tool_calls: int = Field(default=18, ge=1, le=200)
    max_supplemental_source_lines: int = Field(default=800, ge=1, le=5000)
    max_preloaded_functions: int = Field(default=0, ge=0, le=30)
    max_preloaded_source_lines: int = Field(default=0, ge=0, le=10000)
    max_preloaded_constant_definitions: int = Field(default=0, ge=0, le=100)


class AnalysisPlan(Contract):
    """The shared, complete frozen Plan contract and its execution settings."""

    schema_version: Literal["plan/2.0"] = Field(alias="schemaVersion")
    plan_id: str = Field(alias="planId", min_length=1)
    created_by: dict[str, str] = Field(alias="createdBy")
    project: ProjectPlan
    graph: GraphPlan
    source: SourceManifest
    target: TargetPlan
    analysis_options: AnalysisOptions = Field(alias="analysisOptions")
    health_check: HealthCheck = Field(alias="healthCheck")
    confirmation: Confirmation
    provenance: dict[str, Any] = Field(default_factory=dict)

    # Execution locations and credentials are injected by the owning Run module.
    output_dir: Path = Field(default=Path("output"), exclude=True)
    task_store_path: Path | None = Field(default=None, exclude=True)
    agent: AgentOptions = Field(default_factory=AgentOptions, exclude=True)

    @model_validator(mode="after")
    def validate_frozen_plan(self) -> "AnalysisPlan":
        if self.health_check.status == "block" or self.health_check.blockers:
            raise ValueError("Plan healthCheck blocks analysis")
        if self.source.build_root != self.project.project_root:
            raise ValueError("Source snapshot and Plan must use the same Build Root")
        object.__setattr__(self, "output_dir", self.output_dir.expanduser().resolve())
        if self.task_store_path:
            object.__setattr__(self, "task_store_path", self.task_store_path.expanduser().resolve())
        return self

    def digest(self) -> str:
        payload = self.model_dump(mode="json", by_alias=True)
        payload.pop("planId")
        payload["confirmation"].pop("planHash")
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def verify_integrity(self, expected_hash: str | None = None) -> None:
        digest = self.digest()
        if not hmac.compare_digest(digest, self.confirmation.plan_hash):
            raise ValueError("Frozen Plan hash does not match its confirmed contents")
        if self.plan_id != f"plan-{digest[:16]}":
            raise ValueError("Frozen Plan identity does not match its confirmed hash")
        if expected_hash is not None and not hmac.compare_digest(digest, expected_hash):
            raise ValueError("Frozen Plan does not match the Run confirmation")

    @property
    def project_root(self) -> Path:
        return self.project.project_root

    @property
    def codegraph_db(self) -> Path:
        return self.graph.db_path

    @property
    def graph_db_hash(self) -> str:
        return self.graph.db_hash

    @property
    def source_commit(self) -> str | None:
        return self.graph.source_commit

    @property
    def test_paths(self) -> tuple[str, ...]:
        return self.project.test_paths

    @property
    def api_targets(self) -> tuple[ApiTargetSelector, ...]:
        return self.target.apis

    @property
    def target_labels(self) -> tuple[str, ...]:
        return tuple(selector.label for selector in self.api_targets)

    @property
    def defines(self) -> dict[str, str]:
        return self.analysis_options.defines

    @property
    def include_disabled(self) -> bool:
        return self.analysis_options.include_disabled

    @property
    def current_build_only(self) -> bool:
        return self.analysis_options.current_build_only

    @property
    def max_depth(self) -> int:
        return self.analysis_options.max_depth

    @property
    def max_wrapper_function_lines(self) -> int:
        return self.analysis_options.max_wrapper_function_lines


def seal_plan(payload: dict[str, Any]) -> AnalysisPlan:
    """Normalize and seal a fully resolved Plan at the confirmation seam."""
    value = {**payload, "planId": "pending"}
    value["confirmation"] = {**value["confirmation"], "planHash": "pending"}
    plan = AnalysisPlan.model_validate(value)
    digest = plan.digest()
    value = plan.model_dump(mode="json", by_alias=True)
    value["planId"] = f"plan-{digest[:16]}"
    value["confirmation"]["planHash"] = digest
    return AnalysisPlan.model_validate(value)
