# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import shutil
from pathlib import Path

from codecoverage_agent.coverage.workflow import analyze
from codecoverage_agent.plan import AnalysisPlan
from tests.e2e.manifest_indexer import ManifestCodeGraphIndexer, load_manifest, manifest_drift
from tests.support import plan_payload

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "mixed_test_project"
EXPECTED = {
    "Mixed_a": ("covered", "direct"),
    "Mixed_b": ("covered", "direct"),
    "Mixed_c": ("covered", "direct"),
    "Mixed_d": ("covered", "direct"),
    "Mixed_e": ("not_covered", None),
    "Mixed_f": ("not_covered", None),
    "Mixed_g": ("not_covered", None),
}


def run_analysis(tmp_path: Path) -> dict:
    root = tmp_path / "mixed_test_project"
    shutil.copytree(FIXTURE, root)
    ManifestCodeGraphIndexer().index(root)
    nodes = {node["name"]: node for node in load_manifest(root)["nodes"]}
    apis = [{"nodeId": nodes[name]["id"], "name": name, "qualifiedName": name} for name in EXPECTED]
    plan = AnalysisPlan.model_validate(plan_payload(root, apis, test_paths=("tests",)))
    plan = plan.model_copy(
        update={
            "output_dir": tmp_path / "output",
            "agent": plan.agent.model_copy(update={"enabled": False}),
        }
    )
    return analyze(plan)


def test_manifest_spans_match_sources():
    assert manifest_drift(FIXTURE) == []


def test_any_test_code_is_a_starting_point(tmp_path: Path):
    state = run_analysis(tmp_path)
    results = {item.api_name.split("(")[0]: item for item in state["report"].classifications}
    assert {name: (results[name].coverage, results[name].relation) for name in EXPECTED} == (
        EXPECTED
    )
    # The first step of a covered chain is the test code itself.
    assert [step.label for step in results["Mixed_a"].call_chain] == ["main", "Mixed_a"]
    assert results["Mixed_b"].call_chain[0].node_id == "fn:test_b"
    assert state["report"].summary["testEntryPoints"] == {
        "googletest": 2,
        "function": 2,
        "file": 0,
    }
