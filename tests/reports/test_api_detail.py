# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import copy
import unittest

from tests.reports import test_generator


class ApiCoverageDetailTests(unittest.TestCase):
    def setUp(self):
        test_generator.MarkdownGeneratorTests.setUp(self)
        self.report["test_entry_paths_complete"] = True
        self.report["classifications"][0]["test_entry_paths"] = [
            self.entry("test-b"),
            self.entry("test-a"),
        ]
        self.report["classifications"][1]["test_entry_paths"] = []

    def entry(self, test_id):
        return {
            "test_node_id": test_id,
            "relation": "indirect",
            "call_chain": [
                {
                    "node_id": test_id,
                    "label": "SameSuite.SameTest",
                    "kind": "gtest_instance",
                    "file_path": "tests/test.cpp",
                    "start_line": 10,
                    "incoming_edge": None,
                },
                {
                    "node_id": "helper",
                    "label": "helper",
                    "kind": "function",
                    "file_path": "src/helper.cpp",
                    "start_line": 20,
                    "incoming_edge": {"kind": "framework_invokes", "phase": "set_up", "line": 12},
                },
                {
                    "node_id": "open-int",
                    "label": "open",
                    "kind": "function",
                    "file_path": "src/api.cpp",
                    "start_line": 30,
                    "incoming_edge": {"kind": "calls", "line": 24, "column": 4},
                },
            ],
        }

    def render(self, report=None):
        return test_generator.MarkdownGeneratorTests.render(self, report)

    def detail(self, report=None):
        return self.render(report).split("## API coverage detail", 1)[1]

    def test_lists_all_exact_entries_with_call_sites_and_target_signature(self):
        output = self.detail()
        self.assertIn("2 test entries", output)
        self.assertEqual(2, output.count("#### Test entry:"))
        self.assertLess(output.index("(test-a)"), output.index("(test-b)"))
        self.assertIn("tests/test\\.cpp:10", output)
        self.assertIn("src/helper\\.cpp:20", output)
        self.assertIn("via calls at src/helper\\.cpp:24", output)
        self.assertIn("framework\\_invokes (set\\_up)", output)
        self.assertIn("**open\\(int\\)**", output)
        self.assertNotIn("open-str", output)
        self.assertNotIn("|", output)

    def test_entry_order_is_deterministic_and_input_is_not_modified(self):
        before = copy.deepcopy(self.report)
        original = self.render()
        self.assertEqual(before, self.report)
        self.report["classifications"][0]["test_entry_paths"].reverse()
        self.assertEqual(original, self.render())

    def test_lists_every_recorded_entry(self):
        self.report["classifications"][0]["test_entry_paths"] = [
            self.entry(f"test-{i}") for i in range(40)
        ]
        output = self.detail()
        self.assertIn("40 test entries", output)
        self.assertEqual(40, output.count("#### Test entry:"))

    def test_heading_counts_entries_beyond_the_recorded_ones(self):
        self.report["classifications"][0]["test_entry_count"] = 40
        output = self.detail()
        self.assertIn("40 test entries, the 2 shortest listed", output)
        self.assertEqual(2, output.count("#### Test entry:"))

    def test_paths_beyond_the_size_budget_are_omitted_not_failed(self):
        from codecoverage_agent.reports import generator

        original = generator.MAX_DETAIL_BYTES
        generator.MAX_DETAIL_BYTES = 200
        try:
            output = self.detail()
        finally:
            generator.MAX_DETAIL_BYTES = original
        self.assertIn("2 test entries", output)
        self.assertNotIn("#### Test entry:", output)
        self.assertIn("Paths are omitted for 1 of 1 covered APIs", output)

    def test_legacy_artifacts_do_not_claim_complete_entry_evidence(self):
        del self.report["test_entry_paths_complete"]
        output = self.detail()
        self.assertIn("Run a new coverage analysis", output)
        self.assertIn("Test entries: Not provided", output)
        self.assertNotIn("#### Test entry:", output)
        self.assertIn("| Covered APIs | 1 | 50.00% |", self.render())

    def test_rejects_inconsistent_entry_evidence(self):
        mutations = [
            lambda report: report.update(test_entry_paths_complete="true"),
            lambda report: report["classifications"][0].update(test_entry_paths=None),
            lambda report: report["classifications"][0].update(test_entry_paths=[]),
            lambda report: report["classifications"][1].update(
                test_entry_paths=[self.entry("test-a")]
            ),
            lambda report: report["classifications"][0].update(test_entry_count=1),
            lambda report: report["classifications"][0].update(test_entry_count="2"),
            lambda report: report["classifications"][1].update(test_entry_count=1),
        ]
        for index, mutate in enumerate(mutations):
            with self.subTest(index=index):
                report = copy.deepcopy(self.report)
                mutate(report)
                with self.assertRaises(ValueError):
                    self.render(report)

    def assert_one_entry_skipped(self, report):
        output = self.detail(report)
        self.assertIn("Skipped entries with invalid evidence: 1.", output)
        self.assertEqual(
            len(report["classifications"][0]["test_entry_paths"]) - 1,
            output.count("#### Test entry:"),
        )

    def test_skips_and_counts_invalid_entries(self):
        mutations = [
            lambda report: report["classifications"][0]["test_entry_paths"].append(
                self.entry("test-a")
            ),
            lambda report: report["classifications"][0]["test_entry_paths"][0].update(
                test_node_id="wrong"
            ),
            lambda report: report["classifications"][0]["test_entry_paths"][0].update(
                relation="unknown"
            ),
            lambda report: report["classifications"][0]["test_entry_paths"][0]["call_chain"][
                -1
            ].update(node_id="open-str"),
            lambda report: report["classifications"][0]["test_entry_paths"][0]["call_chain"][
                0
            ].update(kind="class"),
            lambda report: report["classifications"][0]["test_entry_paths"][0]["call_chain"][
                1
            ].update(incoming_edge=None),
            lambda report: report["classifications"][0]["test_entry_paths"][0]["call_chain"][
                1
            ].update(start_line=True),
        ]
        for index, mutate in enumerate(mutations):
            with self.subTest(index=index):
                report = copy.deepcopy(self.report)
                mutate(report)
                self.assert_one_entry_skipped(report)

    def test_skips_paths_beyond_depth_and_paths_with_cycles(self):
        for cyclic in (False, True):
            report = copy.deepcopy(self.report)
            chain = report["classifications"][0]["test_entry_paths"][0]["call_chain"]
            middle = [
                dict(chain[1], node_id="helper" if cyclic else f"helper-{i}") for i in range(13)
            ]
            chain[1:2] = middle
            with self.subTest(cyclic=cyclic):
                self.assert_one_entry_skipped(report)

    def test_paths_are_redacted_and_missing_locations_are_not_invented(self):
        chain = self.report["classifications"][0]["test_entry_paths"][0]["call_chain"]
        chain[0].update(
            label="<script> password=secret-token", file_path="/private/test.cpp", start_line=None
        )
        chain[1].update(file_path=str(self.root / "src/helper.cpp"))
        output = self.detail()
        self.assertIn("\\<script\\>", output)
        self.assertIn("[external path omitted]:Not provided", output)
        self.assertNotIn("secret-token", output)
        self.assertNotIn("/private", output)
        self.assertNotIn(str(self.root), output)

    def test_zero_covered_apis_has_an_explicit_empty_state(self):
        item = self.report["classifications"][0]
        item.update(coverage="not_covered", relation=None, test_entry_paths=[])
        self.report["summary"].update(coverageCategories={"not_covered": 2}, pathRelations={})
        self.assertIn("No covered APIs were recorded", self.detail())

    def test_generic_roots_require_supported_kinds_and_frozen_test_paths(self):
        for kind in ("function", "method", "file"):
            for path in ("tests/test.c", str(self.root / "tests" / "test.c")):
                report = copy.deepcopy(self.report)
                item = report["classifications"][0]
                item["test_entry_paths"][0]["call_chain"][0].update(kind=kind, file_path=path)
                item["call_chain"] = copy.deepcopy(item["test_entry_paths"][0]["call_chain"])
                with self.subTest(kind=kind, path=path):
                    output = self.render(report)
                    self.assertIn("2 test entries", output)
                    self.assertIn("| Covered APIs with attributable test evidence | 1 |", output)
        for path in (
            "src/helper.c",
            "tests-other/test.c",
            "tests/../src/helper.c",
            "/private/test.c",
            None,
        ):
            report = copy.deepcopy(self.report)
            report["classifications"][0]["test_entry_paths"][0]["call_chain"][0].update(
                kind="function", file_path=path
            )
            with self.subTest(path=path):
                self.assert_one_entry_skipped(report)
