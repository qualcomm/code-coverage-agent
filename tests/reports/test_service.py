# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from codecoverage_agent.database import AgentDatabase
from codecoverage_agent.errors import AuthorizationError, InvalidStateTransitionError
from codecoverage_agent.identity import AuthService
from codecoverage_agent.intake import (
    ConfigurePaths,
    ConfirmPlan,
    DefineIntent,
    IntakeRequest,
    IntakeWorkflow,
    PathConfig,
    SessionIntent,
)
from codecoverage_agent.memory import MemoryService
from codecoverage_agent.reports import ReportService, ReportStatus
from tests.support import FakeCodeGraphIndexer


class ReportServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.project_root = root / "project"
        (self.project_root / "src").mkdir(parents=True)
        (self.project_root / "tests").mkdir()
        (self.project_root / "src" / "socket.c").write_text("int x;\n", encoding="utf-8")
        (self.project_root / "tests" / "test_socket.c").write_text("int y;\n", encoding="utf-8")
        self.database = AgentDatabase(root / "agent-data")
        self.auth = AuthService(self.database, password_iterations=1_000)
        self.memory = MemoryService(self.database)
        self.indexer = FakeCodeGraphIndexer()
        self.intake = IntakeWorkflow(self.database, self.memory, self.indexer)
        self.reports = ReportService(self.database)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def frozen_run(self, profile_id: str):
        view = self.intake.start(IntakeRequest(profile_id, "project-1", "Example"))
        view = self.intake.handle(
            view.session_id,
            ConfigurePaths(PathConfig(str(self.project_root), ("src",), ("tests",))),
            view.revision,
            actor_profile_id=profile_id,
        )
        result = self.indexer.index(self.project_root)
        view = self.intake.complete_index(view.session_id, result)
        view = self.intake.handle(
            view.session_id,
            DefineIntent(SessionIntent(headers=("src/public_api.h",))),
            view.revision,
            actor_profile_id=profile_id,
        )
        return self.intake.handle(
            view.session_id,
            ConfirmPlan(),
            view.revision,
            actor_profile_id=profile_id,
        )

    def test_segment_c_claims_a_plan_and_publishes_only_markdown(self) -> None:
        guest = self.auth.open_guest().principal
        frozen = self.frozen_run(guest.profile_id)

        pending = self.reports.request(frozen.run_id, actor_profile_id=guest.profile_id)
        task = self.reports.claim(pending.report_id)
        Path(task.artifact_path).write_text(
            "# API Coverage Report\n\n| API | Result |\n| --- | --- |\n| `ExampleApi_open` | covered |\n",
            encoding="utf-8",
        )
        completed = self.reports.complete(pending.report_id)

        self.assertEqual(ReportStatus.PENDING, pending.status)
        self.assertEqual(
            frozen.frozen_plan["planId"],
            json.loads(Path(task.plan_path).read_text(encoding="utf-8"))["planId"],
        )
        self.assertEqual(ReportStatus.COMPLETED, completed.status)
        self.assertEqual(
            "projects/project-1/runs/" + frozen.run_id + "/report.md", completed.artifact_path
        )
        self.assertIn(
            "ExampleApi_open",
            self.reports.read_markdown(
                completed.report_id,
                actor_profile_ids=(guest.profile_id,),
            ),
        )

    def test_completed_guest_report_can_be_saved_to_an_account_profile(self) -> None:
        guest = self.auth.open_guest().principal
        frozen = self.frozen_run(guest.profile_id)
        pending = self.reports.request(frozen.run_id, actor_profile_id=guest.profile_id)
        task = self.reports.claim(pending.report_id)
        Path(task.artifact_path).write_text("# Report\n", encoding="utf-8")
        self.reports.complete(pending.report_id)
        account = self.auth.register("developer", "a secure password 1").principal

        saved = self.reports.save_to_profile(
            pending.report_id,
            account.profile_id,
            actor_profile_ids=(guest.profile_id, account.profile_id),
        )
        reopened = self.reports.get(
            pending.report_id,
            actor_profile_ids=(account.profile_id,),
            saved_profile_id=account.profile_id,
        )

        self.assertTrue(saved.saved_to_profile)
        self.assertTrue(reopened.saved_to_profile)

    def test_report_access_and_state_transitions_are_enforced(self) -> None:
        owner = self.auth.open_guest().principal
        other = self.auth.open_guest().principal
        frozen = self.frozen_run(owner.profile_id)
        pending = self.reports.request(frozen.run_id, actor_profile_id=owner.profile_id)

        with self.assertRaises(AuthorizationError):
            self.reports.get(pending.report_id, actor_profile_ids=(other.profile_id,))
        with self.assertRaises(InvalidStateTransitionError):
            self.reports.complete(pending.report_id)


if __name__ == "__main__":
    unittest.main()
