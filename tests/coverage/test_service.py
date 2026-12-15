# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from codecoverage_agent.artifacts import sha256_file
from codecoverage_agent.coverage import CoverageAnalysisService
from codecoverage_agent.database import AgentDatabase
from codecoverage_agent.intake import (
    ConfigurePaths,
    ConfirmPlan,
    DefineIntent,
    IntakeRequest,
    IntakeState,
    IntakeWorkflow,
    PathConfig,
    SessionIntent,
)
from codecoverage_agent.leases import WorkerLease
from codecoverage_agent.memory import MemoryService
from tests.support import FakeCodeGraphIndexer


class CoverageAnalysisServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.database = AgentDatabase(self.root / "agent-data")
        self.database.initialize()
        self.database.ensure_profile("profile-1")
        self.database.ensure_project("project-1")
        self.run_dir = self.database.data_dir / "projects" / "project-1" / "runs" / "run-1"
        self.run_dir.mkdir(parents=True)
        self.plan_path = self.run_dir / "plan.json"
        from tests.support import plan_payload

        frozen = plan_payload(self.root, [{"nodeId": "api-open", "name": "Api_open"}])
        self.plan_path.write_text(json.dumps(frozen), encoding="utf-8")
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """INSERT INTO runs(run_id, project_id, initiated_by_profile_id,
                plan_id, plan_hash, plan_path, status, created_at)
                VALUES('run-1', 'project-1', 'profile-1', ?, ?, ?, 'planned', '2026-09-23T00:00:00Z')""",
                (frozen["planId"], frozen["confirmation"]["planHash"], str(self.plan_path)),
            )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_retry_schedules_while_failed_worker_is_still_unwinding(self) -> None:
        from threading import Event

        failed = Event()
        release = Event()
        attempts = []

        class SlowFailureService(CoverageAnalysisService):
            def _execute_claimed(inner, run_id):
                attempts.append(run_id)
                if len(attempts) == 1:
                    with inner.database.transaction(immediate=True) as connection:
                        connection.execute(
                            "UPDATE runs SET status = 'failed' WHERE run_id = ?", (run_id,)
                        )
                    failed.set()
                    release.wait(5)
                else:
                    super()._execute_claimed(run_id)

        def analyzer(plan):
            (plan.output_dir / "coverage.json").write_text('{"summary": {}}', encoding="utf-8")

        service = SlowFailureService(self.database, analyzer=analyzer)
        try:
            service.submit("run-1")
            self.assertTrue(failed.wait(5))
            service.submit("run-1")
        finally:
            release.set()
            service.close()
        self.assertEqual(2, len(attempts))
        self.assertEqual("completed", service.get("run-1").status)

    def test_recovery_reclaims_a_run_only_after_its_owner_is_gone(self) -> None:
        from threading import Event

        entered = Event()
        release = Event()

        def analyzer(plan):
            entered.set()
            release.wait(5)
            (plan.output_dir / "coverage.json").write_text('{"summary": {}}', encoding="utf-8")

        lease = WorkerLease(self.database, "analysis-worker", subject_id="run-1").start()
        owner = CoverageAnalysisService(self.database, analyzer=analyzer, lease=lease)
        other = CoverageAnalysisService(self.database)
        try:
            owner.submit("run-1")
            self.assertTrue(entered.wait(5))
            self.assertEqual(0, other.recover_interrupted())
            self.assertEqual("analyzing", other.get("run-1").status)

            lease.close()
            self.assertEqual(1, other.recover_interrupted())
            release.set()
        finally:
            release.set()
            owner.close()
            other.close()
        # The owner's late result does not overwrite the reclaimed Run.
        reclaimed = other.get("run-1")
        self.assertEqual("failed", reclaimed.status)
        self.assertIn("interrupted", reclaimed.error)

    def test_execute_consumes_frozen_plan_and_persists_report(self) -> None:
        def analyzer(plan):
            self.assertEqual("plan/2.0", plan.schema_version)
            self.assertEqual(self.run_dir.resolve(), plan.output_dir)
            report = {
                "schema_version": "coverage/1.0",
                "summary": {"coverageCategories": {"covered": 1, "not_covered": 0}},
                "classifications": [
                    {"api_name": "Api_open", "coverage": "covered", "wrapper_status": None}
                ],
            }
            (plan.output_dir / "coverage.json").write_text(json.dumps(report), encoding="utf-8")
            return {"report": report}

        service = CoverageAnalysisService(
            self.database, analyzer=analyzer, agent_overrides={"enabled": False}
        )
        try:
            result = service.execute("run-1", actor_profile_id="profile-1")
        finally:
            service.close()

        self.assertEqual("completed", result.status)
        self.assertEqual(1, result.report["summary"]["coverageCategories"]["covered"])
        self.assertIsNotNone(result.report_hash)
        self.assertEqual(str(self.run_dir / "coverage.json"), result.coverage_path)

    def test_failure_is_persisted_and_can_be_retried(self) -> None:
        attempts = 0

        def analyzer(plan):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("synthetic analysis failure")
            (plan.output_dir / "coverage.json").write_text(
                json.dumps(
                    {
                        "schema_version": "coverage/1.0",
                        "summary": {
                            "coverageCategories": {
                                "covered": 0,
                                "not_covered": 1,
                            }
                        },
                        "classifications": [],
                    }
                ),
                encoding="utf-8",
            )

        service = CoverageAnalysisService(self.database, analyzer=analyzer)
        try:
            failed = service.execute("run-1", actor_profile_id="profile-1")
            completed = service.execute("run-1", actor_profile_id="profile-1")
        finally:
            service.close()

        self.assertEqual("failed", failed.status)
        self.assertIn("synthetic analysis failure", failed.error)
        self.assertEqual("completed", completed.status)
        self.assertIsNone(completed.error)
        self.assertEqual(2, attempts)

    def test_completion_hooks_run_once_per_completed_run_and_cannot_fail_it(self) -> None:
        attempts = 0

        def analyzer(plan):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("synthetic analysis failure")
            (plan.output_dir / "coverage.json").write_text('{"summary": {}}', encoding="utf-8")

        seen = []

        def broken(_run_id):
            raise RuntimeError("hook failure")

        service = CoverageAnalysisService(self.database, analyzer=analyzer)
        service.completion_hooks.extend([broken, seen.append])
        try:
            self.assertEqual("failed", service.execute("run-1").status)
            self.assertEqual([], seen)
            with self.assertLogs("codecoverage_agent.coverage.service", "ERROR"):
                self.assertEqual("completed", service.execute("run-1").status)
        finally:
            service.close()
        self.assertEqual(["run-1"], seen)

    def test_analysis_pipeline_consumes_the_frozen_plan(self) -> None:
        test_dir = self.root / "tests"
        source_dir = self.root / "src"
        test_dir.mkdir()
        source_dir.mkdir()
        (test_dir / "sample.cpp").write_text(
            "#include <gtest/gtest.h>\nTEST(Sample, Connect) {\n  ExampleApi_connect();\n}\n",
            encoding="utf-8",
        )
        (source_dir / "api.cpp").write_text(
            "int ExampleApi_connect() { return 0; }\nvoid ExampleApi_release() {}\n",
            encoding="utf-8",
        )
        db_path = self.root / ".codegraph" / "codegraph.db"
        db_path.parent.mkdir()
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
                    "test-body",
                    "function",
                    "TEST",
                    "Sample.Connect",
                    "tests/sample.cpp",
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
                    1,
                    1,
                    40,
                    "int ExampleApi_connect()",
                ),
                (
                    "api-release",
                    "function",
                    "ExampleApi_release",
                    "ExampleApi_release",
                    "src/api.cpp",
                    "cpp",
                    2,
                    2,
                    1,
                    27,
                    "void ExampleApi_release()",
                ),
            ],
        )
        connection.execute(
            "INSERT INTO edges VALUES(1, 'test-body', 'api-connect', 'calls', 3, 3, 'scip', NULL)"
        )
        connection.commit()
        connection.close()

        frozen = json.loads(self.plan_path.read_text(encoding="utf-8"))
        frozen["graph"]["dbPath"] = str(db_path)
        frozen["graph"]["dbHash"] = sha256_file(db_path)
        frozen["target"]["apis"] = [
            {
                "nodeId": "api-connect",
                "name": "ExampleApi_connect",
                "qualifiedName": "ExampleApi_connect",
                "signature": "int ExampleApi_connect()",
                "filePath": "src/api.cpp",
            },
            {
                "nodeId": "api-release",
                "name": "ExampleApi_release",
                "qualifiedName": "ExampleApi_release",
                "signature": "void ExampleApi_release()",
                "filePath": "src/api.cpp",
            },
        ]
        from codecoverage_agent.plan import seal_plan
        from codecoverage_agent.snapshots import source_manifest

        frozen["source"]["files"] = source_manifest(self.root)
        frozen = seal_plan(frozen).model_dump(mode="json", by_alias=True)
        self.plan_path.write_text(json.dumps(frozen), encoding="utf-8")
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                "UPDATE runs SET plan_hash = ?, plan_id = ? WHERE run_id = 'run-1'",
                (frozen["confirmation"]["planHash"], frozen["planId"]),
            )

        service = CoverageAnalysisService(self.database, agent_overrides={"enabled": False})
        try:
            result = service.execute("run-1", actor_profile_id="profile-1")
        finally:
            service.close()

        classifications = {item["api_name"]: item for item in result.report["classifications"]}
        self.assertEqual("covered", classifications["int ExampleApi_connect()"]["coverage"])
        self.assertEqual("not_covered", classifications["void ExampleApi_release()"]["coverage"])
        self.assertEqual(
            "not_evaluated",
            classifications["void ExampleApi_release()"]["wrapper_status"],
        )
        with self.database.connect() as connection:
            task_run = connection.execute("SELECT status FROM adjudication_runs").fetchone()
        self.assertEqual("completed", task_run["status"])

    def test_planned_target_apis_are_the_exact_analysis_denominator(self) -> None:
        project = self.root / "integrated-project"
        (project / "src").mkdir(parents=True)
        (project / "tests").mkdir()
        (project / "tests" / "sample.cpp").write_text(
            "#include <gtest/gtest.h>\nTEST(Sample, Open) { ExampleApi_open(); }\n",
            encoding="utf-8",
        )
        indexer = FakeCodeGraphIndexer(
            symbols=(
                ("ExampleApi_open", "src/socket.c", True),
                ("ExampleApi_close", "src/socket.c", True),
            )
        )
        workflow = IntakeWorkflow(self.database, MemoryService(self.database), indexer)
        started = workflow.start(
            IntakeRequest(
                profile_id="profile-1",
                project_id="project-integrated",
                project_name="Integrated",
            )
        )
        indexing = workflow.handle(
            started.session_id,
            ConfigurePaths(
                PathConfig(
                    project_root=str(project),
                    product_paths=("src",),
                    test_paths=("tests",),
                )
            ),
            started.revision,
        )
        index_result = indexer.index(project)
        clarifying = workflow.complete_index(indexing.session_id, index_result)
        reviewed = workflow.handle(
            clarifying.session_id,
            DefineIntent(SessionIntent(headers=("src/public_api.h",))),
            clarifying.revision,
        )
        self.assertEqual(2, len(reviewed.plan_preview["target"]["apis"]))
        self.assertNotIn("hitCount", reviewed.plan_preview["target"])
        frozen = workflow.handle(reviewed.session_id, ConfirmPlan(), reviewed.revision)

        service = CoverageAnalysisService(self.database, agent_overrides={"enabled": False})
        try:
            result = service.execute(frozen.run_id, actor_profile_id="profile-1")
        finally:
            service.close()

        self.assertEqual("completed", result.status)
        self.assertEqual(2, len(result.report["classifications"]))
        self.assertEqual(2, result.report["summary"]["targetApiCount"])
        self.assertEqual(IntakeState.CONFIRMED, workflow.get(frozen.session_id).state)


if __name__ == "__main__":
    unittest.main()
