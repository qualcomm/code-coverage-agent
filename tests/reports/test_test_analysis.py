# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import copy
import json
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace

from codecoverage_agent.artifacts import sha256_file
from codecoverage_agent.coverage import CoverageAnalysisService
from codecoverage_agent.plan import AnalysisPlan
from codecoverage_agent.reports.generator import generate_markdown
from tests.reports import test_generator
from tests.support import FakeCodeGraphIndexer, IntakeHarness


class TestAnalysisReportTests(unittest.TestCase):
    def setUp(self):
        test_generator.MarkdownGeneratorTests.setUp(self)
        self.report["summary"].update(
            parsedCppFiles=12,
            testInstances=40,
            bfsRootTestInstances=35,
            bfsVisitedNodes=280,
        )
        self.report["classifications"][0]["call_chain"] = self.chain("test-a", "open-int")

    def chain(self, test_id, api_id):
        return [
            {
                "kind": "gtest_instance",
                "node_id": test_id,
                "label": "SocketTest.Open",
                "file_path": str(self.root / "tests" / "socket.cpp"),
                "start_line": 42,
            },
            {
                "kind": "ast_test_body",
                "node_id": f"{test_id}-body",
                "label": "SocketTest.Open body",
                "file_path": "tests/socket.cpp",
                "start_line": 43,
            },
            {
                "kind": "function",
                "node_id": api_id,
                "label": "open",
                "file_path": "src/socket.cpp",
                "start_line": 10,
            },
        ]

    def render(self, report=None):
        return test_generator.MarkdownGeneratorTests.render(self, report)

    def all_covered(self, test_id="test-a"):
        item = self.report["classifications"][1]
        item.update(
            coverage="covered",
            relation="indirect",
            wrapper_status=None,
            call_chain=self.chain(test_id, "open-str"),
        )
        self.report["summary"].update(
            coverageCategories={"covered": 2},
            pathRelations={"direct": 1, "indirect": 1},
            wrapperStatusesWithinNotCovered={},
        )

    def test_report_has_the_three_requested_sections(self):
        output = self.render()
        headings = [line for line in output.splitlines() if line.startswith("## ")]
        self.assertEqual(
            ["## Summary", "## Test Coverage Analysis", "## API coverage detail"], headings
        )

    def test_summary_counts_and_rates(self):
        output = self.render()
        self.assertIn("| Target APIs | 2 | 100.00% |", output)
        self.assertIn("| Covered APIs | 1 | 50.00% |", output)
        self.assertIn("| Not-covered APIs | 1 | 50.00% |", output)
        self.assertIn("| Direct coverage | 1 | 50.00% |", output)
        self.assertIn("| Indirect coverage | 0 | 0.00% |", output)
        self.assertIn("| Metric | Count | Rate |", output)

    def test_test_metrics_and_compact_test_row(self):
        output = self.render()
        self.assertIn("| Parsed C++ files | 12 |", output)
        self.assertIn("| Discovered test instances | 40 |", output)
        self.assertIn("| BFS test roots | 35 |", output)
        self.assertIn("| BFS visited nodes | 280 |", output)
        self.assertIn("| Tests represented in recorded API paths | 1 |", output)
        self.assertIn("| Covered APIs with attributable test evidence | 1 |", output)
        self.assertIn("SocketTest\\.Open (test-a)", output)
        self.assertIn("tests/socket\\.cpp:42", output)
        self.assertIn("open\\(int\\) (open-int)", output)
        self.assertIn("| 1 | 0 | 1 |", output)
        self.assertNotIn("SocketTest\\.Open body", output)

    def test_same_test_groups_overloaded_apis_by_node_identity(self):
        self.all_covered()
        output = self.render()
        rows = [line for line in output.splitlines() if line.startswith("| Socket")]
        self.assertEqual(1, len(rows))
        self.assertIn("open-int", rows[0])
        self.assertIn("open-str", rows[0])
        self.assertTrue(rows[0].endswith("| 1 | 1 | 2 |"))
        self.assertIn("| Covered APIs | 2 | 100.00% |", output)

    def test_same_named_tests_with_different_ids_remain_separate(self):
        self.all_covered(test_id="test-b")
        rows = [line for line in self.render().splitlines() if line.startswith("| Socket")]
        self.assertEqual(2, len(rows))
        self.assertIn("test-a", rows[0])
        self.assertIn("test-b", rows[1])
        self.assertTrue(
            all(row.endswith("| 1 | 0 | 1 |") or row.endswith("| 0 | 1 | 1 |") for row in rows)
        )

    def test_missing_and_zero_metrics_are_distinct(self):
        del self.report["summary"]["testInstances"]
        self.report["summary"]["parsedCppFiles"] = 0
        self.report["summary"]["bfsRootTestInstances"] = None
        output = self.render()
        self.assertIn("| Discovered test instances | Not provided |", output)
        self.assertIn("| Parsed C++ files | 0 |", output)
        self.assertIn("| BFS test roots | Not provided |", output)

    def test_invalid_metrics_are_rejected(self):
        keys = (
            "parsedCppFiles",
            "testInstances",
            "bfsRootTestInstances",
            "bfsVisitedNodes",
        )
        for key in keys:
            for invalid in (-1, True, "12", 1.5, [], {}):
                with self.subTest(key=key, invalid=invalid):
                    report = copy.deepcopy(self.report)
                    report["summary"][key] = invalid
                    with self.assertRaises(ValueError):
                        self.render(report)

    def test_incomplete_paths_do_not_invent_attribution_or_change_coverage(self):
        valid = self.chain("test-a", "open-int")
        untyped = copy.deepcopy(valid)
        untyped[0].pop("kind")
        wrong_target = self.chain("test-a", "other-api")
        no_label = copy.deepcopy(valid)
        no_label[0]["label"] = None
        for chain in ([], valid[:1], untyped, wrong_target, no_label):
            with self.subTest(chain=chain):
                self.report["classifications"][0]["call_chain"] = chain
                output = self.render()
                self.assertIn(
                    "| Covered APIs without attributable test evidence | 1 |",
                    output,
                )
                self.assertIn("| No attributable test evidence |", output)
                self.assertIn("| Covered APIs | 1 | 50.00% |", output)

    def test_non_object_chain_step_is_rejected(self):
        self.report["classifications"][0]["call_chain"].append("invalid")
        with self.assertRaises(ValueError):
            self.render()

    def test_not_covered_chain_is_not_attributed(self):
        self.report["classifications"][1]["call_chain"] = self.chain("not-a-root", "open-str")
        output = self.render()
        self.assertNotIn("not-a-root", output)
        self.assertNotIn("open-str", output)

    def test_all_not_covered_reports_zero_coverage(self):
        self.report["classifications"][0].update(coverage="not_covered", relation=None)
        self.report["summary"].update(
            coverageCategories={"not_covered": 2},
            pathRelations={},
        )
        output = self.render()
        self.assertIn("| Covered APIs | 0 | 0.00% |", output)
        self.assertIn("| Not-covered APIs | 2 | 100.00% |", output)
        self.assertIn("| No attributable test evidence |", output)

    def test_wrapper_state_never_changes_coverage_summary(self):
        statuses = (
            None,
            "equivalent",
            "not_equivalent",
            "unknown",
            "agent_error",
            "decision_rejected",
            "not_evaluated",
        )
        for status in statuses:
            with self.subTest(status=status):
                self.report["classifications"][1]["wrapper_status"] = status
                self.report["summary"]["wrapperStatusesWithinNotCovered"] = (
                    {status: 1} if status else {}
                )
                output = self.render()
                self.assertIn("| Covered APIs | 1 | 50.00% |", output)
                self.assertIn("| Not-covered APIs | 1 | 50.00% |", output)
                self.assertNotIn(str(status), output)

    def test_test_table_escapes_untrusted_text_and_paths(self):
        first = self.report["classifications"][0]["call_chain"][0]
        first.update(
            label="Test | <script> *name* password=secret-token",
            file_path="/external/private.cpp",
        )
        output = self.render()
        self.assertIn("Test \\| \\<script\\> \\*name\\*", output)
        self.assertIn("[external path omitted]", output)
        self.assertNotIn("secret-token", output)
        self.assertNotIn("/external/private.cpp", output)
        self.assertNotIn(str(self.root), output)

    def test_classification_order_does_not_change_report(self):
        original = self.render()
        self.report["classifications"].reverse()
        self.assertEqual(original, self.render())

    def test_report_consumes_actual_b_pipeline_result(self):
        class ConnectedFixtureIndexer(FakeCodeGraphIndexer):
            def index(self, project_root, *, progress=None):
                result = super().index(project_root, progress=progress)
                with closing(sqlite3.connect(result.db_path)) as connection, connection:
                    connection.execute(
                        "UPDATE nodes SET file_path = ?, start_line = 1, "
                        "name = ?, qualified_name = ? WHERE id = ?",
                        ("tests/socket.cpp", "TEST", "Socket.Open", "node-3"),
                    )
                    connection.execute(
                        "INSERT INTO edges VALUES (?, ?, ?, ?, ?)",
                        ("node-3", "node-0", "calls", 1, "synthetic-fixture"),
                    )
                return replace(result, db_hash=sha256_file(result.db_path))

        harness = IntakeHarness(self.root / "integration")
        harness.indexer = ConnectedFixtureIndexer()
        harness.workflow.indexer = harness.indexer
        view = harness.confirm(harness.review(harness.index()))
        analysis = CoverageAnalysisService(
            harness.database,
            agent_overrides={"enabled": False},
        )
        self.addCleanup(analysis.close)
        completed = analysis.execute(view.run_id)
        self.assertEqual("completed", completed.status, completed.error)
        content = analysis.read_coverage(view.run_id)
        report = json.loads(content)
        plan = AnalysisPlan.model_validate(view.frozen_plan)
        output = generate_markdown(
            run_id=view.run_id,
            plan=plan,
            coverage=content,
        )
        self.assertGreater(report["summary"]["testInstances"], 0)
        self.assertIn("## Summary", output)
        self.assertIn("## Test Coverage Analysis", output)
        self.assertEqual(content, analysis.read_coverage(view.run_id))
