# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Grounded AI analysis for selected not-covered APIs."""

from __future__ import annotations

import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Protocol
from uuid import uuid4

from pydantic import ValidationError

from ..codegraph import CodeGraphSnapshot, is_under_paths
from ..errors import CodeCoverageAgentError, TestGapAnalysisError
from ..plan import AnalysisPlan
from ..serialization import isoformat, utc_now
from .evidence import (
    build_evidence_bundle,
    select_uncovered_apis,
    supplement_evidence_bundle,
    verified_graph,
)
from .models import (
    EvidenceCitation,
    GapFailure,
    ModelGapAnalysis,
    TestChangeSuggestion,
    TestGapAnalysisArtifact,
)

LOGGER = logging.getLogger("codecoverage_agent.test_gaps")

PROMPT_VERSION = "test-gap-prompt/1.2"
# One suggestion with a candidate test of up to 16,000 characters. Reasoning
# models spend part of this limit thinking, so 6,000 cut answers off.
API_OUTPUT_TOKENS = 16000
MAX_PARALLEL_REQUESTS = 4

INSTRUCTIONS = """You are a senior C/C++ GoogleTest engineer reviewing static API coverage gaps.

Produce one grounded suggestion for every selected API and no others.

Rules:
- The API is not covered only in the supplied static-analysis result. Do not claim a test never
  executes it or that the product is defective.
- Use only supplied repository evidence and graph-neighbor facts. Never invent files, functions,
  fixture names, mocks, build targets, parameters, return values, side effects, or expected results.
- Every uncoveredReason claim requires one or more exact evidence citations. A citation refId,
  startLine, and endLine must stay inside the supplied evidence item.
- targetTestFile must be one of the supplied test_candidate file paths, or null.
- candidateGtest is a non-applying code suggestion only. Always write one in compilable-looking
  GoogleTest style, even when evidence is weak. Where the evidence does not supply a value,
  include, fixture, setup step, or expected result, write a `// TODO:` comment naming exactly what
  must be confirmed instead of inventing it, and list the same gap in missingEvidence.
- Put uncertain facts in assumptions or missingEvidence. Lower confidence when evidence is weak.
- Read the supplied callee implementations, API contracts, and complete test fixtures before
  declaring setup, teardown, or behavior unknown. missingEvidence should name exact repository
  symbols when known, so the service can retrieve them. Distinguish omitted source context from
  external runtime requirements. Never claim omitted source does not exist in the repository.
- changeStrategy must explain how a test could create a static call path to the exact API node.
- assertions must be grounded in evidence; if behavior is unknown, recommend contract review
  instead of inventing expected values.
- Do not propose production-code changes merely to inflate coverage.
- Do not use Markdown fences inside candidateGtest.
- Never claim the suggestion grants coverage. Coverage changes only after human review, code
  changes, tests, re-indexing, and a new deterministic analysis.
"""


class StructuredResponder(Protocol):
    def structured_response(
        self,
        owner_id: str,
        *,
        instructions: str,
        input_value: dict[str, Any],
        schema: dict[str, Any],
        max_output_tokens: int = 8000,
    ) -> tuple[dict[str, Any], str]: ...


def _validate_grounding(
    result: ModelGapAnalysis,
    bundle: dict[str, Any],
    plan: AnalysisPlan,
) -> None:
    selected = tuple(item["apiNodeId"] for item in bundle["apis"])
    suggestions = tuple(item.api_node_id for item in result.suggestions)
    if len(suggestions) != len(set(suggestions)) or set(suggestions) != set(selected):
        raise TestGapAnalysisError("AI suggestions do not match the selected uncovered APIs")
    labels = {item["apiNodeId"]: item["apiLabel"] for item in bundle["apis"]}
    evidence = {item["refId"]: item for item in bundle["evidence"]}
    test_files = {
        item["filePath"] for item in bundle["evidence"] if item["role"] == "test_candidate"
    }
    for suggestion in result.suggestions:
        if suggestion.api_label != labels[suggestion.api_node_id]:
            raise TestGapAnalysisError("AI changed an API identity")
        if suggestion.target_test_file is not None:
            if suggestion.target_test_file not in test_files or not is_under_paths(
                suggestion.target_test_file, plan.test_paths
            ):
                raise TestGapAnalysisError("AI referenced a test file outside supplied evidence")
        for claim in suggestion.uncovered_reason:
            for citation in claim.citations:
                source = evidence.get(citation.ref_id)
                if source is None:
                    raise TestGapAnalysisError("AI cited evidence that was not supplied")
                if (
                    citation.start_line < source["startLine"]
                    or citation.end_line > source["endLine"]
                ):
                    raise TestGapAnalysisError("AI citation exceeds the supplied evidence range")


def _retry_with_supplement(
    responder: StructuredResponder,
    owner_id: str,
    plan: AnalysisPlan,
    graph: CodeGraphSnapshot,
    model_input: dict[str, Any],
    bundle: dict[str, Any],
    result: ModelGapAnalysis,
    missing: tuple[str, ...],
) -> tuple[ModelGapAnalysis, dict[str, Any], str] | None:
    """Ask once more with the named missing symbols; None when nothing new was found."""
    expanded = supplement_evidence_bundle(plan, bundle, missing, graph=graph)
    if expanded is bundle:
        return None
    retry_ids = {item.api_node_id for item in result.suggestions if item.missing_evidence}
    retry_input = {
        **model_input,
        **expanded,
        "apis": [item for item in expanded["apis"] if item["apiNodeId"] in retry_ids],
        "followUp": {
            "missingEvidence": list(missing),
            "instruction": "Reassess these APIs using the additional verified source excerpts.",
        },
    }
    raw, model = responder.structured_response(
        owner_id,
        instructions=INSTRUCTIONS,
        input_value=retry_input,
        schema=ModelGapAnalysis.model_json_schema(by_alias=True),
        max_output_tokens=API_OUTPUT_TOKENS,
    )
    retried = ModelGapAnalysis.model_validate(raw)
    _validate_grounding(retried, retry_input, plan)
    replacements = {item.api_node_id: item for item in retried.suggestions}
    merged = result.model_copy(
        update={
            "suggestions": tuple(
                replacements.get(item.api_node_id, item) for item in result.suggestions
            ),
        }
    )
    _validate_grounding(merged, expanded, plan)
    return merged, expanded, model


def _analyze_api(
    responder: StructuredResponder,
    owner_id: str,
    plan: AnalysisPlan,
    coverage: dict[str, Any],
    graph: CodeGraphSnapshot,
    api_node_id: str,
) -> tuple[TestChangeSuggestion, list[dict[str, Any]], str]:
    bundle = build_evidence_bundle(plan, coverage, (api_node_id,), graph=graph)
    model_input = {
        **bundle,
        "coverageSemantics": {
            "selectedApisAre": "not_covered",
            "meaning": "No static path was found under the frozen plan and analysis options.",
            "coverageCredit": False,
        },
    }
    try:
        raw, model = responder.structured_response(
            owner_id,
            instructions=INSTRUCTIONS,
            input_value=model_input,
            schema=ModelGapAnalysis.model_json_schema(by_alias=True),
            max_output_tokens=API_OUTPUT_TOKENS,
        )
        result = ModelGapAnalysis.model_validate(raw)
        _validate_grounding(result, bundle, plan)
    except ValidationError as error:
        raise TestGapAnalysisError(
            "The model returned suggestions that do not match the required contract"
        ) from error

    # A follow-up runs only when a named symbol adds new verified evidence.
    missing = tuple(detail for item in result.suggestions for detail in item.missing_evidence)
    if missing:
        try:
            retried = _retry_with_supplement(
                responder, owner_id, plan, graph, model_input, bundle, result, missing
            )
        except (CodeCoverageAgentError, ValidationError) as error:
            # The first pass is already grounded; a failed follow-up must not discard it.
            LOGGER.warning("AI test-gap follow-up failed; keeping the first suggestions: %s", error)
            retried = None
        if retried:
            result, bundle, model = retried
    return result.suggestions[0], bundle["evidenceManifest"], model


def analyze_test_gaps(
    *,
    responder: StructuredResponder,
    owner_id: str,
    run_id: str,
    plan: AnalysisPlan,
    coverage_bytes: bytes,
    selected_api_node_ids: tuple[str, ...],
    on_progress: Callable[[TestChangeSuggestion | GapFailure, tuple[dict, ...]], None]
    | None = None,
) -> TestGapAnalysisArtifact:
    """Ask the model about each API separately, so every answer is short and arrives early.

    ``on_progress`` receives each suggestion or failure as soon as it is known, with
    the evidence manifest its citations refer to (empty for a failure).
    """
    try:
        coverage = json.loads(coverage_bytes)
    except json.JSONDecodeError as error:
        raise TestGapAnalysisError("Coverage artifact is not valid JSON") from error
    if not isinstance(coverage, dict):
        raise TestGapAnalysisError("Coverage artifact must be a JSON object")
    if (
        coverage.get("plan_id") != plan.plan_id
        or coverage.get("plan_hash") != plan.confirmation.plan_hash
        or coverage.get("snapshot_id") != plan.graph.snapshot_id
    ):
        raise TestGapAnalysisError("Coverage lineage does not match the Frozen Plan")

    graph = verified_graph(plan)
    selected = select_uncovered_apis(plan, coverage, selected_api_node_ids)
    labels = {item.node_id: item.label for item in plan.api_targets}

    def analyze(api_node_id: str):
        try:
            outcome: Any = _analyze_api(responder, owner_id, plan, coverage, graph, api_node_id)
            reported: TestChangeSuggestion | GapFailure = outcome[0]
        except Exception as error:  # noqa: BLE001 - one API must not discard the others
            if not isinstance(error, CodeCoverageAgentError):
                LOGGER.exception("AI test-gap analysis failed for API %s", api_node_id)
                error = TestGapAnalysisError(
                    f"AI test-gap analysis failed ({type(error).__name__})."
                )
            outcome = error
            reported = GapFailure(
                apiNodeId=api_node_id, apiLabel=labels[api_node_id], error=str(error)[:2000]
            )
        if on_progress:
            on_progress(reported, () if isinstance(reported, GapFailure) else tuple(outcome[1]))
        return outcome, reported

    workers = min(MAX_PARALLEL_REQUESTS, len(selected))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="test-gap-api") as pool:
        outcomes = list(pool.map(analyze, selected))

    answered = [outcome for outcome, _ in outcomes if not isinstance(outcome, Exception)]
    if not answered:
        raise outcomes[0][0]
    manifest = {item["refId"]: item for _, items, _ in answered for item in items}
    artifact = TestGapAnalysisArtifact(
        schemaVersion="test-gap-analysis/1.1",
        analysisId=f"gap-{uuid4()}",
        runId=run_id,
        planId=plan.plan_id,
        planHash=plan.confirmation.plan_hash,
        coverageHash=hashlib.sha256(coverage_bytes).hexdigest(),
        generatedAt=isoformat(utc_now()),
        model=answered[0][2],
        promptVersion=PROMPT_VERSION,
        coverageCredit=False,
        selectedApiNodeIds=selected,
        suggestions=tuple(suggestion for suggestion, _, _ in answered),
        failures=tuple(reported for _, reported in outcomes if isinstance(reported, GapFailure)),
        evidenceManifest=tuple(manifest.values()),
    )
    return artifact


def render_markdown(artifact: TestGapAnalysisArtifact) -> str:
    lines = [
        "# AI Test Gap Analysis",
        "",
        "> AI-generated, evidence-grounded suggestions only. This artifact grants no coverage "
        "credit and does not modify source files.",
        "",
    ]
    files = {item.get("refId"): item.get("filePath") for item in artifact.evidence_manifest}
    for index, suggestion in enumerate(artifact.suggestions, 1):
        lines.extend(
            [
                f"## {index}. {suggestion.api_label}",
                "",
                f"- Node ID: `{suggestion.api_node_id}`",
                f"- Confidence: **{suggestion.confidence}**",
            ]
        )
        if suggestion.target_test_file:
            lines.append(f"- Suggested test file: `{suggestion.target_test_file}`")
        lines.extend(["", "### Why the API is currently not covered", ""])
        for claim in suggestion.uncovered_reason:
            refs = ", ".join(
                dict.fromkeys(f"`{_cite_location(files, item)}`" for item in claim.citations)
            )
            lines.append(f"- {claim.claim} ({refs})")
        lines.extend(["", "### Assertions", ""])
        lines.extend(f"- {item}" for item in suggestion.assertions)
        lines.extend(["", "### Candidate GoogleTest", ""])
        if suggestion.candidate_gtest:
            lines.extend(["```cpp", suggestion.candidate_gtest, "```"])
        else:
            lines.append(
                "No code candidate generated because the supplied evidence was insufficient."
            )
        details = [
            (heading, values)
            for heading, values in (
                ("Change strategy", suggestion.change_strategy),
                ("Fixtures and mocks", suggestion.fixtures_and_mocks),
                ("Setup", suggestion.setup_steps),
                ("Assumptions", suggestion.assumptions),
                ("Risks", suggestion.risks),
                ("Missing evidence", suggestion.missing_evidence),
            )
            if values
        ]
        if details:
            lines.extend(["", "### Details"])
        for heading, values in details:
            lines.extend(["", f"#### {heading}", ""])
            lines.extend(f"- {item}" for item in values)
        lines.append("")
    if artifact.failures:
        lines.extend(["## Not analyzed", ""])
        lines.extend(
            f"- {item.api_label} (`{item.api_node_id}`): {item.error}" for item in artifact.failures
        )
        lines.append("")
    lines.extend(
        [
            "## Required verification",
            "",
            "1. Human review the assumptions and code.",
            "2. Apply changes in an isolated worktree.",
            "3. Build and execute the affected tests.",
            "4. Re-index the changed source.",
            "5. Run deterministic coverage analysis again.",
            "",
            "Only the new deterministic analysis may classify an API as covered.",
            "",
        ]
    )
    return "\n".join(lines)


def _cite_location(files: dict, citation: EvidenceCitation) -> str:
    """``path:start-end`` for a citation; the reference ID if its file is not in the manifest."""
    lines = (
        str(citation.start_line)
        if citation.start_line == citation.end_line
        else f"{citation.start_line}-{citation.end_line}"
    )
    return f"{files.get(citation.ref_id) or citation.ref_id}:{lines}"


def artifact_paths(run_directory: Path) -> tuple[Path, Path]:
    run_dir = run_directory.resolve()
    return run_dir / "test-gap-analysis.json", run_dir / "test-gap-analysis.md"
