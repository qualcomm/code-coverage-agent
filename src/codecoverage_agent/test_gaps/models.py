# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Strict contracts for grounded AI test-gap suggestions."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class EvidenceCitation(Contract):
    ref_id: str = Field(alias="refId", min_length=1, max_length=200)
    start_line: int = Field(alias="startLine", ge=1)
    end_line: int = Field(alias="endLine", ge=1)

    @model_validator(mode="after")
    def ordered_lines(self) -> "EvidenceCitation":
        if self.end_line < self.start_line:
            raise ValueError("citation endLine must not precede startLine")
        return self


class GroundedClaim(Contract):
    claim: str = Field(min_length=1, max_length=1200)
    citations: tuple[EvidenceCitation, ...] = Field(min_length=1, max_length=8)

    @field_validator("claim")
    @classmethod
    def compact_claim(cls, value: str) -> str:
        return " ".join(value.split())


class TestChangeSuggestion(Contract):
    api_node_id: str = Field(alias="apiNodeId", min_length=1, max_length=500)
    api_label: str = Field(alias="apiLabel", min_length=1, max_length=1000)
    confidence: Literal["high", "medium", "low"]
    uncovered_reason: tuple[GroundedClaim, ...] = Field(
        alias="uncoveredReason",
        min_length=1,
        max_length=6,
    )
    target_test_file: str | None = Field(
        default=None,
        alias="targetTestFile",
        max_length=1000,
    )
    change_strategy: tuple[str, ...] = Field(
        alias="changeStrategy",
        min_length=1,
        max_length=10,
    )
    fixtures_and_mocks: tuple[str, ...] = Field(
        alias="fixturesAndMocks",
        max_length=10,
    )
    setup_steps: tuple[str, ...] = Field(alias="setupSteps", max_length=12)
    assertions: tuple[str, ...] = Field(min_length=1, max_length=12)
    candidate_gtest: str = Field(alias="candidateGtest", max_length=16000)
    assumptions: tuple[str, ...] = Field(max_length=10)
    risks: tuple[str, ...] = Field(max_length=10)
    missing_evidence: tuple[str, ...] = Field(
        alias="missingEvidence",
        max_length=10,
    )

    @field_validator("api_node_id", "api_label")
    @classmethod
    def normalize_required_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("target_test_file")
    @classmethod
    def normalize_optional_text(cls, value: str | None) -> str | None:
        normalized = value.strip() if value else None
        return normalized or None

    @field_validator("candidate_gtest")
    @classmethod
    def normalize_candidate_code(cls, value: str) -> str:
        # Empty code is valid when the supplied evidence is insufficient.
        return value.strip()

    @field_validator(
        "change_strategy",
        "fixtures_and_mocks",
        "setup_steps",
        "assertions",
        "assumptions",
        "risks",
        "missing_evidence",
    )
    @classmethod
    def normalize_items(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(" ".join(item.split()) for item in value if item.strip())
        if len(normalized) != len(value):
            raise ValueError("suggestion lists must not contain empty items")
        return normalized


class ModelGapAnalysis(Contract):
    schema_version: Literal["test-gap-model/1.0"] = Field(alias="schemaVersion")
    suggestions: tuple[TestChangeSuggestion, ...] = Field(min_length=1, max_length=12)


class GapFailure(Contract):
    api_node_id: str = Field(alias="apiNodeId", min_length=1, max_length=500)
    api_label: str = Field(alias="apiLabel", min_length=1, max_length=1000)
    error: str = Field(min_length=1, max_length=2000)


class TestGapAnalysisArtifact(Contract):
    schema_version: Literal["test-gap-analysis/1.0", "test-gap-analysis/1.1"] = Field(
        alias="schemaVersion"
    )
    analysis_id: str = Field(alias="analysisId", min_length=1)
    run_id: str = Field(alias="runId", min_length=1)
    plan_id: str = Field(alias="planId", min_length=1)
    plan_hash: str = Field(alias="planHash", min_length=64, max_length=64)
    coverage_hash: str = Field(alias="coverageHash", min_length=64, max_length=64)
    generated_at: str = Field(alias="generatedAt", min_length=1)
    model: str = Field(min_length=1, max_length=200)
    prompt_version: str = Field(alias="promptVersion", min_length=1)
    coverage_credit: Literal[False] = Field(alias="coverageCredit", default=False)
    selected_api_node_ids: tuple[str, ...] = Field(
        alias="selectedApiNodeIds",
        min_length=1,
        max_length=12,
    )
    suggestions: tuple[TestChangeSuggestion, ...] = Field(min_length=1, max_length=12)
    # Each API is analyzed separately; one that failed is listed here instead.
    failures: tuple[GapFailure, ...] = Field(default=(), max_length=11)
    evidence_manifest: tuple[dict, ...] = Field(alias="evidenceManifest", max_length=600)

    @model_validator(mode="after")
    def exact_suggestion_denominator(self) -> "TestGapAnalysisArtifact":
        selected = self.selected_api_node_ids
        actual = tuple(item.api_node_id for item in (*self.suggestions, *self.failures))
        if len(selected) != len(set(selected)):
            raise ValueError("selected API node IDs must be unique")
        if len(actual) != len(set(actual)) or set(actual) != set(selected):
            raise ValueError("suggestions and failures must exactly match selected API node IDs")
        return self
