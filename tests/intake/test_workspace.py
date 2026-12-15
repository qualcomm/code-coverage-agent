# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from codecoverage_agent.database import AgentDatabase
from codecoverage_agent.errors import AuthorizationError, InvalidStateTransitionError
from codecoverage_agent.intake import (
    ConfigurePaths,
    ConfirmPlan,
    DefineIntent,
    IndexJobService,
    IndexJobState,
    IntakeRequest,
    IntakeState,
    IntakeWorkflow,
    IntakeWorkspace,
    PathConfig,
    SessionIntent,
)
from codecoverage_agent.memory import MemoryService
from codecoverage_agent.serialization import jsonable
from tests.support import BACKGROUND_TIMEOUT, FakeCodeGraphIndexer


class IntakeWorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.project_root = root / "project"
        (self.project_root / "src").mkdir(parents=True)
        (self.project_root / "tests").mkdir()
        (self.project_root / "src" / "socket.c").write_text("int x;\n", encoding="utf-8")
        (self.project_root / "tests" / "test_socket.c").write_text("int y;\n", encoding="utf-8")
        self.database = AgentDatabase(root / "agent-data")
        self.memory = MemoryService(self.database)
        self.indexer = FakeCodeGraphIndexer()
        self.intake = IntakeWorkflow(self.database, self.memory, self.indexer)
        self.index_jobs = IndexJobService(
            self.database,
            self.intake,
            self.indexer,
        )
        self.workspace = IntakeWorkspace(self.database, self.intake)

    def tearDown(self) -> None:
        self.index_jobs.close()
        self.temporary.cleanup()

    def start(self, profile_id: str, project_id: str, project_name: str):
        return self.intake.start(
            IntakeRequest(
                profile_id=profile_id,
                project_id=project_id,
                project_name=project_name,
            )
        )

    def configure(self, view):
        indexing = self.intake.handle(
            view.session_id,
            ConfigurePaths(
                PathConfig(
                    project_root=str(self.project_root),
                    product_paths=("src",),
                    test_paths=("tests",),
                )
            ),
            view.revision,
        )
        self.index_jobs.submit(indexing.session_id, indexing.revision)
        deadline = time.monotonic() + BACKGROUND_TIMEOUT
        while time.monotonic() < deadline:
            configured = self.intake.get(indexing.session_id)
            # The job row is marked finished just after the session moves on;
            # the next configure of the same build root is refused until then.
            job = self.index_jobs.status(indexing.session_id)
            if configured.state == IntakeState.CLARIFYING and job.state == IndexJobState.SUCCEEDED:
                return configured
            time.sleep(0.01)
        self.fail("CodeGraph job did not finish")

    def define(self, view):
        return self.intake.handle(
            view.session_id,
            DefineIntent(SessionIntent(headers=("src/public_api.h",))),
            view.revision,
        )

    def test_lists_only_profile_owned_resumable_sessions_and_shared_projects(self) -> None:
        pending = self.start("profile-a", "project-pending", "Pending Project")
        planned = self.define(
            self.configure(self.start("profile-a", "project-planned", "Planned Project"))
        )
        frozen_preview = self.define(
            self.configure(self.start("profile-a", "project-frozen", "Frozen Project"))
        )
        confirmed = self.intake.handle(
            frozen_preview.session_id,
            ConfirmPlan(),
            frozen_preview.revision,
        )
        self.start("profile-b", "project-other-profile", "Other Profile Project")

        self.assertEqual(IntakeState.CONFIRMED, confirmed.state)
        view = self.workspace.list("profile-a")

        self.assertEqual(
            {pending.session_id, planned.session_id},
            {item.session_id for item in view.resumable_sessions},
        )
        self.assertNotIn(
            confirmed.session_id,
            {item.session_id for item in view.resumable_sessions},
        )
        self.assertEqual(
            ["Planned Project", "Pending Project"],
            [item.project_name for item in view.resumable_sessions],
        )
        projects = {item.project_id: item for item in view.projects}
        self.assertEqual("ready", projects["project-frozen"].graph_status)
        self.assertEqual(confirmed.run_id, projects["project-frozen"].frozen_run_id)
        self.assertIn("project-other-profile", projects)

    def test_resume_enforces_ownership_and_does_not_reopen_frozen_plan(self) -> None:
        resumable = self.configure(self.start("profile-a", "project-a", "A Project"))
        frozen = self.define(
            self.configure(self.start("profile-a", "project-frozen", "Frozen Project"))
        )
        frozen = self.intake.handle(frozen.session_id, ConfirmPlan(), frozen.revision)

        self.assertEqual(
            resumable.session_id,
            self.workspace.resume("profile-a", resumable.session_id).session_id,
        )
        with self.assertRaises(AuthorizationError):
            self.workspace.resume("profile-b", resumable.session_id)
        with self.assertRaises(InvalidStateTransitionError):
            self.workspace.resume("profile-a", frozen.session_id)

    def test_indexing_session_is_visible_for_read_only_progress_recovery(self) -> None:
        pending = self.start("profile-a", "project-indexing", "Indexing Project")
        indexing = self.intake.handle(
            pending.session_id,
            ConfigurePaths(
                PathConfig(
                    project_root=str(self.project_root),
                    product_paths=("src",),
                    test_paths=("tests",),
                )
            ),
            pending.revision,
        )

        workspace = self.workspace.list("profile-a")

        self.assertIn(
            indexing.session_id,
            {item.session_id for item in workspace.resumable_sessions},
        )
        self.assertEqual(
            IntakeState.INDEXING,
            self.workspace.resume("profile-a", indexing.session_id).state,
        )

    def test_workspace_list_and_resume_survive_restart(self) -> None:
        planned = self.define(self.configure(self.start("profile-a", "project-a", "A Project")))
        before = self.workspace.list("profile-a")

        restarted_intake = IntakeWorkflow(self.database, self.memory, self.indexer)
        restarted = IntakeWorkspace(self.database, restarted_intake)

        self.assertEqual(jsonable(before), jsonable(restarted.list("profile-a")))
        self.assertEqual(
            planned.revision,
            restarted.resume("profile-a", planned.session_id).revision,
        )


if __name__ == "__main__":
    unittest.main()
