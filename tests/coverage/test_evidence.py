# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

from pathlib import Path

from codecoverage_agent.codegraph import GraphEdge, GraphNode
from codecoverage_agent.coverage.adjudication import evidence_tools
from codecoverage_agent.coverage.adjudication.evidence_tools import (
    TOOL_DEFINITIONS,
    EvidenceToolbox,
    expand_evidence_bundle,
)
from codecoverage_agent.coverage.adjudication.validator import (
    bind_decision,
    build_agent_request,
    validate_decision,
)
from codecoverage_agent.coverage.engine.evidence import (
    _constant_identifiers,
    build_evidence_bundles,
)
from codecoverage_agent.coverage.engine.overlay import OverlayGraph
from codecoverage_agent.coverage.engine.wrapper_candidates import (
    ComparatorCandidate,
    WrapperCandidate,
)


def _node(node_id: str, name: str, start_line: int, end_line: int) -> GraphNode:
    return GraphNode(
        id=node_id,
        kind="function",
        name=name,
        qualified_name=name,
        file_path="src/wrappers.c",
        language="c",
        start_line=start_line,
        end_line=end_line,
        start_column=1,
        end_column=2,
        signature=f"int {name}(int value)",
    )


def test_evidence_contains_ast_and_structural_equivalence(tmp_path: Path) -> None:
    project = tmp_path / "project"
    source_dir = project / "src"
    source_dir.mkdir(parents=True)
    (source_dir / "wrappers.c").write_text(
        "#define MODE 1\n"
        "\n"
        "int Candidate(int value) {\n"
        "  return Shared(value, MODE);\n"
        "}\n"
        "\n"
        "int Comparator(int value) {\n"
        "  return Shared(value, MODE);\n"
        "}\n",
        encoding="utf-8",
    )
    candidate = _node("candidate", "Candidate", 3, 5)
    comparator = _node("comparator", "Comparator", 7, 9)
    shared = _node("shared", "Shared", 1, 1)
    candidate_edge = GraphEdge("e1", "candidate", "shared", "calls", line=4, column=9)
    comparator_edge = GraphEdge("e2", "comparator", "shared", "calls", line=8, column=9)
    overlay = OverlayGraph(
        nodes={item.id: item for item in (candidate, comparator, shared)},
        edges=[candidate_edge, comparator_edge],
        test_instances=[],
        fixture_classes=[],
        api_nodes=[candidate, comparator],
        diagnostics=[],
    )
    candidates = [
        WrapperCandidate(
            api_name="Candidate",
            api_node_id="candidate",
            comparator_candidates=[
                ComparatorCandidate(
                    candidate_api_node_id="candidate",
                    comparator_api_node_id="comparator",
                    comparator_api_name="Comparator",
                    shared_target_node_id="shared",
                    relation="forward_reached_target_api_calls_shared_target",
                    candidate_edge=candidate_edge,
                    comparator_edge=comparator_edge,
                    forward_witness={
                        "testInstanceId": "test-1",
                        "pathNodeIds": ["test-1", "comparator"],
                        "path": [],
                    },
                )
            ],
        )
    ]

    bundles, issues = build_evidence_bundles(
        overlay,
        candidates,
        project,
        max_function_lines=500,
        defines={},
        current_build_only=False,
        source_commit="abc123",
        max_preloaded_functions=6,
        max_preloaded_source_lines=800,
        max_preloaded_constant_definitions=0,
    )

    assert issues == []
    bundle = bundles[0]
    assert bundle["argumentComparison"]["argumentPositionMapping"][1] == {
        "candidatePosition": 1,
        "candidateExpression": "MODE",
        "comparatorPosition": 1,
        "comparatorExpression": "MODE",
    }
    assert bundle["sameTranslationUnitStructuralEquivalence"]["eligible"] is True
    assert (
        bundle["agentContext"]["comparison"]["sameTranslationUnitStructuralEquivalence"]["eligible"]
        is True
    )
    assert bundle["sourceSlices"][0]["ast"]["directCalls"][0]["callee"] == "Shared"
    assert bundle["agentContext"]["requiredVerdictPolicy"][
        "sameTranslationUnitStructuralEquivalence"
    ]
    assert {item["reason"] for item in bundle["preloadedEvidence"]} == {
        "shared_target",
    }

    minimal_bundles, minimal_issues = build_evidence_bundles(
        overlay,
        candidates,
        project,
        max_function_lines=500,
        defines={},
        current_build_only=False,
        source_commit="abc123",
    )
    assert minimal_issues == []
    assert minimal_bundles[0]["preloadedEvidence"] == []
    assert {item["role"] for item in minimal_bundles[0]["sourceSlices"]} == {
        "candidate",
        "comparator",
    }
    assert bundle["argumentComparison"]["candidateArgumentDependencies"][0] == {
        "position": 0,
        "expression": "value",
        "functionParameters": ["value"],
    }
    toolbox = EvidenceToolbox(project, overlay, max_source_lines=20)
    symbol_result = toolbox.execute("find_symbol_definition", {"symbol": "MODE"})
    assert [item["line"] for item in symbol_result["matches"]] == [1]
    tool_result = toolbox.execute("get_function_source", {"node_id": "comparator"})
    assert tool_result["ok"] is True
    expanded = expand_evidence_bundle(
        bundle,
        [
            {
                "name": "get_function_source",
                "arguments": {"node_id": "comparator"},
                "result": tool_result,
            }
        ],
    )
    assert expanded["evidenceBundleHash"] != bundle["evidenceBundleHash"]
    assert len(expanded["allowedEvidenceRefs"]) == len(bundle["allowedEvidenceRefs"]) + 1
    request = build_agent_request(expanded)
    assert len(request["approvedSourceEvidence"]) == len(expanded["allowedEvidenceRefs"])

    primary = [item for item in request["approvedSourceEvidence"] if item["role"] != "supplemental"]
    raw_decision = {
        "decision": "not_equivalent",
        "witness": [
            {
                "category": "observable_difference",
                "claim": "The functions differ.",
                "citations": [
                    {
                        "refId": item["refId"],
                        "startLine": item["startLine"],
                        "endLine": item["endLine"],
                    }
                    for item in primary
                ],
            }
        ],
        "evidenceRefs": [item["refId"] for item in primary],
        "missingEvidence": [],
    }
    validation = validate_decision(request, bind_decision(raw_decision, request))
    assert "structural_equivalence_verdict_mismatch" in {
        item["code"] for item in validation["errors"]
    }


def test_constant_identifiers_fall_back_to_argument_expressions() -> None:
    assert _constant_identifiers([{"arguments": [{"expression": "MODE", "identifiers": []}]}]) == {
        "MODE"
    }


def test_tool_definitions_explain_parameters_and_usage() -> None:
    assert {item["name"] for item in TOOL_DEFINITIONS} == {
        "get_function_source",
        "get_callees",
        "get_callers",
        "find_symbol_definition",
    }
    for definition in TOOL_DEFINITIONS:
        parameters = definition["parameters"]
        assert definition["strict"] is True
        assert parameters["additionalProperties"] is False
        parameter = parameters["required"][0]
        assert parameters["properties"][parameter]["description"]
        assert definition["description"]


def test_toolbox_rejects_missing_or_extra_arguments(tmp_path: Path) -> None:
    overlay = OverlayGraph(
        nodes={},
        edges=[],
        test_instances=[],
        fixture_classes=[],
        api_nodes=[],
        diagnostics=[],
    )
    toolbox = EvidenceToolbox(tmp_path, overlay, max_source_lines=20)

    missing = toolbox.execute("get_callees", {})
    extra = toolbox.execute("get_callers", {"node_id": "node", "depth": 2})
    unknown = toolbox.execute("run_shell", {"command": "dir"})

    assert missing["error"] == "invalid_arguments"
    assert extra["unexpectedParameters"] == ["depth"]
    assert unknown["error"] == "tool_not_allowed"


def test_symbol_search_falls_back_when_ripgrep_is_unavailable(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "constants.h").write_text("#define MODE_SECURE 7\n", encoding="utf-8")
    overlay = OverlayGraph(
        nodes={},
        edges=[],
        test_instances=[],
        fixture_classes=[],
        api_nodes=[],
        diagnostics=[],
    )
    monkeypatch.setattr(evidence_tools.shutil, "which", lambda executable: None)

    result = EvidenceToolbox(tmp_path, overlay, max_source_lines=20).execute(
        "find_symbol_definition", {"symbol": "MODE_SECURE"}
    )

    assert result["ok"] is True
    assert result["resultCount"] == 1
    assert result["matches"][0]["line"] == 1
