# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from pathlib import Path
from unittest.mock import patch

import pytest

from codecoverage_agent.artifacts import sha256_file
from codecoverage_agent.errors import (
    AuthorizationError,
    ConcurrentModificationError,
    InvalidStateTransitionError,
    PathValidationError,
    PlanBlockedError,
    ProjectIndexBusyError,
)
from codecoverage_agent.intake import (
    ConfigurePaths,
    ConfirmPlan,
    IntakeRequest,
    IntakeState,
    IntakeWorkflow,
    PathConfig,
)
from codecoverage_agent.plan import AnalysisPlan
from tests.support import IntakeHarness


@pytest.fixture
def harness(tmp_path):
    return IntakeHarness(tmp_path)


def test_freezes_exact_targets_and_records_only_confirmed_memory(harness):
    view = harness.review(harness.index())
    assert not harness.memory.context("owner", "project").confirmed_project
    assert view.state == IntakeState.PLAN_REVIEW
    assert view.plan_preview["target"]["headers"] == ["src/public_api.h"]
    frozen = harness.confirm(view)
    plan = AnalysisPlan.model_validate(frozen.frozen_plan)
    plan.verify_integrity()
    assert {api.node_id for api in plan.api_targets} == {"node-0", "node-1"}
    assert harness.memory.context("owner", "project").confirmed_project["headers"] == [
        "src/public_api.h"
    ]
    assert frozen.state == IntakeState.CONFIRMED


def test_overlapping_build_sessions_never_mix_graph_and_source(harness):
    first = harness.index("build-a")
    harness.indexer.symbols = (("Other_open", "src/other.c", True),)
    second = harness.index("build-b")
    first = harness.confirm(harness.review(first))
    second = harness.confirm(harness.review(second))
    assert first.frozen_plan["source"]["buildRoot"] == str(harness.build("build-a"))
    assert second.frozen_plan["source"]["buildRoot"] == str(harness.build("build-b"))
    assert {item["name"] for item in first.frozen_plan["target"]["apis"]} == {
        "ExampleApi_open",
        "ExampleApi_close",
    }
    assert {item["name"] for item in second.frozen_plan["target"]["apis"]} == {"Other_open"}
    assert first.frozen_plan["graph"]["dbPath"] != second.frozen_plan["graph"]["dbPath"]
    assert (
        harness.workflow.get(first.session_id).repository_catalog
        != harness.workflow.get(second.session_id).repository_catalog
    )


def test_reindexing_keeps_the_previous_graph_immutable(harness):
    frozen = harness.confirm(harness.review(harness.index()))
    graph = frozen.frozen_plan["graph"]
    original = Path(graph["dbPath"]).read_bytes()
    harness.indexer.symbols = (("New_api", "src/new.c", True),)
    harness.index()
    assert Path(graph["dbPath"]).read_bytes() == original
    assert sha256_file(graph["dbPath"]) == graph["dbHash"]


def test_index_lock_follows_build_root_across_projects(harness):
    root = harness.build()
    workflow = harness.workflow
    first = workflow.start(IntakeRequest("owner", "project-one"))
    workflow.handle(
        first.session_id,
        ConfigurePaths(PathConfig(str(root), ("src",), ("tests",))),
        first.revision,
    )
    second = workflow.start(IntakeRequest("other", "project-two"))
    with pytest.raises(ProjectIndexBusyError):
        workflow.handle(
            second.session_id,
            ConfigurePaths(PathConfig(str(root), ("src",), ("tests",))),
            second.revision,
        )
    different = workflow.start(IntakeRequest("owner", "project-one"))
    configured = workflow.handle(
        different.session_id,
        ConfigurePaths(PathConfig(str(harness.build("build-b")), ("src",), ("tests",))),
        different.revision,
    )
    assert configured.state == IntakeState.INDEXING


@pytest.mark.parametrize(
    "contents,expected",
    [
        ("int ExampleApi_open(void);\nclass Broken {\n", "syntax"),
        ("typedef int Number;\n", "no grounded APIs"),
    ],
)
def test_incomplete_headers_block_confirmation_and_explain_why(harness, contents, expected):
    (harness.build() / "src/partial.h").write_text(contents)
    view = harness.review(harness.index(), ("partial.h",))
    assert view.state == IntakeState.CLARIFYING
    assert view.plan_preview["healthCheck"]["status"] == "block"
    assert expected in str(view.plan_preview["healthCheck"]["blockers"])
    with pytest.raises(InvalidStateTransitionError):
        harness.confirm(view)
    with harness.database.transaction(immediate=True) as connection:
        connection.execute(
            "UPDATE intake_sessions SET state='PLAN_REVIEW' WHERE session_id=?", (view.session_id,)
        )
    with pytest.raises(PlanBlockedError):
        harness.confirm(view)


def test_unresolved_declarations_warn_but_the_selected_header_stays_confirmable(harness):
    (harness.build() / "src/partial.h").write_text(
        "int ExampleApi_open(void);\nint Missing_api(void);\n"
    )
    view = harness.review(harness.index(), ("partial.h",))
    health = view.plan_preview["healthCheck"]
    assert view.state == IntakeState.PLAN_REVIEW
    assert health["status"] == "warn"
    assert health["blockers"] == []
    assert health["warnings"] == [
        {
            "code": "UNRESOLVED_DECLARATION",
            "detail": "src/partial.h: Unresolved declaration: Missing_api(void)",
        }
    ]
    assert [api["name"] for api in view.plan_preview["target"]["apis"]] == ["ExampleApi_open"]
    confirmed = harness.confirm(view)
    assert confirmed.frozen_plan["healthCheck"]["warnings"] == health["warnings"]


def test_missing_header_stays_clarifying(harness):
    view = harness.review(harness.index(), ("missing.h",))
    assert view.state == IntakeState.CLARIFYING
    assert not view.plan_preview["target"]["apis"]


@pytest.mark.parametrize("filename", ["src/socket.c", "tests/socket.cpp", "src/new.h"])
def test_source_edits_or_additions_after_review_require_new_intake(harness, filename):
    view = harness.review(harness.index())
    (harness.build() / filename).write_text("int changed;\n")
    with pytest.raises(ValueError, match="Source inputs changed"):
        harness.confirm(view)
    assert harness.workflow.get(view.session_id).state == IntakeState.PLAN_REVIEW


def test_stale_revision_and_wrong_owner_cannot_confirm(harness):
    view = harness.review(harness.index())
    with pytest.raises(ConcurrentModificationError):
        harness.workflow.handle(view.session_id, ConfirmPlan(), view.revision - 1)
    with pytest.raises(AuthorizationError):
        harness.workflow.handle(
            view.session_id, ConfirmPlan(), view.revision, actor_profile_id="other"
        )


def test_constructing_workflow_does_not_recover_success_from_a_leftover_graph(harness):
    root = harness.build()
    harness.indexer.index(root)
    view = harness.workflow.start(IntakeRequest("owner", "project"))
    view = harness.workflow.handle(
        view.session_id, ConfigurePaths(PathConfig(str(root), ("src",), ("tests",))), view.revision
    )
    restarted = IntakeWorkflow(harness.database, harness.memory, harness.indexer)
    assert restarted.get(view.session_id).state == IntakeState.INDEXING
    assert restarted.get(view.session_id).repository_catalog is None


def test_memory_failure_does_not_unfreeze_a_valid_plan(harness):
    view = harness.review(harness.index())
    with patch.object(harness.memory, "record", side_effect=RuntimeError("unavailable")):
        frozen = harness.confirm(view)
    assert frozen.state == IntakeState.CONFIRMED
    assert "Memory" in frozen.warning


@pytest.mark.parametrize(
    "product,test", [("../outside", "tests"), ("src", "../outside"), ("tests", "tests")]
)
def test_invalid_paths_are_rejected(harness, product, test):
    view = harness.workflow.start(IntakeRequest("owner", "project"))
    with pytest.raises(PathValidationError):
        harness.workflow.handle(
            view.session_id,
            ConfigurePaths(PathConfig(str(harness.build()), (product,), (test,))),
            view.revision,
        )


def test_test_subtree_is_excluded_from_header_targets(harness):
    root = harness.build()
    (root / "src/tests").mkdir()
    harness.indexer.symbols = (
        ("ExampleApi_open", "src/socket.c", True),
        ("Test_only", "src/tests/helper.c", True),
    )
    view = harness.workflow.start(IntakeRequest("owner", "project"))
    view = harness.workflow.handle(
        view.session_id,
        ConfigurePaths(PathConfig(str(root), ("src",), ("src/tests",))),
        view.revision,
    )
    view = harness.workflow.complete_index(view.session_id, harness.indexer.index(root))
    view = harness.review(view)
    assert [item["name"] for item in view.plan_preview["target"]["apis"]] == ["ExampleApi_open"]
