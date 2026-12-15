# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import platform
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codecoverage_agent.errors import (
    InvalidStateTransitionError,
    NotFoundError,
    PathValidationError,
    WorkerLaunchError,
)
from codecoverage_agent.leases import has_live_worker
from codecoverage_agent.mcp_server.paths import resolve_project_root
from codecoverage_agent.mcp_server.worker import ANALYSIS_ROLE
from tests.mcp_server.support import make_project, make_tools
from tests.support import FailingCodeGraphIndexer, FakeCodeGraphIndexer


class CoverageToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.project = make_project(self.base)
        self.root = resolve_project_root(str(self.project), None, self.base)
        self.tools_list = []

    def tearDown(self) -> None:
        for tools in self.tools_list:
            tools.close()
        self.temporary.cleanup()

    def make(self, indexer=None):
        tools, launcher = make_tools(self.base / "data", indexer)
        self.tools_list.append(tools)
        return tools, launcher

    def indexed(self, indexer=None):
        tools, launcher = self.make(indexer)
        session_id = tools.index_project(self.root, ["src"], ["tests"])["sessionId"]
        return tools, launcher, session_id

    def ready(self):
        tools, launcher, session_id = self.indexed()
        selected = tools.select_headers(session_id, ["public_api.h"])
        self.assertTrue(selected["readyToRun"], selected)
        return tools, launcher, session_id

    def test_a_project_goes_from_indexing_to_coverage(self) -> None:
        tools, launcher = self.make()
        indexed = tools.index_project(self.root, ["src"], ["tests"])
        self.assertEqual("select_headers", indexed["phase"])
        self.assertEqual("argument", indexed["rootSource"])
        self.assertFalse(indexed["reused"])
        self.assertEqual("added", indexed["gitExclude"]["status"])
        session_id = indexed["sessionId"]

        headers = tools.list_headers(session_id, None)
        self.assertEqual(1, headers["total"])
        self.assertEqual("src/public_api.h", headers["headers"][0]["path"])
        self.assertEqual(2, headers["headers"][0]["declarationCount"])

        selected = tools.select_headers(session_id, ["public_api.h"])
        self.assertTrue(selected["readyToRun"])
        self.assertEqual(2, selected["apiCount"])
        self.assertEqual(
            {"ExampleApi_open", "ExampleApi_close"}, {api["name"] for api in selected["apis"]}
        )
        self.assertEqual("ready_to_run", tools.status(session_id)["phase"])

        started = tools.run_analysis(session_id)
        self.assertTrue(started["started"])
        self.assertEqual("completed", started["phase"])
        self.assertEqual([0, 0], launcher.exit_codes)
        self.assertFalse(has_live_worker(tools.database, ANALYSIS_ROLE, session_id))

        coverage = tools.get_coverage(session_id, "not_covered")
        summary = coverage["summary"]
        self.assertEqual(2, summary["targetApiCount"])
        self.assertEqual(2, summary["covered"] + summary["notCovered"])
        self.assertEqual("abc123", summary["sourceCommit"])
        covered = tools.get_coverage(session_id, "covered")
        self.assertEqual(2, coverage["total"] + covered["total"])

        again = tools.run_analysis(session_id)
        self.assertFalse(again["started"])
        self.assertEqual("completed", again["phase"])
        self.assertEqual(2, len(launcher.exit_codes))

    def test_indexing_the_same_root_again_reuses_the_running_session(self) -> None:
        tools, launcher = self.make()
        launcher.hold = True
        first = tools.index_project(self.root, ["src"], ["tests"])
        self.assertEqual("indexing", first["phase"])
        second = tools.index_project(self.root, ["src"], ["tests"])
        self.assertTrue(second["reused"])
        self.assertEqual(first["sessionId"], second["sessionId"])
        self.assertEqual(1, len(launcher.pending))

        with self.assertRaises(InvalidStateTransitionError):
            tools.list_headers(first["sessionId"], None)
        launcher.drain()
        self.assertEqual("select_headers", tools.status(first["sessionId"])["phase"])

    def test_absolute_paths_inside_the_root_are_made_relative(self) -> None:
        tools, _ = self.make()
        indexed = tools.index_project(
            self.root, [str(self.project / "src")], [str(self.project / "tests")]
        )
        view = tools.workflow.get(indexed["sessionId"])
        self.assertEqual(["src"], list(view.path_config["product_paths"]))
        self.assertEqual(["tests"], list(view.path_config["test_paths"]))

    def test_a_failed_index_is_reported_with_its_cause(self) -> None:
        tools, launcher, session_id = self.indexed(FailingCodeGraphIndexer())
        status = tools.status(session_id)
        self.assertEqual("index_failed", status["phase"])
        self.assertIn("synthetic indexing failure", status["error"])
        self.assertEqual([1], launcher.exit_codes)
        self.assertIn("index_project", status["next"])

    def test_headers_are_paged_and_filtered(self) -> None:
        indexer = FakeCodeGraphIndexer(
            symbols=(
                ("Alpha_open", "src/alpha/alpha.c", True),
                ("Beta_open", "src/beta/beta.c", True),
                ("Gamma_open", "src/gamma/gamma.c", True),
            )
        )
        tools, _, session_id = self.indexed(indexer)

        first = tools.list_headers(session_id, None, offset=0, limit=2)
        self.assertEqual(3, first["total"])
        self.assertEqual(2, len(first["headers"]))
        self.assertEqual(2, first["nextOffset"])
        rest = tools.list_headers(session_id, None, offset=first["nextOffset"], limit=2)
        self.assertEqual(1, len(rest["headers"]))
        self.assertIsNone(rest["nextOffset"])
        paths = [item["path"] for item in first["headers"] + rest["headers"]]
        self.assertEqual(3, len(set(paths)))

        by_declaration = tools.list_headers(session_id, "beta_OPEN")
        self.assertEqual(["src/beta/public_api.h"], [h["path"] for h in by_declaration["headers"]])
        by_path = tools.list_headers(session_id, "gamma/")
        self.assertEqual(1, by_path["total"])
        self.assertEqual(0, tools.list_headers(session_id, "missing")["total"])
        # Out-of-range page sizes are clamped rather than rejected.
        self.assertEqual(3, len(tools.list_headers(session_id, None, limit=10_000)["headers"]))
        self.assertEqual(1, len(tools.list_headers(session_id, None, limit=0)["headers"]))

    def test_an_unknown_header_blocks_the_run(self) -> None:
        tools, _, session_id = self.indexed()
        selected = tools.select_headers(session_id, ["missing.h"])
        self.assertFalse(selected["readyToRun"])
        self.assertTrue(selected["blockers"])
        self.assertEqual("select_headers", tools.status(session_id)["phase"])
        with self.assertRaises(InvalidStateTransitionError):
            tools.run_analysis(session_id)

    def test_headers_cannot_change_once_analysis_has_run(self) -> None:
        tools, _, session_id = self.ready()
        tools.run_analysis(session_id)
        with self.assertRaises(InvalidStateTransitionError):
            tools.select_headers(session_id, ["public_api.h"])

    def test_a_held_analysis_reads_as_starting_until_its_worker_runs(self) -> None:
        tools, launcher, session_id = self.ready()
        launcher.hold = True
        started = tools.run_analysis(session_id)
        self.assertTrue(started["started"])
        self.assertEqual("analysis_starting", started["phase"])
        # A second call while the worker is starting launches nothing new.
        self.assertFalse(tools.run_analysis(session_id)["started"])
        self.assertEqual(1, len(launcher.pending))

        launcher.drain()
        self.assertEqual("completed", tools.status(session_id)["phase"])

    def test_a_launch_failure_is_reported_and_can_be_retried(self) -> None:
        tools, launcher, session_id = self.ready()
        launcher.failure = OSError("no python")
        with self.assertRaises(WorkerLaunchError):
            tools.run_analysis(session_id)
        status = tools.status(session_id)
        self.assertEqual("analysis_failed", status["phase"])
        self.assertIn("no python", status["error"])
        self.assertFalse(has_live_worker(tools.database, ANALYSIS_ROLE, session_id))

        launcher.failure = None
        self.assertTrue(tools.run_analysis(session_id)["started"])
        self.assertEqual("completed", tools.status(session_id)["phase"])

    def test_coverage_is_paged_and_looked_up_by_api(self) -> None:
        tools, _, session_id = self.ready()
        with self.assertRaises(InvalidStateTransitionError):
            tools.get_coverage(session_id)
        tools.run_analysis(session_id)

        pages = [
            tools.get_coverage(session_id, section, limit=1)
            for section in ("covered", "not_covered")
        ]
        for page in pages:
            self.assertLessEqual(len(page["apis"]), 1)
            if page["total"] > 1:
                self.assertEqual(1, page["nextOffset"])
        self.assertEqual(2, sum(page["total"] for page in pages))

        # Looked up by name, signature or node id; the report names APIs by signature.
        for name in ("exampleapi_open", "int ExampleApi_open(void)", "node-0"):
            found = tools.get_coverage(session_id, api=name)
            self.assertEqual(["node-0"], [item["api_node_id"] for item in found["api"]], name)
            self.assertNotIn("apis", found)
        listed = [item for page in pages for item in page["apis"]]
        self.assertTrue(all(item["api"].startswith("ExampleApi_") for item in listed))
        self.assertTrue(all(item["signature"].startswith("int ") for item in listed))
        with self.assertRaises(NotFoundError):
            tools.get_coverage(session_id, api="Nope")
        with self.assertRaises(ValueError):
            tools.get_coverage(session_id, "everything")

    def test_check_setup_reports_the_root_and_its_problems(self) -> None:
        tools, _ = self.make()
        ok = tools.check_setup(self.root, None)
        self.assertTrue(ok["ok"])
        self.assertEqual(str(self.root.path), ok["projectRoot"])
        self.assertEqual(str(tools.database.data_dir), ok["dataDir"])
        self.assertEqual(platform.node(), ok["host"])

        failed = tools.check_setup(None, "Refusing to analyze /")
        self.assertFalse(failed["ok"])
        self.assertEqual("Refusing to analyze /", failed["projectRootError"])
        self.assertNotIn("projectRoot", failed)

    def test_project_directories_are_listed_one_level_at_a_time(self) -> None:
        tools, _ = self.make()
        (self.project / "src" / "net").mkdir()
        top = tools.list_directories(self.root)
        self.assertEqual(".", top["path"])
        self.assertIsNone(top["parent"])
        # .git is hidden, like every dot directory.
        self.assertEqual(["src", "tests"], top["directories"])

        first = tools.list_directories(self.root, ".", 0, 1)
        self.assertEqual((["src"], 1), (first["directories"], first["nextOffset"]))
        self.assertEqual(["src/net"], tools.list_directories(self.root, "src")["directories"])

        with self.assertRaises(PathValidationError):
            tools.list_directories(self.root, "../..")
        with self.assertRaises(PathValidationError):
            tools.list_directories(self.root, "missing")

    def test_unknown_sessions_are_not_found(self) -> None:
        tools, _ = self.make()
        with patch("platform.node", return_value="buildhost"):
            with self.assertRaisesRegex(NotFoundError, "No session session-missing on buildhost"):
                tools.status("session-missing")
            for call in (
                lambda: tools.list_headers("session-missing", None),
                lambda: tools.select_headers("session-missing", ["public_api.h"]),
                lambda: tools.run_analysis("session-missing"),
                lambda: tools.get_coverage("session-missing"),
            ):
                with self.assertRaisesRegex(NotFoundError, "belongs to the server"):
                    call()


if __name__ == "__main__":
    unittest.main()
