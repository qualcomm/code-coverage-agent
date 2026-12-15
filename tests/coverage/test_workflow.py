# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from codecoverage_agent.codegraph import CodeGraphSnapshot
from codecoverage_agent.coverage.workflow import analyze, nodes
from codecoverage_agent.plan import AnalysisPlan


def make_plan(
    project: Path,
    apis: list[dict],
    *,
    output_dir: Path | None = None,
    defines: dict[str, str] | None = None,
    current_build_only: bool = False,
    agent_enabled: bool = False,
) -> AnalysisPlan:
    from tests.support import plan_payload

    plan = AnalysisPlan.model_validate(
        plan_payload(
            project,
            apis,
            test_paths=("unit_tests",),
            defines=defines,
            current_build_only=current_build_only,
        )
    )
    return plan.model_copy(
        update={
            "output_dir": output_dir or project / "output",
            "agent": plan.agent.model_copy(update={"enabled": agent_enabled}),
        }
    )


def test_workflow_rejects_an_unresolved_api_denominator(tmp_path: Path) -> None:
    plan = make_plan(
        tmp_path,
        [{"nodeId": "missing", "qualifiedName": "Missing::api"}],
    )

    with pytest.raises(ValueError, match="API denominator resolution failed"):
        nodes.build_overlay_node(
            {"plan": plan, "codegraph": CodeGraphSnapshot(nodes=[], edges=[]), "ast_files": []}
        )


def create_codegraph(path: Path) -> None:
    path.parent.mkdir(parents=True)
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE nodes(
          id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT,
          file_path TEXT, language TEXT, start_line INTEGER, end_line INTEGER,
          start_column INTEGER, end_column INTEGER, signature TEXT
        );
        CREATE TABLE edges(
          id INTEGER PRIMARY KEY, source TEXT, target TEXT, kind TEXT,
          line INTEGER, col INTEGER, provenance TEXT, metadata TEXT
        );
        """
    )
    connection.executemany(
        "INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                "test-body",
                "function",
                "TEST",
                "Sample.Connect",
                "unit_tests/sample.cpp",
                "cpp",
                2,
                4,
                1,
                2,
                None,
            ),
            (
                "api-connect",
                "function",
                "ExampleApi_connect",
                "ExampleApi_connect",
                "src/api.cpp",
                "cpp",
                1,
                3,
                1,
                2,
                "int ExampleApi_connect()",
            ),
            (
                "api-release",
                "function",
                "ExampleApi_release",
                "ExampleApi_release",
                "src/api.cpp",
                "cpp",
                5,
                7,
                1,
                2,
                "void ExampleApi_release()",
            ),
        ],
    )
    connection.execute(
        "INSERT INTO edges VALUES(1, 'test-body', 'api-connect', 'calls', 3, 3, 'scip', NULL)"
    )
    connection.commit()
    connection.close()


@pytest.mark.parametrize("test_count", [1, 2])
def test_pipeline_writes_coverage_report(tmp_path: Path, test_count: int) -> None:
    project = tmp_path / "project"
    test_dir = project / "unit_tests"
    source_dir = project / "src"
    test_dir.mkdir(parents=True)
    source_dir.mkdir(parents=True)
    (test_dir / "sample.cpp").write_text(
        "#include <gtest/gtest.h>\nTEST(Sample, Connect) {\n  ExampleApi_connect();\n}\n",
        encoding="utf-8",
    )
    (source_dir / "api.cpp").write_text(
        "int ExampleApi_connect() {\n  return 0;\n}\n\nvoid ExampleApi_release() {\n}\n",
        encoding="utf-8",
    )
    db_path = project / ".codegraph" / "codegraph.db"
    create_codegraph(db_path)
    if test_count == 2:
        with (test_dir / "sample.cpp").open("a", encoding="utf-8") as stream:
            stream.write("TEST(Sample, Reconnect) {\n  ExampleApi_connect();\n}\n")
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                "INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "test-body-2",
                    "function",
                    "TEST",
                    "Sample.Reconnect",
                    "unit_tests/sample.cpp",
                    "cpp",
                    5,
                    7,
                    1,
                    2,
                    None,
                ),
            )
            connection.execute(
                "INSERT INTO edges VALUES(2, 'test-body-2', 'api-connect', 'calls', 6, 3, 'scip', NULL)"
            )
    plan = make_plan(
        project,
        [
            {
                "nodeId": "api-connect",
                "name": "ExampleApi_connect",
                "qualifiedName": "ExampleApi_connect",
            },
            {
                "nodeId": "api-release",
                "name": "ExampleApi_release",
                "qualifiedName": "ExampleApi_release",
            },
        ],
        output_dir=tmp_path / "output",
    )
    state = analyze(plan)
    report = state["report"]
    classifications = {item.api_name: item for item in report.classifications}
    assert classifications["ExampleApi_connect"].coverage == "covered"
    assert classifications["ExampleApi_connect"].relation == "direct"
    assert classifications["ExampleApi_release"].coverage == "not_covered"
    assert report.test_entry_paths_complete is True
    assert len(classifications["ExampleApi_connect"].test_entry_paths) == test_count
    assert classifications["ExampleApi_connect"].test_entry_count == test_count
    assert classifications["ExampleApi_release"].test_entry_paths == []
    assert classifications["ExampleApi_release"].test_entry_count == 0
    assert (plan.output_dir / "coverage.json").is_file()
    assert not (plan.output_dir / "api-coverage-report.md").exists()
    payload = json.loads((plan.output_dir / "coverage.json").read_text())
    assert payload["test_entry_paths_complete"] is True
    assert len(payload["classifications"][0]["test_entry_paths"]) == test_count
    from codecoverage_agent.reports.generator import generate_markdown

    markdown = generate_markdown(
        run_id="fixture-run", plan=plan, coverage=(plan.output_dir / "coverage.json").read_bytes()
    )
    assert "## API coverage detail" in markdown
    assert markdown.count("#### Test entry:") == test_count
    task_database = plan.output_dir / "wrapper_tasks.sqlite3"
    assert task_database.is_file()
    with sqlite3.connect(task_database) as connection:
        assert (
            connection.execute("SELECT status FROM adjudication_runs").fetchone()[0] == "completed"
        )
    assert state["trace"] == [
        "validate_plan",
        "parse_gtests",
        "load_codegraph",
        "build_overlay",
        "run_bfs",
        "find_wrapper_candidates",
        "build_evidence",
        "adjudicate_wrappers",
        "aggregate",
        "write_outputs",
    ]


def test_adjudication_node_returns_tool_expanded_evidence(tmp_path: Path, monkeypatch) -> None:
    plan = make_plan(
        tmp_path,
        [{"nodeId": "api-connect", "name": "ExampleApi_connect"}],
        output_dir=tmp_path / "output",
        agent_enabled=True,
    )
    identity = {
        "candidateApiNodeId": "candidate",
        "comparatorApiNodeId": "comparator",
        "sharedTargetNodeId": "shared",
    }
    base_bundle = {**identity, "kind": "base"}
    expanded_bundle = {**identity, "kind": "expanded"}
    final_result = {**identity, "decision": "equivalent"}

    class FakeToolbox:
        def __init__(self, *args, **kwargs):
            pass

    monkeypatch.setattr(nodes, "EvidenceToolbox", FakeToolbox)
    monkeypatch.setattr(
        nodes,
        "adjudicate_bundles",
        lambda *args, **kwargs: [{**final_result, "_evidenceBundle": expanded_bundle}],
    )
    output = nodes.adjudicate_wrappers_node(
        {
            "plan": plan,
            "overlay": object(),
            "evidence_bundles": [base_bundle],
        }
    )

    assert output["evidence_bundles"] == [expanded_bundle]
    assert output["agent_results"] == [final_result]
    assert output["trace"] == ["adjudicate_wrappers"]


def test_current_build_only_excludes_inactive_codegraph_edges(tmp_path: Path) -> None:
    project = tmp_path / "project"
    test_dir = project / "unit_tests"
    test_dir.mkdir(parents=True)
    source = (
        "#include <gtest/gtest.h>\n"
        "TEST(Sample, SelectBuild) {\n"
        "#ifdef FEATURE_SECURE\n"
        "  ApiSecure();\n"
        "#else\n"
        "  ApiNormal();\n"
        "#endif\n"
        "}\n"
    )
    (test_dir / "build.cpp").write_text(source, encoding="utf-8")
    db_path = project / ".codegraph" / "codegraph.db"
    db_path.parent.mkdir(parents=True)
    connection = sqlite3.connect(db_path)
    connection.executescript(
        """
        CREATE TABLE nodes(
          id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT,
          file_path TEXT, language TEXT, start_line INTEGER, end_line INTEGER,
          start_column INTEGER, end_column INTEGER, signature TEXT
        );
        CREATE TABLE edges(
          id INTEGER PRIMARY KEY, source TEXT, target TEXT, kind TEXT,
          line INTEGER, col INTEGER, provenance TEXT, metadata TEXT
        );
        """
    )
    connection.executemany(
        "INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                "body",
                "function",
                "TEST",
                "Sample.SelectBuild",
                "unit_tests/build.cpp",
                "cpp",
                2,
                8,
                1,
                1,
                None,
            ),
            (
                "secure",
                "function",
                "ApiSecure",
                "ApiSecure",
                "src/api.cpp",
                "cpp",
                1,
                2,
                1,
                1,
                None,
            ),
            (
                "normal",
                "function",
                "ApiNormal",
                "ApiNormal",
                "src/api.cpp",
                "cpp",
                3,
                4,
                1,
                1,
                None,
            ),
        ],
    )
    connection.executemany(
        "INSERT INTO edges VALUES(?,?,?,?,?,?,?,?)",
        [
            (1, "body", "secure", "calls", 4, 3, "scip", None),
            (2, "body", "normal", "calls", 6, 3, "scip", None),
        ],
    )
    connection.commit()
    connection.close()

    plan = make_plan(
        project,
        [
            {"nodeId": "secure", "name": "ApiSecure"},
            {"nodeId": "normal", "name": "ApiNormal"},
        ],
        defines={"FEATURE_SECURE": "1"},
        current_build_only=True,
        output_dir=tmp_path / "output",
    )
    state = analyze(plan)
    classifications = {item.api_name: item for item in state["report"].classifications}

    assert classifications["ApiSecure"].coverage == "covered"
    assert classifications["ApiNormal"].coverage == "not_covered"
    assert state["report"].summary["excludedInactiveBuildEdges"] == 1

    all_branches_plan = plan.model_copy(
        update={
            "analysis_options": plan.analysis_options.model_copy(
                update={"current_build_only": False}
            ),
            "output_dir": tmp_path / "all-output",
        }
    )
    from codecoverage_agent.plan import seal_plan

    sealed = seal_plan(all_branches_plan.model_dump(mode="json", by_alias=True))
    all_branches_plan = sealed.model_copy(update={"output_dir": all_branches_plan.output_dir})
    all_branches_state = analyze(all_branches_plan)
    all_classifications = {
        item.api_name: item for item in all_branches_state["report"].classifications
    }
    assert all_classifications["ApiSecure"].coverage == "covered"
    assert all_classifications["ApiNormal"].coverage == "covered"
    assert all_branches_state["report"].summary["includedInactiveBuildEdges"] == 1
