# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import shutil
from pathlib import Path

from codecoverage_agent.coverage.workflow import analyze
from codecoverage_agent.intake.bridges import find_bridges
from codecoverage_agent.plan import AnalysisPlan
from codecoverage_agent.snapshots import freeze_graph
from tests.e2e.manifest_indexer import ManifestCodeGraphIndexer, load_manifest, manifest_drift
from tests.support import plan_payload

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "xlang_project"
EXPECTED = {
    "Xl_open": "covered",
    "Xl_close": "covered",
    "Xl_digest_finish": "covered",
    "Xl_reset": "covered",
    "Xl_status": "not_covered",
    "Xl_flush": "not_covered",
}


def run_analysis(tmp_path: Path, *, with_bridges: bool = True) -> dict:
    root = tmp_path / "xlang_project"
    shutil.copytree(FIXTURE, root)
    result = ManifestCodeGraphIndexer().index(root)
    database = Path(result.db_path)
    bridges = find_bridges(database, root, result.source_files) if with_bridges else ()
    _, snapshot, _ = freeze_graph(database, tmp_path / "data", root, result.source_files, bridges)
    ids = {
        node["name"]: node["id"] for node in load_manifest(root)["nodes"] if node["language"] == "c"
    }
    apis = [{"nodeId": ids[name], "name": name, "qualifiedName": name} for name in EXPECTED]
    plan = AnalysisPlan.model_validate(plan_payload(root, apis, graph=snapshot))
    plan = plan.model_copy(
        update={
            "output_dir": tmp_path / "output",
            "agent": plan.agent.model_copy(update={"enabled": False}),
        }
    )
    return analyze(plan)


def by_name(state: dict) -> dict:
    return {item.api_name.split("(")[0]: item for item in state["report"].classifications}


def bridges_on(item) -> list[str]:
    return [
        step.incoming_edge["bridge"]
        for step in item.call_chain
        if step.incoming_edge and step.incoming_edge.get("bridge")
    ]


def test_manifest_spans_match_sources():
    assert manifest_drift(FIXTURE) == []


def test_tests_in_other_languages_reach_c_apis(tmp_path: Path):
    state = run_analysis(tmp_path)
    results = by_name(state)
    assert {name: results[name].coverage for name in EXPECTED} == EXPECTED

    opened = results["Xl_open"]
    assert [step.node_id for step in opened.call_chain] == [
        "java:test_opens",
        "java:open",
        "java:native_open",
        "c:jni_open",
        "c:xl_open",
    ]
    jni = opened.call_chain[3].incoming_edge
    assert jni["provenance"] == "bridge/jni"
    assert jni["confidence"] == "exact"
    assert jni["evidence"] == "src/jni/native_bridge.c:6"

    assert bridges_on(results["Xl_close"]) == ["rust-extern"]
    assert bridges_on(results["Xl_reset"]) == ["cpython"]
    # C calls a Rust export, which calls back into C.
    assert bridges_on(results["Xl_digest_finish"]) == ["rust-export", "rust-extern"]

    summary = state["report"].summary
    assert summary["crossLanguageEdges"] == {"exact": 6, "probable": 1}
    assert summary["apisReachedViaBridge"] == 4
    assert summary["possibleCrossLanguagePaths"] == 1


def test_probable_link_is_noted_but_never_counted(tmp_path: Path):
    results = by_name(run_analysis(tmp_path))
    status = results["Xl_status"]
    assert status.coverage == "not_covered"
    assert status.call_chain == []
    assert status.possible_cross_language_path == {
        "bridge": "subprocess-java",
        "evidence": "tests/python/cli_check.py:8",
        "fromFunction": "cli_check.test_cli_status",
        "viaFunction": "com.example.xlang.Cli.main",
    }


def test_same_name_in_another_language_is_not_joined(tmp_path: Path):
    flush = by_name(run_analysis(tmp_path))["Xl_flush"]
    # The Rust test calls its own ``Xl_flush``; nothing declares the C one to Rust.
    assert flush.coverage == "not_covered"
    assert flush.possible_cross_language_path is None


def test_snapshot_without_links_keeps_languages_apart(tmp_path: Path):
    state = run_analysis(tmp_path, with_bridges=False)
    results = by_name(state)
    assert {name for name in EXPECTED if results[name].coverage == "covered"} == set()
    assert state["report"].summary["crossLanguageEdges"] == {"exact": 0, "probable": 0}
