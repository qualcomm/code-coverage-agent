# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import copy
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from codecoverage_agent.artifacts import sha256_file
from codecoverage_agent.coverage import CoverageAnalysisService
from codecoverage_agent.errors import AuthorizationError, InvalidStateTransitionError
from codecoverage_agent.errors import TestGapAnalysisError as GapAnalysisError
from codecoverage_agent.plan import AnalysisPlan
from codecoverage_agent.test_gaps import TestGapAnalysisService as GapAnalysisService
from codecoverage_agent.test_gaps.evidence import build_evidence_bundle
from tests.support import FakeCodeGraphIndexer, IntakeHarness


class GapResponder:
    def __init__(self, mutate=None):
        self.mutate = mutate
        self.requests = []

    def structured_response(
        self,
        owner_id,
        *,
        instructions,
        input_value,
        schema,
        max_output_tokens=8000,
    ):
        self.requests.append(
            {
                "owner_id": owner_id,
                "instructions": instructions,
                "input": copy.deepcopy(input_value),
                "schema": schema,
                "max_output_tokens": max_output_tokens,
            }
        )
        evidence = input_value["evidence"]
        source = next(
            (item for item in evidence if item["role"] == "target_api"),
            evidence[0],
        )
        test = next(
            (item for item in evidence if item["role"] == "test_candidate"),
            None,
        )
        suggestions = []
        for api in input_value["apis"]:
            suggestions.append(
                {
                    "apiNodeId": api["apiNodeId"],
                    "apiLabel": api["apiLabel"],
                    "confidence": "medium",
                    "uncoveredReason": [
                        {
                            "claim": "The supplied test evidence has no recorded path to this exact API.",
                            "citations": [
                                {
                                    "refId": source["refId"],
                                    "startLine": source["startLine"],
                                    "endLine": source["startLine"],
                                }
                            ],
                        }
                    ],
                    "targetTestFile": test["filePath"] if test else None,
                    "changeStrategy": [
                        "Add a test call to the exact target API after reviewing its contract."
                    ],
                    "fixturesAndMocks": [],
                    "setupSteps": [],
                    "assertions": [
                        "Confirm documented behavior instead of inventing an expected value."
                    ],
                    "candidateGtest": "",
                    "assumptions": [],
                    "risks": ["The suggestion has not been compiled or executed."],
                    "missingEvidence": ["The API behavior contract was not supplied."],
                }
            )
        payload = {"schemaVersion": "test-gap-model/1.0", "suggestions": suggestions}
        if self.mutate:
            self.mutate(payload, input_value)
        return payload, "fake-qgenie-model"


class GapFixtureIndexer(FakeCodeGraphIndexer):
    def index(self, project_root, *, progress=None):
        result = super().index(project_root, progress=progress)
        source = project_root / "src" / "socket.c"
        source.write_text(
            "int ExampleApi_open(void) { return 0; }\nint ExampleApi_close(void) { return 0; }\n",
            encoding="utf-8",
        )
        test = project_root / "tests" / "test_socket.c"
        test.parent.mkdir(parents=True, exist_ok=True)
        test.write_text(
            '#include "public_api.h"\n'
            "TEST(SocketTest, Existing) { EXPECT_EQ(0, ExampleApi_open()); }\n",
            encoding="utf-8",
        )
        with closing(sqlite3.connect(result.db_path)) as connection, connection:
            connection.execute(
                "UPDATE nodes SET file_path = ? WHERE id IN ('node-0', 'node-1')",
                ("src/socket.c",),
            )
            connection.execute(
                "UPDATE nodes SET name = ?, qualified_name = ?, file_path = ?, "
                "start_line = ? WHERE id = ?",
                ("TEST", "SocketTest.Existing", "tests/test_socket.c", 2, "node-3"),
            )
            connection.execute(
                "INSERT INTO edges VALUES (?, ?, ?, ?, ?)",
                ("node-3", "node-0", "calls", 2, "synthetic-fixture"),
            )
        from codecoverage_agent.snapshots import source_manifest

        return replace(
            result,
            db_hash=sha256_file(result.db_path),
            source_files=source_manifest(project_root),
        )


class TestGapServiceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.harness = IntakeHarness(Path(self.temporary.name))
        self.harness.indexer = GapFixtureIndexer()
        self.harness.workflow.indexer = self.harness.indexer
        view = self.harness.confirm(self.harness.review(self.harness.index()))
        self.run_id = view.run_id
        self.owner = view.profile_id
        self.analysis = CoverageAnalysisService(
            self.harness.database,
            agent_overrides={"enabled": False},
        )
        self.addCleanup(self.analysis.close)
        completed = self.analysis.execute(self.run_id)
        self.assertEqual("completed", completed.status, completed.error)
        self.original_coverage = self.analysis.read_coverage(self.run_id)
        report = json.loads(self.original_coverage)
        self.uncovered = tuple(
            item["api_node_id"]
            for item in report["classifications"]
            if item["coverage"] == "not_covered"
        )
        self.assertTrue(self.uncovered)

    def service(self, responder=None):
        return GapAnalysisService(
            self.harness.database,
            self.analysis,
            responder or GapResponder(),
        )

    def test_generates_grounded_artifacts_without_changing_coverage(self):
        responder = GapResponder()
        service = self.service(responder)
        artifact = service.execute(
            self.run_id,
            actor_profile_ids=(self.owner,),
            model_owner_id=self.owner,
            selected_api_node_ids=self.uncovered[:1],
        )
        self.assertFalse(artifact.coverage_credit)
        self.assertEqual(self.uncovered[:1], artifact.selected_api_node_ids)
        self.assertEqual("fake-qgenie-model", artifact.model)
        self.assertEqual(self.original_coverage, self.analysis.read_coverage(self.run_id))
        self.assertEqual(artifact, service.get(self.run_id, actor_profile_ids=(self.owner,)))
        markdown = service.read_markdown(self.run_id, actor_profile_ids=(self.owner,)).decode()
        self.assertIn("AI-generated", markdown)
        self.assertIn("grants no coverage credit", markdown)
        self.assertIn("Required verification", markdown)
        request = responder.requests[0]
        self.assertEqual(self.owner, request["owner_id"])
        self.assertFalse(request["input"]["coverageSemantics"]["coverageCredit"])
        self.assertTrue(
            all(
                item["filePath"].startswith(("src/", "tests/"))
                for item in request["input"]["evidence"]
            )
        )

    def test_submit_runs_in_the_background_and_rejects_a_duplicate(self):
        release = threading.Event()

        class SlowResponder(GapResponder):
            def structured_response(self, owner_id, **kwargs):
                release.wait(10)
                return super().structured_response(owner_id, **kwargs)

        service = self.service(SlowResponder())
        self.addCleanup(service.close)
        actors = (self.owner,)
        self.assertEqual("idle", service.status(self.run_id, actor_profile_ids=actors)["status"])
        request = dict(
            actor_profile_ids=actors,
            model_owner_id=self.owner,
            selected_api_node_ids=self.uncovered[:1],
        )
        self.assertEqual("running", service.submit(self.run_id, **request)["status"])
        with self.assertRaises(InvalidStateTransitionError):
            service.submit(self.run_id, **request)
        with self.assertRaises(AuthorizationError):
            service.status(self.run_id, actor_profile_ids=("other-profile",))
        release.set()
        service.close()
        job = service.status(self.run_id, actor_profile_ids=actors)
        self.assertEqual(("completed", None), (job["status"], job["error"]))
        self.assertEqual(list(self.uncovered[:1]), job["apiNodeIds"])
        self.assertEqual(
            list(self.uncovered[:1]), [item["apiNodeId"] for item in job["suggestions"]]
        )
        self.assertEqual([], job["failures"])
        # The page shows the cited files before the artifact is saved.
        cited = {
            citation["refId"]
            for claim in job["suggestions"][0]["uncoveredReason"]
            for citation in claim["citations"]
        }
        self.assertLessEqual(cited, {item["refId"] for item in job["evidenceManifest"]})
        artifact = service.get(self.run_id, actor_profile_ids=actors)
        self.assertEqual(self.uncovered[:1], artifact.selected_api_node_ids)
        self.assertEqual(list(artifact.evidence_manifest), job["evidenceManifest"])

    def test_a_failed_background_analysis_reports_its_error(self):
        service = self.service()
        self.addCleanup(service.close)
        service.submit(
            self.run_id,
            actor_profile_ids=(self.owner,),
            model_owner_id=self.owner,
            selected_api_node_ids=("unknown-node",),
        )
        service.close()
        job = service.status(self.run_id, actor_profile_ids=(self.owner,))
        self.assertEqual("failed", job["status"])
        self.assertIn("not-covered", job["error"])

    def test_rejects_unknown_empty_and_too_many_ids(self):
        for ids, message in (
            ((), "Select between 1 and 12"),
            (("unknown-node",), "not-covered"),
            (tuple(f"unknown-{index}" for index in range(13)), "Select between 1 and 12"),
        ):
            with self.subTest(ids=ids), self.assertRaisesRegex(GapAnalysisError, message):
                self.service().execute(
                    self.run_id,
                    actor_profile_ids=(self.owner,),
                    model_owner_id=self.owner,
                    selected_api_node_ids=ids,
                )

    def test_evidence_builder_rejects_covered_api(self):
        with self.harness.database.connect() as connection:
            row = connection.execute(
                "SELECT plan_path FROM runs WHERE run_id = ?", (self.run_id,)
            ).fetchone()
        plan = AnalysisPlan.model_validate_json(Path(row["plan_path"]).read_text(encoding="utf-8"))
        report = json.loads(self.original_coverage)
        selected = self.uncovered[0]
        item = next(
            value for value in report["classifications"] if value["api_node_id"] == selected
        )
        item["coverage"] = "covered"
        item["relation"] = "direct"
        with self.assertRaises(GapAnalysisError):
            build_evidence_bundle(plan, report, (selected,))

    def test_rejects_wrong_owner(self):
        with self.assertRaises(AuthorizationError):
            self.service().execute(
                self.run_id,
                actor_profile_ids=("other-profile",),
                model_owner_id="other-profile",
                selected_api_node_ids=self.uncovered[:1],
            )

    def test_rejects_fabricated_api_identity(self):
        def mutate(payload, _):
            payload["suggestions"][0]["apiNodeId"] = "fabricated"

        with self.assertRaises(GapAnalysisError):
            self.service(GapResponder(mutate)).execute(
                self.run_id,
                actor_profile_ids=(self.owner,),
                model_owner_id=self.owner,
                selected_api_node_ids=self.uncovered[:1],
            )

    def test_rejects_unknown_and_out_of_range_citations(self):
        mutations = (
            lambda payload, _: payload["suggestions"][0]["uncoveredReason"][0]["citations"][
                0
            ].update(refId="unknown"),
            lambda payload, evidence: payload["suggestions"][0]["uncoveredReason"][0]["citations"][
                0
            ].update(endLine=max(item["endLine"] for item in evidence["evidence"]) + 100),
        )
        for mutation in mutations:
            with self.subTest(mutation=mutation), self.assertRaises(GapAnalysisError):
                self.service(GapResponder(mutation)).execute(
                    self.run_id,
                    actor_profile_ids=(self.owner,),
                    model_owner_id=self.owner,
                    selected_api_node_ids=self.uncovered[:1],
                )

    def test_rejects_test_file_outside_supplied_test_evidence(self):
        def mutate(payload, _):
            payload["suggestions"][0]["targetTestFile"] = "src/socket.c"

        with self.assertRaises(GapAnalysisError):
            self.service(GapResponder(mutate)).execute(
                self.run_id,
                actor_profile_ids=(self.owner,),
                model_owner_id=self.owner,
                selected_api_node_ids=self.uncovered[:1],
            )

    def test_rejects_source_drift(self):
        with self.harness.database.connect() as connection:
            run = connection.execute(
                "SELECT plan_path FROM runs WHERE run_id = ?", (self.run_id,)
            ).fetchone()
        plan = json.loads(Path(run["plan_path"]).read_text(encoding="utf-8"))
        source = Path(plan["project"]["projectRoot"]) / "src" / "socket.c"
        original = source.read_text(encoding="utf-8")
        source.write_text(original + "\n// drift\n", encoding="utf-8")
        with self.assertRaises(GapAnalysisError):
            self.service().execute(
                self.run_id,
                actor_profile_ids=(self.owner,),
                model_owner_id=self.owner,
                selected_api_node_ids=self.uncovered[:1],
            )

    def test_rejects_tampered_saved_artifact(self):
        service = self.service()
        service.execute(
            self.run_id,
            actor_profile_ids=(self.owner,),
            model_owner_id=self.owner,
            selected_api_node_ids=self.uncovered[:1],
        )
        with self.harness.database.connect() as connection:
            row = connection.execute(
                "SELECT coverage_path FROM runs WHERE run_id = ?", (self.run_id,)
            ).fetchone()
        path = Path(row["coverage_path"]).parent / "test-gap-analysis.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["runId"] = "other"
        path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(GapAnalysisError):
            service.get(self.run_id, actor_profile_ids=(self.owner,))
