# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from pathlib import Path

import pytest

from codecoverage_agent.intake import ChangeImpact, IntakeState, PlanFreshnessService
from tests.support import IntakeHarness


@pytest.fixture
def context(tmp_path):
    harness = IntakeHarness(tmp_path)
    frozen = harness.confirm(harness.review(harness.index()))
    return harness, frozen, PlanFreshnessService(harness.database, harness.workflow)


def test_exact_inputs_reuse_without_a_git_repository(context):
    harness, frozen, service = context
    assert service.assess(frozen.run_id).impact == ChangeImpact.REUSABLE
    (harness.build() / "README.md").write_text("Documentation changed")
    assert service.start_followup(frozen.run_id, "other").intake is None


def test_source_changes_create_fresh_indexing_without_mutating_history(context):
    harness, frozen, service = context
    (harness.build() / "src/socket.c").write_text("int changed;\n")
    next_run = service.start_followup(frozen.run_id, "other")
    assert next_run.assessment.impact == ChangeImpact.REVIEW
    assert next_run.intake.state == IntakeState.INDEXING
    assert next_run.intake.parent_run_id == frozen.run_id
    assert next_run.intake.profile_id == "other"
    assert next_run.intake.repository_catalog is None
    assert harness.workflow.get(frozen.session_id).frozen_plan == frozen.frozen_plan


def test_another_build_never_changes_freshness_of_this_build(context):
    harness, frozen, service = context
    harness.index("build-b")
    assert service.assess(frozen.run_id).impact == ChangeImpact.REUSABLE


def test_corrupted_snapshot_requires_a_new_intake(context):
    _, frozen, service = context
    Path(frozen.frozen_plan["graph"]["dbPath"]).write_bytes(b"modified")
    result = service.start_followup(frozen.run_id, "owner")
    assert result.assessment.impact == ChangeImpact.INVALID
    assert result.intake.state == IntakeState.PATH_PENDING


def test_missing_test_directory_invalidates_inputs(context):
    harness, frozen, service = context
    path = harness.build() / "tests"
    (path / "socket.cpp").unlink()
    path.rmdir()
    assert service.assess(frozen.run_id).impact == ChangeImpact.INVALID
