# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import hashlib
import json
import unittest
from unittest.mock import patch

from codecoverage_agent.coverage import CoverageAnalysisService
from codecoverage_agent.errors import AuthorizationError, InvalidStateTransitionError
from codecoverage_agent.reports import ReportService, ReportStatus
from codecoverage_agent.reports.executor import ReportExecutor
from tests.reports import test_generator


class ReportExecutorTests(unittest.TestCase):
    def setUp(self):
        test_generator.MarkdownGeneratorTests.setUp(self)
        from codecoverage_agent.database import AgentDatabase

        self.database = AgentDatabase(self.root / "agent-data")
        self.database.initialize()
        self.database.ensure_profile("owner")
        self.database.ensure_project("project")
        self.run_dir = self.database.data_dir / "projects" / "project" / "runs" / "run-1"
        self.run_dir.mkdir(parents=True)
        self.plan_path = self.run_dir / "plan.json"
        self.plan_path.write_text(self.plan.model_dump_json(by_alias=True), encoding="utf-8")
        self.coverage_path = self.run_dir / "coverage.json"
        content = json.dumps(self.report).encode()
        self.coverage_path.write_bytes(content)
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """INSERT INTO runs(run_id, project_id, initiated_by_profile_id,
                plan_id, plan_hash, plan_path, status, created_at, coverage_path, report_hash)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "run-1",
                    "project",
                    "owner",
                    self.plan.plan_id,
                    self.plan.confirmation.plan_hash,
                    str(self.plan_path),
                    "completed",
                    "2026-01-01T00:00:00Z",
                    str(self.coverage_path),
                    hashlib.sha256(content).hexdigest(),
                ),
            )
        self.reports = ReportService(self.database)
        self.analysis = CoverageAnalysisService(self.database)
        self.addCleanup(self.analysis.close)
        self.executor = ReportExecutor(self.reports, self.analysis.read_coverage)
        self.pending = self.reports.request("run-1", actor_profile_id="owner")

    def render(self):
        return test_generator.MarkdownGeneratorTests.render(self)

    def execute(self):
        return self.executor.execute(self.pending.report_id, actor_profile_ids=("owner",))

    def test_publish_and_duplicate_claim(self):
        result = self.execute()
        self.assertEqual(ReportStatus.COMPLETED, result.status)
        self.assertEqual(
            self.render(),
            self.reports.read_markdown(result.report_id, actor_profile_ids=("owner",)),
        )
        self.assertEqual([], list(self.run_dir.glob(".report-*.tmp")))
        with self.assertRaises(InvalidStateTransitionError):
            self.execute()
        self.assertEqual(
            ReportStatus.COMPLETED,
            self.reports.get(result.report_id, actor_profile_ids=("owner",)).status,
        )

    def test_publish_run_needs_no_browser_and_yields_to_one(self):
        result = self.executor.publish_run("run-1")
        self.assertEqual(ReportStatus.COMPLETED, result.status)
        self.assertEqual(self.pending.report_id, result.report_id)
        self.assertIsNone(self.executor.publish_run("run-1"))
        self.assertIsNone(self.executor.publish_run("missing-run"))

    def test_publish_run_retries_a_failed_report(self):
        original = self.coverage_path.read_bytes()
        self.coverage_path.write_bytes(b"{}")
        self.assertEqual(ReportStatus.FAILED, self.execute().status)
        self.coverage_path.write_bytes(original)
        self.assertEqual(ReportStatus.COMPLETED, self.executor.publish_run("run-1").status)

    def test_publish_run_leaves_a_claimed_report_alone(self):
        self.reports.claim(self.pending.report_id)
        self.assertIsNone(self.executor.publish_run("run-1"))
        self.assertEqual(
            ReportStatus.RUNNING,
            self.reports.get(self.pending.report_id, actor_profile_ids=("owner",)).status,
        )

    def test_tampered_artifact_fails_and_retry_succeeds(self):
        original = self.coverage_path.read_bytes()
        self.coverage_path.write_bytes(b"{}")
        result = self.execute()
        self.assertEqual(ReportStatus.FAILED, result.status)
        self.assertFalse((self.run_dir / "report.md").exists())
        self.coverage_path.write_bytes(original)
        self.reports.retry(result.report_id, actor_profile_ids=("owner",))
        self.assertEqual(ReportStatus.COMPLETED, self.execute().status)

    def test_incomplete_b_is_not_consumed(self):
        with self.database.transaction(immediate=True) as connection:
            connection.execute("UPDATE runs SET status = 'planned' WHERE run_id = 'run-1'")
        self.assertEqual(ReportStatus.FAILED, self.execute().status)
        self.assertFalse((self.run_dir / "report.md").exists())

    def test_unauthorized_caller_cannot_claim(self):
        with self.assertRaises(AuthorizationError):
            self.executor.execute(self.pending.report_id, actor_profile_ids=("other",))
        self.assertEqual(
            ReportStatus.PENDING,
            self.reports.get(self.pending.report_id, actor_profile_ids=("owner",)).status,
        )

    def test_oversized_output_is_not_published(self):
        with patch("codecoverage_agent.reports.executor.MAX_REPORT_BYTES", 10):
            self.assertEqual(ReportStatus.FAILED, self.execute().status)
        self.assertFalse((self.run_dir / "report.md").exists())

    def test_interrupted_claim_requires_retry_even_with_leftover_markdown(self):
        self.reports.claim(self.pending.report_id)
        (self.run_dir / "report.md").write_text("# Incomplete report", encoding="utf-8")
        self.assertEqual(1, self.reports.recover_interrupted())
        self.assertEqual(0, self.reports.recover_interrupted())
        with self.assertRaises(InvalidStateTransitionError):
            self.reports.read_markdown(self.pending.report_id, actor_profile_ids=("owner",))
        self.reports.retry(self.pending.report_id, actor_profile_ids=("owner",))
        self.assertEqual(ReportStatus.COMPLETED, self.execute().status)
        self.assertEqual(
            self.render(),
            self.reports.read_markdown(self.pending.report_id, actor_profile_ids=("owner",)),
        )

    def test_recovery_does_not_change_pending_or_completed_reports(self):
        self.assertEqual(0, self.reports.recover_interrupted())
        self.assertEqual(ReportStatus.COMPLETED, self.execute().status)
        self.assertEqual(0, self.reports.recover_interrupted())
        self.assertEqual(
            ReportStatus.COMPLETED,
            self.reports.get(self.pending.report_id, actor_profile_ids=("owner",)).status,
        )

    def test_modified_plan_is_rejected(self):
        payload = json.loads(self.plan_path.read_text(encoding="utf-8"))
        payload["target"]["apis"][0]["name"] = "tampered"
        self.plan_path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertEqual(ReportStatus.FAILED, self.execute().status)
        self.assertFalse((self.run_dir / "report.md").exists())
