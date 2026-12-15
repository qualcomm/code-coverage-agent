# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from codecoverage_agent.database import AgentDatabase
from codecoverage_agent.intake import (
    ConfigurePaths,
    ConfirmPlan,
    DefineIntent,
    IndexJobService,
    IntakeRequest,
    IntakeState,
    IntakeWorkflow,
    PathConfig,
    SessionIntent,
)
from codecoverage_agent.memory import MemoryKind, MemoryObservation, MemoryService, SignalKind
from codecoverage_agent.serialization import utc_now
from tests.support import BACKGROUND_TIMEOUT, FakeCodeGraphIndexer


class IntakeContractTests(unittest.TestCase):
    """Cross-module red lines that every Intake increment must preserve."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.project_root = root / "project"
        (self.project_root / "src").mkdir(parents=True)
        (self.project_root / "tests").mkdir()
        (self.project_root / "src" / "socket.c").write_text("int x;\n", encoding="utf-8")
        (self.project_root / "tests" / "test_socket.c").write_text("int y;\n", encoding="utf-8")
        self.database = AgentDatabase(root / "agent-data")
        self.database.initialize()
        self.memory = MemoryService(self.database)
        self.workflow = IntakeWorkflow(self.database, self.memory, FakeCodeGraphIndexer())
        self.index_jobs = IndexJobService(
            self.database,
            self.workflow,
            self.workflow.indexer,
        )

    def tearDown(self) -> None:
        self.index_jobs.close()
        self.temporary.cleanup()

    def _start(self):
        return self.workflow.start(
            IntakeRequest(
                profile_id="profile-a",
                project_id="project-1",
                project_name="Example Project",
            )
        )

    def _configure(self, view):
        indexing = self.workflow.handle(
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
            configured = self.workflow.get(indexing.session_id)
            if configured.state == IntakeState.CLARIFYING:
                return configured
            time.sleep(0.01)
        self.fail("CodeGraph job did not finish")

    def _define(self, view):
        return self.workflow.handle(
            view.session_id,
            DefineIntent(SessionIntent(headers=("src/public_api.h",))),
            view.revision,
        )

    def test_unconfirmed_intake_does_not_write_long_term_memory(self) -> None:
        planned = self._define(self._configure(self._start()))

        context = self.memory.context("profile-a", "project-1")

        self.assertEqual({}, context.confirmed_project)
        self.assertIsNotNone(planned.plan_preview)

    def test_frozen_plan_has_structure_not_personal_memory_or_raw_chat(self) -> None:
        self.memory.record(
            [
                MemoryObservation(
                    observation_id="personal-report-style",
                    profile_id="profile-a",
                    project_id=None,
                    kind=MemoryKind.REPORT_PREFERENCE,
                    key="detail",
                    value={"style": "very-detailed-personal-preference"},
                    signal=SignalKind.HARD,
                    source_type="explicit-preference",
                    source_id="test",
                    observed_at=utc_now(),
                )
            ]
        )
        preview = self._define(self._configure(self._start()))
        frozen = self.workflow.handle(
            preview.session_id, ConfirmPlan(), preview.revision
        ).frozen_plan
        encoded = json.dumps(frozen, ensure_ascii=False, sort_keys=True)

        self.assertIn("ExampleApi_", encoded)
        self.assertNotIn("very-detailed-personal-preference", encoded)
        self.assertNotIn("rawChat", encoded)
        self.assertNotIn("conversation", encoded.lower())
        self.assertEqual("plan/2.0", frozen["schemaVersion"])

    def test_persistence_schema_has_no_raw_chat_column(self) -> None:
        connection = sqlite3.connect(self.database.db_path)
        try:
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(intake_sessions)").fetchall()
            }
        finally:
            connection.close()

        self.assertFalse({"raw_chat", "conversation", "chat_history"}.intersection(columns))


if __name__ == "__main__":
    unittest.main()
