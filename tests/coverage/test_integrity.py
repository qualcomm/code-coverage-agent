# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from codecoverage_agent.coverage import CoverageAnalysisService
from codecoverage_agent.coverage.workflow import nodes
from codecoverage_agent.intake.codegraph import CODEGRAPH_VERSION
from codecoverage_agent.plan import AnalysisPlan
from tests.support import IntakeHarness


@pytest.fixture
def confirmed(tmp_path):
    harness = IntakeHarness(tmp_path)
    view = harness.confirm(harness.review(harness.index()))
    return harness, view


def execute(harness, view):
    service = CoverageAnalysisService(harness.database)
    try:
        return service.execute(view.run_id, actor_profile_id="owner")
    finally:
        service.close()


def test_modified_denominator_is_rejected_before_running(confirmed):
    harness, view = confirmed
    with harness.database.connect() as connection:
        row = connection.execute(
            "SELECT plan_path FROM runs WHERE run_id=?", (view.run_id,)
        ).fetchone()
    path = Path(row["plan_path"])
    payload = json.loads(path.read_text())
    payload["target"]["apis"] = payload["target"]["apis"][:1]
    path.write_text(json.dumps(payload))
    result = execute(harness, view)
    assert result.status == "failed"
    assert "hash" in result.error
    assert result.coverage_path is None


def test_resealed_plan_still_has_to_match_the_run_confirmation(confirmed):
    from codecoverage_agent.plan import seal_plan

    harness, view = confirmed
    payload = view.frozen_plan.copy()
    payload["target"] = {**payload["target"], "apis": payload["target"]["apis"][:1]}
    forged = seal_plan(payload)
    with harness.database.connect() as connection:
        path = connection.execute(
            "SELECT plan_path FROM runs WHERE run_id=?", (view.run_id,)
        ).fetchone()[0]
    Path(path).write_text(forged.model_dump_json(by_alias=True))
    result = execute(harness, view)
    assert result.status == "failed"
    assert "Run confirmation" in result.error


@pytest.mark.parametrize(
    "path,action",
    [("tests/socket.cpp", "edit"), ("tests/new.cpp", "edit"), ("src/socket.c", "delete")],
)
def test_changed_source_inputs_cannot_produce_coverage(confirmed, path, action):
    harness, view = confirmed
    file = harness.build() / path
    file.unlink() if action == "delete" else file.write_text("TEST(New, Changed) {}\n")
    result = execute(harness, view)
    assert result.status == "failed"
    assert "Source inputs changed" in result.error
    assert result.coverage_path is None


def test_edit_during_analysis_prevents_publication(confirmed):
    harness, view = confirmed
    original = nodes.parse_gtest_sources

    def change_after_read(*args, **kwargs):
        parsed = original(*args, **kwargs)
        (harness.build() / "tests/socket.cpp").write_text("TEST(Socket, Changed) {}\n")
        return parsed

    with patch.object(nodes, "parse_gtest_sources", side_effect=change_after_read):
        result = execute(harness, view)
    assert result.status == "failed"
    assert "Source inputs changed" in result.error
    assert not (Path(result.plan_path).parent / "coverage.json").exists()


def test_source_check_runs_while_the_tests_parse(confirmed):
    harness, view = confirmed
    parsing = threading.Event()
    original_verify, original_parse = nodes.verify_sources, nodes.parse_gtest_sources
    checks: list[bool] = []

    def verify(*args, **kwargs):
        checks.append(parsing.wait(timeout=10))  # Only true when the parse started meanwhile.
        return original_verify(*args, **kwargs)

    def parse(*args, **kwargs):
        parsing.set()
        return original_parse(*args, **kwargs)

    with (
        patch.object(nodes, "verify_sources", side_effect=verify),
        patch.object(nodes, "parse_gtest_sources", side_effect=parse),
    ):
        result = execute(harness, view)
    assert result.status == "completed", result.error
    assert checks[0] is True
    assert result.report["workflow_trace"][:2] == ["validate_plan", "parse_gtests"]


def test_changed_sources_are_reported_over_a_parse_failure(confirmed):
    harness, view = confirmed
    (harness.build() / "tests/socket.cpp").write_text("TEST(Socket, Changed) {}\n")
    with patch.object(nodes, "parse_gtest_sources", side_effect=RuntimeError("parser broke")):
        result = execute(harness, view)
    assert result.status == "failed"
    assert "Source inputs changed" in result.error


def test_parse_failure_with_unchanged_sources_is_reported(confirmed):
    harness, view = confirmed
    with patch.object(nodes, "parse_gtest_sources", side_effect=RuntimeError("parser broke")):
        result = execute(harness, view)
    assert result.status == "failed"
    assert "parser broke" in result.error


def test_corrupted_graph_is_rejected(confirmed):
    harness, view = confirmed
    Path(view.frozen_plan["graph"]["dbPath"]).write_bytes(b"modified graph")
    result = execute(harness, view)
    assert result.status == "failed"
    assert "CodeGraph hash" in result.error


def test_result_identifies_the_exact_confirmed_plan_and_snapshot(confirmed):
    harness, view = confirmed
    result = execute(harness, view)
    assert result.status == "completed", result.error
    assert result.report["plan_id"] == view.frozen_plan["planId"]
    assert result.report["plan_hash"] == view.frozen_plan["confirmation"]["planHash"]
    assert result.report["snapshot_id"] == view.frozen_plan["graph"]["snapshotId"]
    assert view.frozen_plan["graph"]["codegraphVersion"] == CODEGRAPH_VERSION
    assert result.report["codegraph_version"] == CODEGRAPH_VERSION
    assert {row["api_node_id"] for row in result.report["classifications"]} == {"node-0", "node-1"}
    Path(result.coverage_path).write_text("{}")
    service = CoverageAnalysisService(harness.database)
    try:
        with pytest.raises(ValueError, match="Coverage artifact"):
            service.get(view.run_id)
        Path(result.coverage_path).unlink()
        with pytest.raises(FileNotFoundError, match="coverage artifact is missing"):
            service.get(view.run_id)
    finally:
        service.close()


def test_runtime_settings_do_not_change_the_confirmation_hash(confirmed):
    _, view = confirmed
    plan = AnalysisPlan.model_validate(view.frozen_plan)
    configured = plan.model_copy(
        update={
            "output_dir": Path("elsewhere"),
            "agent": plan.agent.model_copy(update={"enabled": True}),
        }
    )
    configured.verify_integrity()
    assert configured.digest() == plan.digest()


def test_plan_rejects_legacy_selection_and_unknown_fields(confirmed):
    _, view = confirmed
    payload = json.loads(json.dumps(view.frozen_plan))
    payload["target"]["apiCategory"] = {"patterns": ["ExampleApi_"]}
    with pytest.raises(ValueError, match="Extra inputs"):
        AnalysisPlan.model_validate(payload)
