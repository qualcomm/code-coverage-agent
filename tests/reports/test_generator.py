# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from codecoverage_agent.plan import AnalysisPlan
from codecoverage_agent.reports.generator import generate_markdown
from tests.support import plan_payload


class MarkdownGeneratorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        # Match the canonical build root frozen into the plan, including on
        # Windows where TEMP can use a short directory name such as RUNNER~1.
        self.root = Path(self.temporary.name).resolve()
        self.plan = AnalysisPlan.model_validate(
            plan_payload(
                self.root,
                [
                    {"nodeId": "open-int", "name": "open", "signature": "open(int)"},
                    {"nodeId": "open-str", "name": "open", "signature": "open(char*)"},
                ],
            )
        )
        self.report = {
            "schema_version": "coverage/1.0",
            "generated_at": "2026-01-01T00:00:00Z",
            "analyzer_version": "test/1",
            "plan_id": self.plan.plan_id,
            "plan_hash": self.plan.confirmation.plan_hash,
            "snapshot_id": self.plan.graph.snapshot_id,
            "source_commit": None,
            "summary": {
                "targetApiCount": 2,
                "coverageCategories": {"covered": 1, "not_covered": 1},
                "pathRelations": {"direct": 1},
                "wrapperStatusesWithinNotCovered": {"equivalent": 1},
            },
            "classifications": [
                {
                    "api_node_id": "open-int",
                    "api_name": "open",
                    "coverage": "covered",
                    "relation": "direct",
                    "basis": "bfs_reachable",
                    "call_chain": [
                        {
                            "node_id": "test",
                            "label": "Test | <script>",
                            "file_path": str(self.root / "tests" / "test.cpp"),
                            "start_line": 12,
                        }
                    ],
                },
                {
                    "api_node_id": "open-str",
                    "api_name": "open",
                    "coverage": "not_covered",
                    "relation": None,
                    "wrapper_status": "equivalent",
                    "wrapper_results": [],
                },
            ],
            "diagnostics": [],
        }

    def render(self, report=None):
        content = json.dumps(self.report if report is None else report).encode()
        return generate_markdown(run_id="run-1", plan=self.plan, coverage=content)

    def test_deterministic_and_does_not_change_input(self):
        original = copy.deepcopy(self.report)
        output = self.render()
        self.assertEqual(output, self.render())
        self.assertEqual(original, self.report)
        self.assertNotIn("open\\(char\\*\\)", output)
        self.assertNotIn(hashlib.sha256(json.dumps(self.report).encode()).hexdigest(), output)

    def test_rejects_wrong_lineage_schema_and_denominator(self):
        for key, value in (
            ("schema_version", "coverage/99"),
            ("plan_id", "different"),
            ("plan_hash", "different"),
            ("snapshot_id", "different"),
            ("classifications", self.report["classifications"][:1]),
        ):
            with self.subTest(key=key):
                report = copy.deepcopy(self.report)
                report[key] = value
                with self.assertRaises(ValueError):
                    self.render(report)

    def test_rejects_duplicate_ids_unknown_status_and_inconsistent_counts(self):
        report = copy.deepcopy(self.report)
        report["classifications"][1]["api_node_id"] = "open-int"
        with self.assertRaises(ValueError):
            self.render(report)
        report = copy.deepcopy(self.report)
        report["classifications"][0]["coverage"] = "unknown"
        with self.assertRaises(ValueError):
            self.render(report)
        report = copy.deepcopy(self.report)
        report["summary"]["coverageCategories"]["covered"] = 2
        with self.assertRaises(ValueError):
            self.render(report)

    def test_missing_fields_are_not_silently_defaulted(self):
        for key in ("generated_at", "summary", "classifications"):
            report = copy.deepcopy(self.report)
            del report[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.render(report)
