# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import hashlib
import json
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

from codecoverage_agent.database import AgentDatabase
from codecoverage_agent.errors import (
    AccountValidationError,
    InvalidStateTransitionError,
    ModelConversationError,
    ModelProviderError,
)
from codecoverage_agent.identity import AuthService
from codecoverage_agent.intake import (
    ClarificationProposal,
    ClarificationQuestion,
    ConfigurePaths,
    ConfirmPlan,
    ConversationAgent,
    DefineIntent,
    IntakeDiscovery,
    IntakeRequest,
    IntakeWorkflow,
    ModelOption,
    PathConfig,
    PlanFreshnessService,
    RepositoryState,
    SessionIntent,
)
from codecoverage_agent.memory import MemoryKind, MemoryObservation, MemoryService, SignalKind
from codecoverage_agent.serialization import utc_now
from codecoverage_agent.test_gaps.models import TestGapAnalysisArtifact
from codecoverage_agent.web import (
    GUEST_COOKIE,
    MAX_BODY_BYTES,
    SESSION_COOKIE,
    WebApplication,
    WebResponse,
)
from tests.support import BACKGROUND_TIMEOUT, MODEL_SERVICE_URL, FakeCodeGraphIndexer


class MutableRepositoryStateReader:
    def __init__(self) -> None:
        self.state = RepositoryState(
            git_available=True,
            baseline_commit="abc123",
            current_commit="def456",
            changed_paths=("docs/readme.md",),
            dirty=False,
        )

    def inspect(self, project_root: Path, baseline_commit: str | None) -> RepositoryState:
        return replace(self.state, baseline_commit=baseline_commit)


class FakeModelCatalog:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def list_models(self, api_key: str) -> tuple[ModelOption, ...]:
        self.calls.append(api_key)
        return (
            ModelOption(model_id="second-model", label="Second model"),
            ModelOption(model_id="test-model", label="Test model"),
        )


class FakeTestGapService:
    def __init__(self):
        self.calls = []

    @staticmethod
    def _artifact(run_id, api_node_id="api-gap"):
        return TestGapAnalysisArtifact(
            schemaVersion="test-gap-analysis/1.0",
            analysisId="gap-test",
            runId=run_id,
            planId="plan-test",
            planHash="a" * 64,
            coverageHash="b" * 64,
            generatedAt="2026-01-01T00:00:00Z",
            model="fake-model",
            promptVersion="test-gap-prompt/1.0",
            coverageCredit=False,
            selectedApiNodeIds=(api_node_id,),
            suggestions=(
                {
                    "apiNodeId": api_node_id,
                    "apiLabel": "ExampleGap",
                    "confidence": "low",
                    "uncoveredReason": (
                        {
                            "claim": "No recorded path.",
                            "citations": (
                                {
                                    "refId": "source-1",
                                    "startLine": 1,
                                    "endLine": 1,
                                },
                            ),
                        },
                    ),
                    "targetTestFile": None,
                    "changeStrategy": ("Review the API contract.",),
                    "fixturesAndMocks": (),
                    "setupSteps": (),
                    "assertions": ("Use a documented assertion.",),
                    "candidateGtest": "",
                    "assumptions": (),
                    "risks": (),
                    "missingEvidence": ("Behavior contract missing.",),
                },
            ),
            evidenceManifest=(),
        )

    def submit(
        self,
        run_id,
        *,
        actor_profile_ids,
        model_owner_id,
        selected_api_node_ids,
    ):
        if self.calls:
            raise InvalidStateTransitionError("AI test-gap analysis is already running")
        self.calls.append(
            (
                run_id,
                tuple(actor_profile_ids),
                model_owner_id,
                tuple(selected_api_node_ids),
            )
        )
        return {"status": "running", "error": None}

    def status(self, run_id, *, actor_profile_ids):
        return {"status": "completed" if self.calls else "idle", "error": None}

    def close(self):
        pass

    def get(self, run_id, *, actor_profile_ids):
        return self._artifact(run_id)

    def read_markdown(self, run_id, *, actor_profile_ids):
        return b"# AI Test Gap Analysis\n\nNo coverage credit.\n"


class WebApplicationTests(unittest.TestCase):
    def test_test_gap_routes_require_owner_csrf_and_forward_exact_ids(self):
        from tests.support import plan_payload

        cookie, csrf, principal = self.register("gap-owner")
        owner = principal["profile"]["profileId"]
        self.database.ensure_project("gap-project")
        run_dir = self.database.data_dir / "projects" / "gap-project" / "runs" / "gap-run"
        run_dir.mkdir(parents=True)
        plan = plan_payload(
            self.project_root,
            [{"nodeId": "api-gap", "name": "ExampleGap"}],
        )
        plan_path = run_dir / "plan.json"
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        coverage = b"{}"
        coverage_path = run_dir / "coverage.json"
        coverage_path.write_bytes(coverage)
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """INSERT INTO runs(run_id, project_id, initiated_by_profile_id,
                plan_id, plan_hash, plan_path, status, created_at, coverage_path, report_hash)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "gap-run",
                    "gap-project",
                    owner,
                    plan["planId"],
                    plan["confirmation"]["planHash"],
                    str(plan_path),
                    "completed",
                    "2026-01-01T00:00:00Z",
                    str(coverage_path),
                    hashlib.sha256(coverage).hexdigest(),
                ),
            )
        route = "/api/runs/gap-run/test-gaps"
        denied, _ = self.dispatch_json("POST", route, {"apiNodeIds": ["api-gap"]}, cookie=cookie)
        self.assertEqual(403, denied.status)
        other_cookie, other_csrf, _ = self.register("gap-other")
        denied, _ = self.dispatch_json(
            "POST",
            route,
            {"apiNodeIds": ["api-gap"]},
            cookie=other_cookie,
            csrf_token=other_csrf,
        )
        self.assertEqual(403, denied.status)
        response, result = self.dispatch_json(
            "POST",
            route,
            {"apiNodeIds": ["api-gap"]},
            cookie=cookie,
            csrf_token=csrf,
        )
        self.assertEqual(202, response.status, result)
        self.assertEqual("running", result["status"])
        call = self.test_gaps.calls[0]
        self.assertEqual("gap-run", call[0])
        self.assertIn(owner, call[1])
        self.assertEqual(owner, call[2])
        self.assertEqual(("api-gap",), call[3])
        duplicate, _ = self.dispatch_json(
            "POST", route, {"apiNodeIds": ["api-gap"]}, cookie=cookie, csrf_token=csrf
        )
        self.assertEqual(409, duplicate.status)
        denied, _ = self.dispatch_json("GET", f"{route}/status", cookie=other_cookie)
        self.assertEqual(403, denied.status)
        polled, job = self.dispatch_json("GET", f"{route}/status", cookie=cookie)
        self.assertEqual(200, polled.status, job)
        self.assertEqual("completed", job["status"])
        loaded, value = self.dispatch_json("GET", route, cookie=cookie)
        self.assertEqual(200, loaded.status, value)
        self.assertFalse(value["coverageCredit"])
        downloaded = self.application.dispatch("GET", f"{route}/download", {"Cookie": cookie})
        self.assertEqual(200, downloaded.status)
        self.assertIn(b"AI Test Gap Analysis", downloaded.body)
        self.assertIn("attachment", downloaded.headers["Content-Disposition"])

    def test_generate_report_requires_csrf_and_owner_and_publishes_markdown(self):
        from tests.support import plan_payload

        cookie, csrf, principal = self.register("report-owner")
        owner = principal["profile"]["profileId"]
        self.database.ensure_project("report-project")
        run_dir = self.database.data_dir / "projects" / "report-project" / "runs" / "report-run"
        run_dir.mkdir(parents=True)
        plan = plan_payload(self.project_root, [{"nodeId": "api-1", "name": "Example"}])
        plan_path = run_dir / "plan.json"
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        coverage = json.dumps(
            {
                "schema_version": "coverage/1.0",
                "generated_at": "2026-01-01T00:00:00Z",
                "analyzer_version": "test/1",
                "plan_id": plan["planId"],
                "plan_hash": plan["confirmation"]["planHash"],
                "snapshot_id": plan["graph"]["snapshotId"],
                "summary": {
                    "targetApiCount": 1,
                    "coverageCategories": {"not_covered": 1},
                    "pathRelations": {},
                    "wrapperStatusesWithinNotCovered": {},
                },
                "classifications": [{"api_node_id": "api-1", "coverage": "not_covered"}],
            }
        ).encode()
        coverage_path = run_dir / "coverage.json"
        coverage_path.write_bytes(coverage)
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """INSERT INTO runs(run_id, project_id, initiated_by_profile_id,
                plan_id, plan_hash, plan_path, status, created_at, coverage_path, report_hash)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "report-run",
                    "report-project",
                    owner,
                    plan["planId"],
                    plan["confirmation"]["planHash"],
                    str(plan_path),
                    "completed",
                    "2026-01-01T00:00:00Z",
                    str(coverage_path),
                    hashlib.sha256(coverage).hexdigest(),
                ),
            )
        pending = self.application.reports.request("report-run", actor_profile_id=owner)
        route = f"/api/reports/{pending.report_id}/generate"
        denied, _ = self.dispatch_json("POST", route, {}, cookie=cookie)
        self.assertEqual(403, denied.status)
        other_cookie, other_csrf, _ = self.register("report-other")
        denied, _ = self.dispatch_json(
            "POST", route, {}, cookie=other_cookie, csrf_token=other_csrf
        )
        self.assertEqual(403, denied.status)
        response, result = self.dispatch_json("POST", route, {}, cookie=cookie, csrf_token=csrf)
        self.assertEqual(200, response.status, result)
        self.assertEqual("completed", result["status"])
        downloaded = self.application.dispatch(
            "GET", f"/api/reports/{pending.report_id}/download", {"Cookie": cookie}
        )
        self.assertEqual(200, downloaded.status)
        self.assertIn(b"# API Coverage Report", downloaded.body)
        self.assertIn(".md", downloaded.headers["Content-Disposition"])
        self.assertEqual(coverage, coverage_path.read_bytes())

    def test_lost_model_connection_requires_reconnect_instead_of_canned_reply(self) -> None:
        cookie, csrf, principal = self.register("lost-connection")
        view = self.intake.start(
            IntakeRequest(
                profile_id=principal["profile"]["profileId"],
                project_id="connection-project",
                project_name="Connection project",
            )
        )
        view = self.intake.handle(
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
        self.intake.complete_index(view.session_id, self.indexer.index(self.project_root))
        self.dispatch_json(
            "POST",
            "/api/model-connection",
            {"apiKey": "test-key", "model": "test-model"},
            cookie=cookie,
            csrf_token=csrf,
        )
        self.application.conversation.close()  # Same credential loss as a server restart.
        response, value = self.dispatch_json(
            "POST",
            f"/api/intake/{view.session_id}/clarify",
            {"text": "netsocket"},
            cookie=cookie,
            csrf_token=csrf,
        )
        self.assertEqual(428, response.status)
        self.assertEqual("ModelConnectionRequiredError", value["error"])
        self.assertIn("Reconnect", value["detail"])

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.workspace_root = root / "workspace"
        self.build_root = self.workspace_root / "release-2026-09"
        self.project_root = self.build_root
        (self.project_root / "src").mkdir(parents=True)
        (self.project_root / "tests").mkdir()
        (self.project_root / "src" / "socket.c").write_text("int x;\n", encoding="utf-8")
        (self.project_root / "tests" / "test_socket.c").write_text("int y;\n", encoding="utf-8")
        self.database = AgentDatabase(root / "agent-data")
        self.memory = MemoryService(self.database)
        self.auth = AuthService(
            self.database,
            password_iterations=1_000,
            session_ttl=timedelta(hours=1),
            max_login_failures=3,
            max_registration_attempts=3,
        )
        self.indexer = FakeCodeGraphIndexer()
        self.intake = IntakeWorkflow(self.database, self.memory, self.indexer)
        self.repository_state = MutableRepositoryStateReader()
        self.model_catalog = FakeModelCatalog()
        self.test_gaps = FakeTestGapService()
        self.application = WebApplication(
            self.auth,
            self.intake,
            self.memory,
            conversation=ConversationAgent(base_url=MODEL_SERVICE_URL, catalog=self.model_catalog),
            test_gaps=self.test_gaps,
            freshness=PlanFreshnessService(
                self.database,
                self.intake,
            ),
            discovery=IntakeDiscovery(
                self.workspace_root,
                workspace_label="/srv/projects",
            ),
        )

    def tearDown(self) -> None:
        self.application.close()
        self.temporary.cleanup()

    def dispatch_json(
        self,
        method: str,
        path: str,
        payload: dict[str, object] | None = None,
        *,
        cookie: str | None = None,
        csrf_token: str | None = None,
        source_ip: str | None = None,
    ) -> tuple[WebResponse, dict[str, object]]:
        headers: dict[str, str] = {}
        if cookie:
            headers["Cookie"] = cookie
        if csrf_token:
            headers["X-CSRF-Token"] = csrf_token
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        response = self.application.dispatch(method, path, headers, body, source_ip=source_ip)
        return response, json.loads(response.body.decode("utf-8"))

    def wait_for_indexing(self, session_id: str, cookie: str) -> dict[str, object]:
        path = f"/api/intake/{session_id}"
        deadline = time.monotonic() + BACKGROUND_TIMEOUT
        _, intake = self.dispatch_json("GET", path, cookie=cookie)
        while intake["state"] == "INDEXING" and time.monotonic() < deadline:
            time.sleep(0.02)
            _, intake = self.dispatch_json("GET", path, cookie=cookie)
        return intake

    def register(self, username: str) -> tuple[str, str, dict[str, object]]:
        response, value = self.dispatch_json(
            "POST",
            "/api/auth/register",
            {
                "username": username,
                "password": "a secure password 1",
                "displayName": username.title(),
            },
        )
        self.assertEqual(201, response.status)
        cookie = response.headers["Set-Cookie"].split(";", 1)[0]
        return cookie, str(value["csrfToken"]), value

    def create_frozen_run(self, profile_id: str):
        view = self.intake.start(
            IntakeRequest(
                profile_id=profile_id,
                project_id="project-freshness",
                project_name="Example Project",
            )
        )
        view = self.intake.handle(
            view.session_id,
            ConfigurePaths(
                PathConfig(
                    project_root=str(self.project_root),
                    product_paths=("src",),
                    test_paths=("tests",),
                )
            ),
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

    def test_static_assets_and_unauthenticated_api(self) -> None:
        page = self.application.dispatch("GET", "/")
        script = self.application.dispatch("GET", "/assets/app.js")
        styles = self.application.dispatch("GET", "/assets/styles.css")
        missing, value = self.dispatch_json("GET", "/api/me")

        self.assertEqual(200, page.status)
        self.assertEqual("text/html; charset=utf-8", page.content_type)
        self.assertEqual(200, script.status)
        self.assertIn("javascript", script.content_type)
        self.assertEqual(200, styles.status)
        self.assertIn("css", styles.content_type)
        self.assertEqual(401, missing.status)
        self.assertEqual("AuthenticationError", value["error"])

    def test_guest_model_key_is_memory_only_and_allowed_over_internal_http(self) -> None:
        opened, session = self.dispatch_json("GET", "/api/session", source_ip="127.0.0.1")
        cookie = opened.headers["Set-Cookie"].split(";", 1)[0]
        csrf_token = str(session["csrfToken"])

        self.assertFalse(session["modelConnection"]["connected"])
        self.assertTrue(session["modelConnection"]["keyEntryAllowed"])
        self.assertEqual("models.example.com", session["modelConnection"]["provider"])
        self.assertEqual(MODEL_SERVICE_URL, session["modelConnection"]["baseUrl"])
        catalog_response, catalog = self.dispatch_json(
            "POST",
            "/api/model-catalog",
            {"apiKey": "sk-session-secret"},
            cookie=cookie,
            csrf_token=csrf_token,
            source_ip="127.0.0.1",
        )

        self.assertEqual(200, catalog_response.status)
        self.assertEqual("models.example.com", catalog["provider"])
        self.assertEqual(MODEL_SERVICE_URL, catalog["baseUrl"])
        self.assertEqual(["second-model", "test-model"], [item["id"] for item in catalog["models"]])
        self.assertNotIn("sk-session-secret", json.dumps(catalog))
        connected_response, connected = self.dispatch_json(
            "POST",
            "/api/model-connection",
            {
                "apiKey": "sk-session-secret",
                "model": "test-model",
            },
            cookie=cookie,
            csrf_token=csrf_token,
            source_ip="127.0.0.1",
        )

        self.assertEqual(200, connected_response.status)
        self.assertTrue(connected["connected"])
        self.assertEqual("models.example.com", connected["provider"])
        self.assertEqual("test-model", connected["model"])
        self.assertEqual(MODEL_SERVICE_URL, connected["baseUrl"])
        self.assertNotIn("sk-session-secret", json.dumps(connected))
        self.assertNotIn("sk-session-secret", self.database.db_path.read_bytes().decode("latin-1"))

        disconnected_response, disconnected = self.dispatch_json(
            "POST",
            "/api/model-connection/disconnect",
            {},
            cookie=cookie,
            csrf_token=csrf_token,
            source_ip="127.0.0.1",
        )
        self.assertEqual(200, disconnected_response.status)
        self.assertFalse(disconnected["connected"])

        remote_response, remote = self.dispatch_json(
            "POST",
            "/api/model-connection",
            {"apiKey": "sk-another-secret", "model": "second-model"},
            cookie=cookie,
            csrf_token=csrf_token,
            source_ip="10.0.0.8",
        )
        self.assertEqual(200, remote_response.status)
        self.assertTrue(remote["connected"])
        self.assertNotIn("sk-another-secret", json.dumps(remote))
        self.assertEqual(
            ["sk-session-secret", "sk-session-secret", "sk-another-secret"],
            self.model_catalog.calls,
        )

        override_response, override = self.dispatch_json(
            "POST",
            "/api/model-connection",
            {
                "apiKey": "sk-override-secret",
                "model": "test-model",
                "baseUrl": "https://untrusted.example/v1",
            },
            cookie=cookie,
            csrf_token=csrf_token,
        )
        self.assertEqual(400, override_response.status)
        self.assertIn("cannot be changed", override["detail"])

    def test_model_catalog_provider_failures_map_to_bad_gateway(self) -> None:
        opened, session = self.dispatch_json("GET", "/api/session")
        cookie = opened.headers["Set-Cookie"].split(";", 1)[0]

        self.application.conversation.catalog = Mock()
        self.application.conversation.catalog.list_models.side_effect = ModelProviderError(
            "The model catalog is unavailable"
        )
        response, value = self.dispatch_json(
            "POST",
            "/api/model-catalog",
            {"apiKey": "sk-session-secret"},
            cookie=cookie,
            csrf_token=str(session["csrfToken"]),
        )

        self.assertEqual(502, response.status)
        self.assertEqual("ModelProviderError", value["error"])
        self.assertNotIn("sk-session-secret", json.dumps(value))

    def test_without_a_model_service_url_no_model_can_be_connected(self) -> None:
        self.application.conversation = ConversationAgent(catalog=self.model_catalog)
        opened, session = self.dispatch_json("GET", "/api/session")
        cookie = opened.headers["Set-Cookie"].split(";", 1)[0]
        csrf_token = str(session["csrfToken"])

        self.assertFalse(session["modelConnection"]["connected"])
        self.assertEqual("", session["modelConnection"]["baseUrl"])
        for path, payload in (
            ("/api/model-catalog", {"apiKey": "sk-session-secret"}),
            ("/api/model-connection", {"apiKey": "sk-session-secret", "model": "test-model"}),
        ):
            response, value = self.dispatch_json(
                "POST", path, payload, cookie=cookie, csrf_token=csrf_token
            )
            self.assertEqual(400, response.status)
            self.assertIn("COVERAGE_AGENT_MODEL_SERVICE_URL", value["detail"])
        self.assertEqual([], self.model_catalog.calls)

    def test_model_failure_preserves_the_indexed_intake_for_connection_change_and_retry(
        self,
    ) -> None:
        opened, session = self.dispatch_json("GET", "/api/session")
        cookie = opened.headers["Set-Cookie"].split(";", 1)[0]
        csrf = str(session["csrfToken"])
        self.dispatch_json(
            "POST",
            "/api/model-connection",
            {"apiKey": "sk-session-secret", "model": "test-model"},
            cookie=cookie,
            csrf_token=csrf,
        )
        self.application.conversation.model = Mock()
        self.application.conversation.model.propose.side_effect = [
            ModelConversationError("Invalid Model name"),
            ClarificationProposal(
                mode="model",
                candidates=(),
                question=ClarificationQuestion(
                    key="agent-follow-up", prompt="Which public header?"
                ),
                draft=None,
            ),
        ]
        _, started = self.dispatch_json(
            "POST",
            "/api/intake/guided",
            {
                "buildRoot": "release-2026-09",
                "projectPath": "src",
                "testPath": "tests",
                "targetApi": "Net",
            },
            cookie=cookie,
            csrf_token=csrf,
        )
        intake = started["intake"]
        path = f"/api/intake/{intake['session_id']}"
        intake = self.wait_for_indexing(intake["session_id"], cookie)
        self.assertEqual("CLARIFYING", intake["state"])
        failed, value = self.dispatch_json(
            "POST", path + "/clarify", {"text": "Net"}, cookie=cookie, csrf_token=csrf
        )
        self.assertEqual(502, failed.status)
        self.assertEqual("ModelConversationError", value["error"])
        _, unchanged = self.dispatch_json("GET", path, cookie=cookie)
        self.assertEqual(intake, unchanged)
        connected, _ = self.dispatch_json(
            "POST",
            "/api/model-connection",
            {"apiKey": "sk-session-secret", "model": "second-model"},
            cookie=cookie,
            csrf_token=csrf,
        )
        self.assertEqual(200, connected.status)
        retried, result = self.dispatch_json(
            "POST", path + "/clarify", {"text": "Net"}, cookie=cookie, csrf_token=csrf
        )
        self.assertEqual(200, retried.status)
        self.assertEqual("Which public header?", result["question"]["prompt"])
        _, after_retry = self.dispatch_json("GET", path, cookie=cookie)
        self.assertEqual(intake, after_retry)

    def test_guest_can_complete_intake_and_keep_context_when_saving_to_profile(self) -> None:
        opened, session = self.dispatch_json("GET", "/api/session")
        guest_cookie = opened.headers["Set-Cookie"].split(";", 1)[0]
        guest_csrf = str(session["csrfToken"])
        self.dispatch_json(
            "POST",
            "/api/model-connection",
            {"apiKey": "test-session-key", "model": "test-model"},
            cookie=guest_cookie,
            csrf_token=guest_csrf,
        )

        self.assertIn(f"{GUEST_COOKIE}=", guest_cookie)
        self.assertFalse(session["authenticated"])
        self.assertEqual("/srv/projects", session["workspaceRoot"])
        started, guided = self.dispatch_json(
            "POST",
            "/api/intake/guided",
            {
                "buildRoot": "release-2026-09",
                "projectPath": "src",
                "testPath": "tests",
                "targetApi": "public_api.h",
            },
            cookie=guest_cookie,
            csrf_token=guest_csrf,
        )
        self.assertEqual(201, started.status)
        intake = guided["intake"]
        intake = self.wait_for_indexing(intake["session_id"], guest_cookie)
        self.assertEqual("CLARIFYING", intake["state"])
        self.assertEqual("release-2026-09", guided["inference"]["buildRoot"])
        self.assertEqual("src", guided["inference"]["projectPath"])
        self.assertEqual("tests", guided["inference"]["testPath"])
        self.assertEqual(["src"], guided["inference"]["productPaths"])

        clarified_response, clarified = self.dispatch_json(
            "POST",
            f"/api/intake/{intake['session_id']}/clarify",
            {
                "text": "public_api.h",
                "draft": guided["inference"]["intent"],
            },
            cookie=guest_cookie,
            csrf_token=guest_csrf,
        )
        self.assertEqual(200, clarified_response.status)
        draft = clarified["draft"]
        rejected, _ = self.dispatch_json(
            "POST",
            f"/api/intake/{intake['session_id']}/intent",
            {
                "revision": intake["revision"],
                "headers": draft["headers"],
                "category": "ExampleApi_",
            },
            cookie=guest_cookie,
            csrf_token=guest_csrf,
        )
        self.assertEqual(400, rejected.status)
        planned_response, planned = self.dispatch_json(
            "POST",
            f"/api/intake/{intake['session_id']}/intent",
            {
                "revision": intake["revision"],
                "headers": draft["headers"],
            },
            cookie=guest_cookie,
            csrf_token=guest_csrf,
        )
        self.assertEqual(200, planned_response.status)
        self.assertEqual("PLAN_REVIEW", planned["state"])

        confirmed_response, confirmed = self.dispatch_json(
            "POST",
            f"/api/intake/{intake['session_id']}/confirm",
            {"revision": planned["revision"]},
            cookie=guest_cookie,
            csrf_token=guest_csrf,
        )
        self.assertEqual(202, confirmed_response.status)
        analysis = confirmed["analysis"]
        confirmed = confirmed["intake"]
        deadline = time.monotonic() + BACKGROUND_TIMEOUT
        while analysis["status"] in {"planned", "analyzing"} and time.monotonic() < deadline:
            time.sleep(0.02)
            _, analysis = self.dispatch_json(
                "GET", f"/api/runs/{confirmed['run_id']}/analysis", cookie=guest_cookie
            )
        self.assertEqual("completed", analysis["status"], analysis.get("error"))
        self.assertEqual(2, len(analysis["report"]["classifications"]))
        downloaded = self.application.dispatch(
            "GET", f"/api/runs/{confirmed['run_id']}/coverage", {"Cookie": guest_cookie}
        )
        self.assertEqual(200, downloaded.status)
        self.assertIn("coverage.json", downloaded.headers["Content-Disposition"])
        self.assertEqual(analysis["report_hash"], hashlib.sha256(downloaded.body).hexdigest())
        requested_response, report = self.dispatch_json(
            "POST",
            f"/api/runs/{confirmed['run_id']}/report",
            {},
            cookie=guest_cookie,
            csrf_token=guest_csrf,
        )
        self.assertEqual(202, requested_response.status)
        # The server publishes the report itself; the browser request only finds it.
        deadline = time.monotonic() + BACKGROUND_TIMEOUT
        while report["status"] != "completed" and time.monotonic() < deadline:
            time.sleep(0.02)
            _, report = self.dispatch_json(
                "GET", f"/api/runs/{confirmed['run_id']}/report", cookie=guest_cookie
            )
        self.assertEqual("completed", report["status"], report.get("error"))
        content = self.application.dispatch(
            "GET",
            f"/api/reports/{report['report_id']}/content",
            {"Cookie": guest_cookie},
        )
        rejected, _ = self.dispatch_json(
            "POST",
            f"/api/reports/{report['report_id']}/save",
            {},
            cookie=guest_cookie,
            csrf_token=guest_csrf,
        )
        self.assertEqual(200, content.status)
        self.assertIn(b"# API Coverage Report", content.body)
        self.assertEqual(401, rejected.status)

        registered, account = self.dispatch_json(
            "POST",
            "/api/auth/register",
            {
                "username": "guest-owner",
                "password": "a secure password 1",
                "displayName": "Guest Owner",
            },
            cookie=guest_cookie,
        )
        account_cookie = registered.headers["Set-Cookie"].split(";", 1)[0]
        combined_cookie = f"{guest_cookie}; {account_cookie}"
        _, combined_session = self.dispatch_json("GET", "/api/session", cookie=combined_cookie)
        resumed, resumed_intake = self.dispatch_json(
            "GET",
            f"/api/intake/{intake['session_id']}",
            cookie=combined_cookie,
        )
        saved_response, saved = self.dispatch_json(
            "POST",
            f"/api/reports/{report['report_id']}/save",
            {},
            cookie=combined_cookie,
            csrf_token=str(combined_session["csrfToken"]),
        )

        self.assertTrue(combined_session["authenticated"])
        self.assertEqual(
            account["profile"]["profileId"], combined_session["account"]["profile"]["profileId"]
        )
        self.assertEqual(200, resumed.status)
        self.assertEqual("CONFIRMED", resumed_intake["state"])
        self.assertEqual(200, saved_response.status)
        self.assertTrue(saved["saved_to_profile"])

    def test_guest_can_browse_builds_and_paths_inside_the_configured_workspace(self) -> None:
        opened, _ = self.dispatch_json("GET", "/api/session")
        guest_cookie = opened.headers["Set-Cookie"].split(";", 1)[0]

        workspace_response, workspace = self.dispatch_json(
            "GET",
            "/api/directories",
            cookie=guest_cookie,
        )
        build_response, build = self.dispatch_json(
            "GET",
            "/api/directories?buildRoot=release-2026-09&path=.",
            cookie=guest_cookie,
        )

        self.assertEqual(200, workspace_response.status)
        self.assertEqual("/srv/projects", workspace["workspace_root"])
        self.assertEqual(".", workspace["path"])
        self.assertEqual(
            ["release-2026-09"],
            [item["path"] for item in workspace["directories"]],
        )
        self.assertEqual(200, build_response.status)
        self.assertEqual("release-2026-09", build["build_root"])
        self.assertEqual(".", build["path"])
        self.assertIsNone(build["parent"])
        self.assertEqual(
            ["src", "tests"],
            [item["path"] for item in build["directories"]],
        )

    def test_guided_intake_rejects_absolute_and_escaping_build_roots(self) -> None:
        opened, session = self.dispatch_json("GET", "/api/session")
        guest_cookie = opened.headers["Set-Cookie"].split(";", 1)[0]
        guest_csrf = str(session["csrfToken"])

        absolute_response, absolute = self.dispatch_json(
            "POST",
            "/api/intake/guided",
            {
                "buildRoot": str(self.build_root),
                "projectPath": "src",
                "testPath": "tests",
                "targetApi": "ExampleApi_",
            },
            cookie=guest_cookie,
            csrf_token=guest_csrf,
        )
        escaping_response, escaping = self.dispatch_json(
            "POST",
            "/api/intake/guided",
            {
                "buildRoot": "../release-2026-09",
                "projectPath": "src",
                "testPath": "tests",
                "targetApi": "ExampleApi_",
            },
            cookie=guest_cookie,
            csrf_token=guest_csrf,
        )

        self.assertEqual(400, absolute_response.status)
        self.assertIn("relative to Workspace Root", absolute["detail"])
        self.assertEqual(400, escaping_response.status)
        self.assertIn("inside Workspace Root", escaping["detail"])

    def test_register_sets_session_cookie_and_never_returns_password(self) -> None:
        response, value = self.dispatch_json(
            "POST",
            "/api/auth/register",
            {
                "username": "developer",
                "password": "a secure password 1",
                "displayName": "Developer",
            },
        )

        self.assertEqual(201, response.status)
        self.assertEqual("application/json; charset=utf-8", response.content_type)
        cookie = response.headers["Set-Cookie"]
        self.assertIn(f"{SESSION_COOKIE}=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("Secure", cookie)
        self.assertNotIn("password", json.dumps(value).lower())

    def test_login_rate_limit_is_reported_without_echoing_credentials(self) -> None:
        self.register("limited-developer")
        last_response = None
        last_value = None
        for _ in range(3):
            last_response, last_value = self.dispatch_json(
                "POST",
                "/api/auth/login",
                {"username": "limited-developer", "password": "wrong password"},
            )

        self.assertEqual(429, last_response.status)
        self.assertEqual("AuthenticationRateLimitError", last_value["error"])
        self.assertNotIn("wrong password", json.dumps(last_value))

    def test_registration_rate_limit_uses_the_tcp_source_ip(self) -> None:
        for username in ("register-a", "register-b"):
            response, _ = self.dispatch_json(
                "POST",
                "/api/auth/register",
                {"username": username, "password": "a secure password 1"},
                source_ip="10.0.0.7",
            )
            self.assertEqual(201, response.status)

        response, value = self.dispatch_json(
            "POST",
            "/api/auth/register",
            {"username": "register-c", "password": "a secure password 1"},
            source_ip="10.0.0.7",
        )

        self.assertEqual(429, response.status)
        self.assertEqual("AuthenticationRateLimitError", value["error"])

    def test_close_releases_index_jobs(self) -> None:
        index_jobs = Mock()
        analysis = Mock()
        application = WebApplication(
            self.auth,
            self.intake,
            self.memory,
            index_jobs=index_jobs,
            analysis=analysis,
        )

        application.close()

        index_jobs.close.assert_called_once_with()
        analysis.close.assert_called_once_with()

    def test_run_analysis_routes_use_the_authenticated_profile(self) -> None:
        cookie, csrf_token, principal = self.register("analysis-developer")
        frozen = self.create_frozen_run(principal["profile"]["profileId"])
        original = self.application.analysis
        analysis = Mock()
        analysis.get.return_value = {"run_id": frozen.run_id, "status": "completed"}
        analysis.submit.return_value = {"run_id": frozen.run_id, "status": "analyzing"}
        self.application.analysis = analysis
        original.close()

        get_response, _ = self.dispatch_json(
            "GET", f"/api/runs/{frozen.run_id}/analysis", cookie=cookie
        )
        post_response, _ = self.dispatch_json(
            "POST",
            f"/api/runs/{frozen.run_id}/analyze",
            {},
            cookie=cookie,
            csrf_token=csrf_token,
        )

        self.assertEqual(200, get_response.status)
        self.assertEqual(202, post_response.status)
        analysis.get.assert_called_once_with(frozen.run_id)
        analysis.submit.assert_called_once_with(
            frozen.run_id, actor_profile_id=principal["profile"]["profileId"]
        )

    def test_error_response_redacts_credential_like_details(self) -> None:
        response = self.application._error_response(
            AccountValidationError("password=correct-horse")
        )

        self.assertNotIn(b"correct-horse", response.body)
        self.assertIn(b"[REDACTED]", response.body)

    def test_authenticated_mutation_requires_csrf(self) -> None:
        cookie, csrf_token, _ = self.register("developer")
        rejected, value = self.dispatch_json(
            "POST",
            "/api/intake/start",
            {"projectId": "project-1", "projectName": "Example Project"},
            cookie=cookie,
        )
        accepted, _ = self.dispatch_json(
            "POST",
            "/api/intake/start",
            {"projectId": "project-1", "projectName": "Example Project"},
            cookie=cookie,
            csrf_token=csrf_token,
        )

        self.assertEqual(403, rejected.status)
        self.assertEqual("AuthorizationError", value["error"])
        self.assertEqual(201, accepted.status)

    def test_freshness_routes_keep_shared_runs_and_new_intakes_profile_owned(self) -> None:
        owner_cookie, owner_csrf, owner = self.register("freshness-owner")
        follower_cookie, follower_csrf, follower = self.register("freshness-follower")
        frozen = self.create_frozen_run(owner["profile"]["profileId"])
        original_plan = json.dumps(frozen.frozen_plan, sort_keys=True)

        reusable_response, reusable = self.dispatch_json(
            "GET",
            f"/api/runs/{frozen.run_id}/freshness",
            cookie=follower_cookie,
        )
        rejected_response, rejected = self.dispatch_json(
            "POST",
            f"/api/runs/{frozen.run_id}/followup",
            {},
            cookie=follower_cookie,
        )
        direct_response, direct = self.dispatch_json(
            "POST",
            f"/api/runs/{frozen.run_id}/followup",
            {},
            cookie=follower_cookie,
            csrf_token=follower_csrf,
        )

        self.assertEqual(200, reusable_response.status)
        self.assertEqual("reusable", reusable["impact"])
        self.assertEqual(403, rejected_response.status)
        self.assertEqual("AuthorizationError", rejected["error"])
        self.assertEqual(200, direct_response.status)
        self.assertIsNone(direct["intake"])

        (self.project_root / "src/socket.c").write_text("int changed;\n")
        review_response, review = self.dispatch_json(
            "GET",
            f"/api/runs/{frozen.run_id}/freshness",
            cookie=follower_cookie,
        )
        review_start_response, review_start = self.dispatch_json(
            "POST",
            f"/api/runs/{frozen.run_id}/followup",
            {},
            cookie=follower_cookie,
            csrf_token=follower_csrf,
        )

        self.assertEqual(200, review_response.status)
        self.assertEqual("review", review["impact"])
        self.assertEqual(201, review_start_response.status)
        review_intake = review_start["intake"]
        self.assertEqual("INDEXING", review_intake["state"])
        self.assertEqual(follower["profile"]["profileId"], review_intake["profile_id"])
        self.assertEqual(frozen.run_id, review_intake["parent_run_id"])
        self.assertTrue(review_intake["review_fields"])
        self.assertEqual(original_plan, json.dumps(frozen.frozen_plan, sort_keys=True))

        self.application.index_jobs.close()
        (self.project_root / "tests" / "test_socket.c").unlink()
        (self.project_root / "tests").rmdir()
        invalid_response, invalid = self.dispatch_json(
            "GET",
            f"/api/runs/{frozen.run_id}/freshness",
            cookie=owner_cookie,
        )
        invalid_start_response, invalid_start = self.dispatch_json(
            "POST",
            f"/api/runs/{frozen.run_id}/followup",
            {},
            cookie=owner_cookie,
            csrf_token=owner_csrf,
        )

        self.assertEqual(200, invalid_response.status)
        self.assertEqual("invalid", invalid["impact"])
        self.assertEqual(201, invalid_start_response.status)
        invalid_intake = invalid_start["intake"]
        self.assertEqual("PATH_PENDING", invalid_intake["state"])
        self.assertEqual(owner["profile"]["profileId"], invalid_intake["profile_id"])
        self.assertEqual(frozen.run_id, invalid_intake["parent_run_id"])
        self.assertIsNone(invalid_intake["path_config"])

    def test_account_cannot_access_another_profiles_intake(self) -> None:
        first_cookie, first_csrf, first = self.register("developer-a")
        second_cookie, _, second = self.register("developer-b")
        started, intake = self.dispatch_json(
            "POST",
            "/api/intake/start",
            {"projectId": "project-1", "projectName": "Example Project"},
            cookie=first_cookie,
            csrf_token=first_csrf,
        )
        forbidden, value = self.dispatch_json(
            "GET",
            f"/api/intake/{intake['session_id']}",
            cookie=second_cookie,
        )

        self.assertEqual(201, started.status)
        self.assertNotEqual(first["profile"], second["profile"])
        self.assertEqual(403, forbidden.status)
        self.assertEqual("AuthorizationError", value["error"])

    def test_workspace_lists_only_owned_sessions_and_uses_resume_module(self) -> None:
        first_cookie, first_csrf, _ = self.register("developer-a")
        second_cookie, _, _ = self.register("developer-b")
        _, intake = self.dispatch_json(
            "POST",
            "/api/intake/start",
            {"projectId": "project-1", "projectName": "Example Project"},
            cookie=first_cookie,
            csrf_token=first_csrf,
        )

        listed, workspace = self.dispatch_json("GET", "/api/workspace", cookie=first_cookie)
        resumed, resumed_view = self.dispatch_json(
            "GET",
            f"/api/workspace/{intake['session_id']}/resume",
            cookie=first_cookie,
        )
        other_listed, other_workspace = self.dispatch_json(
            "GET", "/api/workspace", cookie=second_cookie
        )
        forbidden, value = self.dispatch_json(
            "GET",
            f"/api/workspace/{intake['session_id']}/resume",
            cookie=second_cookie,
        )

        self.assertEqual(200, listed.status)
        self.assertEqual(
            [intake["session_id"]],
            [item["session_id"] for item in workspace["resumable_sessions"]],
        )
        self.assertEqual(200, resumed.status)
        self.assertEqual(intake["session_id"], resumed_view["session_id"])
        self.assertEqual(200, other_listed.status)
        self.assertEqual([], other_workspace["resumable_sessions"])
        self.assertEqual(403, forbidden.status)
        self.assertEqual("AuthorizationError", value["error"])

    def test_paths_flow_uses_authenticated_profile(self) -> None:
        cookie, csrf_token, principal = self.register("developer")
        _, intake = self.dispatch_json(
            "POST",
            "/api/intake/start",
            {"projectId": "project-1", "projectName": "Example Project"},
            cookie=cookie,
            csrf_token=csrf_token,
        )
        response, configured = self.dispatch_json(
            "POST",
            f"/api/intake/{intake['session_id']}/paths",
            {
                "revision": intake["revision"],
                "projectRoot": str(self.project_root),
                "productPaths": ["src"],
                "testPaths": ["tests"],
            },
            cookie=cookie,
            csrf_token=csrf_token,
        )

        self.assertEqual(200, response.status)
        self.assertEqual("INDEXING", configured["state"])
        self.assertEqual(principal["profile"]["profileId"], configured["profile_id"])
        status_response, job = self.dispatch_json(
            "GET",
            f"/api/intake/{intake['session_id']}/index-status",
            cookie=cookie,
        )
        self.assertEqual(200, status_response.status)
        self.assertIn(job["state"], {"queued", "running", "succeeded"})
        self.assertNotIn("clientProgress", job)
        current = self.wait_for_indexing(intake["session_id"], cookie)
        self.assertEqual("CLARIFYING", current["state"])
        self.assertEqual(4, current["repository_catalog"]["symbol_count"])

    def test_intent_endpoint_preserves_structured_plan_fields(self) -> None:
        cookie, csrf_token, _ = self.register("structured-developer")
        _, intake = self.dispatch_json(
            "POST",
            "/api/intake/start",
            {"projectId": "project-structured", "projectName": "Example Project"},
            cookie=cookie,
            csrf_token=csrf_token,
        )
        self.dispatch_json(
            "POST",
            f"/api/intake/{intake['session_id']}/paths",
            {
                "revision": intake["revision"],
                "projectRoot": str(self.project_root),
                "productPaths": ["src"],
                "testPaths": ["tests"],
            },
            cookie=cookie,
            csrf_token=csrf_token,
        )
        current = self.wait_for_indexing(intake["session_id"], cookie)
        self.assertEqual("CLARIFYING", current["state"])

        response, planned = self.dispatch_json(
            "POST",
            f"/api/intake/{intake['session_id']}/intent",
            {
                "revision": current["revision"],
                "headers": ["public_api.h"],
            },
            cookie=cookie,
            csrf_token=csrf_token,
        )

        self.assertEqual(200, response.status)
        target = planned["plan_preview"]["target"]
        self.assertEqual(["src/public_api.h"], target["headers"])
        self.assertEqual({"headers", "apis"}, set(target))
        self.assertEqual(2, len(target["apis"]))

    def test_clarifier_returns_bounded_candidates_and_persists_only_structured_answer(self) -> None:
        cookie, csrf_token, _ = self.register("clarifier-developer")
        from codecoverage_agent.intake.clarifier import IntakeClarifier

        self.application.conversation.model = Mock()
        self.application.conversation.model.propose.side_effect = (
            lambda connection, context, input_value, candidates: IntakeClarifier().propose(
                context, input_value
            )
        )
        self.dispatch_json(
            "POST",
            "/api/model-connection",
            {"apiKey": "test-session-key", "model": "test-model"},
            cookie=cookie,
            csrf_token=csrf_token,
        )
        _, intake = self.dispatch_json(
            "POST",
            "/api/intake/start",
            {"projectId": "project-clarifier", "projectName": "Example Project"},
            cookie=cookie,
            csrf_token=csrf_token,
        )
        _, current = self.dispatch_json(
            "POST",
            f"/api/intake/{intake['session_id']}/paths",
            {
                "revision": intake["revision"],
                "projectRoot": str(self.project_root),
                "productPaths": ["src"],
                "testPaths": ["tests"],
            },
            cookie=cookie,
            csrf_token=csrf_token,
        )
        current = self.wait_for_indexing(intake["session_id"], cookie)
        self.assertEqual("CLARIFYING", current["state"])

        raw_input = "Analyze the Example API; the exact area is unclear"
        response, proposal = self.dispatch_json(
            "POST",
            f"/api/intake/{intake['session_id']}/clarify",
            {
                "text": raw_input,
                "draft": {
                    "headers": [],
                },
            },
            cookie=cookie,
            csrf_token=csrf_token,
        )

        self.assertEqual(200, response.status)
        self.assertEqual("target-headers", proposal["question"]["key"])
        self.assertGreaterEqual(len(proposal["candidates"]), 1)
        self.assertIsNone(proposal["draft"])

        rejected_response, follow_up = self.dispatch_json(
            "POST",
            f"/api/intake/{intake['session_id']}/clarify",
            {
                "text": "None of these match the APIs used by the test folder",
                "rejectedCandidateIds": [
                    candidate["candidate_id"] for candidate in proposal["candidates"]
                ],
            },
            cookie=cookie,
            csrf_token=csrf_token,
        )
        self.assertEqual(200, rejected_response.status)
        self.assertEqual("target-definition", follow_up["question"]["key"])
        self.assertEqual([], follow_up["candidates"])
        self.assertIn("Test Path", follow_up["question"]["prompt"])

        chosen = proposal["candidates"][0]
        draft = chosen["draft"]
        _, planned = self.dispatch_json(
            "POST",
            f"/api/intake/{intake['session_id']}/intent",
            {
                "revision": current["revision"],
                "headers": draft["headers"],
                "clarificationAnswers": [
                    {
                        "questionKey": proposal["question"]["key"],
                        "answerSource": "candidate",
                        "candidateId": chosen["candidate_id"],
                        "value": {"headers": draft["headers"]},
                    }
                ],
            },
            cookie=cookie,
            csrf_token=csrf_token,
        )

        clarification = planned["plan_preview"]["provenance"]["clarification"]
        self.assertEqual(1, clarification["rounds"])
        self.assertEqual(["target-headers"], clarification["questionKeys"])
        self.assertEqual("candidate", planned["clarification_answers"][0]["answer_source"])
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM intake_sessions WHERE session_id = ?",
                (intake["session_id"],),
            ).fetchone()
        persisted = " ".join(str(value) for value in tuple(row) if value is not None)
        self.assertNotIn(raw_input, persisted)
        self.assertIn("target-headers", row["questions_json"])
        self.assertIn(draft["headers"][0], row["questions_json"])

    def test_model_header_card_can_be_submitted_as_a_structured_selection(self) -> None:
        import httpx

        from codecoverage_agent.intake import QGenieConversationModel

        def respond(request):
            inputs = json.loads(json.loads(request.content)["input"])
            return httpx.Response(
                200,
                json={
                    "output_text": json.dumps(
                        {
                            "action": "ask",
                            "message": "Which header defines your scope?",
                            "candidateIds": [inputs["candidates"][0]["candidateId"]],
                            "selectedCandidateIds": [],
                        }
                    )
                },
            )

        client = httpx.Client(transport=httpx.MockTransport(respond))
        self.addCleanup(client.close)
        self.application.conversation.model = QGenieConversationModel(client=client)
        opened, session = self.dispatch_json("GET", "/api/session")
        cookie = opened.headers["Set-Cookie"].split(";", 1)[0]
        csrf = session["csrfToken"]
        self.dispatch_json(
            "POST",
            "/api/model-connection",
            {"apiKey": "test-key", "model": "test-model"},
            cookie=cookie,
            csrf_token=csrf,
        )
        _, started = self.dispatch_json(
            "POST",
            "/api/intake/guided",
            {
                "buildRoot": "release-2026-09",
                "projectPath": "src",
                "testPath": "tests",
                "targetApi": "Example",
            },
            cookie=cookie,
            csrf_token=csrf,
        )
        intake = started["intake"]
        path = f"/api/intake/{intake['session_id']}"
        intake = self.wait_for_indexing(intake["session_id"], cookie)
        self.assertEqual("CLARIFYING", intake["state"])
        response, proposal = self.dispatch_json(
            "POST", path + "/clarify", {"text": "Example"}, cookie=cookie, csrf_token=csrf
        )
        self.assertEqual(200, response.status)
        chosen = proposal["candidates"][0]
        response, planned = self.dispatch_json(
            "POST",
            path + "/intent",
            {
                "revision": intake["revision"],
                "headers": chosen["draft"]["headers"],
                "clarificationAnswers": [
                    {
                        "questionKey": proposal["question"]["key"],
                        "answerSource": "candidate",
                        "candidateId": chosen["candidate_id"],
                        "value": chosen["draft"],
                    }
                ],
            },
            cookie=cookie,
            csrf_token=csrf,
        )
        self.assertEqual(200, response.status, planned)
        self.assertEqual("PLAN_REVIEW", planned["state"])
        self.assertEqual(
            ["target-headers"],
            planned["plan_preview"]["provenance"]["clarification"]["questionKeys"],
        )

        self.application.conversation.model = Mock()
        self.application.conversation.model.propose.return_value = ClarificationProposal(
            mode="model",
            candidates=(),
            question=ClarificationQuestion(key="target-headers", prompt="Which other area?"),
            draft=None,
        )
        response, _ = self.dispatch_json(
            "POST",
            path + "/clarify",
            {
                "text": "Find more",
                "selectedHeaders": chosen["draft"]["headers"],
                "suggestionsOnly": True,
            },
            cookie=cookie,
            csrf_token=csrf,
        )
        self.assertEqual(200, response.status)
        call = self.application.conversation.model.propose.call_args.args
        self.assertEqual(chosen["draft"], call[1].current_intent)
        self.assertTrue(call[2].suggestions_only)
        self.assertNotIn(chosen["candidate_id"], [c.candidate_id for c in call[3]])
        response, _ = self.dispatch_json(
            "POST",
            path + "/clarify",
            {
                "text": "Find more",
                "selectedHeaders": [],
            },
            cookie=cookie,
            csrf_token=csrf,
        )
        self.assertEqual(200, response.status)
        self.assertEqual(
            {"headers": []},
            self.application.conversation.model.propose.call_args.args[1].current_intent,
        )
        for selected in ("src/public_api.h", ["../../outside.h"], [42]):
            response, _ = self.dispatch_json(
                "POST",
                path + "/clarify",
                {
                    "text": "Find more",
                    "selectedHeaders": selected,
                },
                cookie=cookie,
                csrf_token=csrf,
            )
            self.assertEqual(400, response.status)
        _, unchanged = self.dispatch_json("GET", path, cookie=cookie)
        self.assertEqual(planned, unchanged)

    def test_memory_view_and_management_are_profile_owned_and_immediate(self) -> None:
        first_cookie, first_csrf, first = self.register("memory-owner")
        second_cookie, second_csrf, _ = self.register("memory-other")
        profile_id = first["profile"]["profileId"]
        self.database.ensure_project("project-memory", "Example Project")
        self.memory.record(
            [
                MemoryObservation(
                    observation_id="obs-category",
                    profile_id=profile_id,
                    project_id="project-memory",
                    kind=MemoryKind.CONFIRMED_PROJECT,
                    key="category",
                    value={
                        "definition": "ExampleApi_",
                        "matchRule": "prefix",
                        "patterns": ["ExampleApi_"],
                    },
                    signal=SignalKind.HARD,
                    source_type="plan-confirmation",
                    source_id="plan-memory",
                    observed_at=utc_now(),
                ),
                MemoryObservation(
                    observation_id="obs-paths",
                    profile_id=profile_id,
                    project_id="project-memory",
                    kind=MemoryKind.CONFIRMED_PROJECT,
                    key="productPaths",
                    value=["src"],
                    signal=SignalKind.HARD,
                    source_type="plan-confirmation",
                    source_id="plan-memory",
                    observed_at=utc_now(),
                ),
            ]
        )

        viewed, memory = self.dispatch_json(
            "GET",
            "/api/memory?projectId=project-memory",
            cookie=first_cookie,
        )
        other_viewed, other_memory = self.dispatch_json(
            "GET",
            "/api/memory?projectId=project-memory",
            cookie=second_cookie,
        )

        self.assertEqual(200, viewed.status)
        self.assertEqual(
            {"obs-category", "obs-paths"},
            {item["observation_id"] for item in memory["observations"]},
        )
        self.assertEqual(200, other_viewed.status)
        self.assertEqual([], other_memory["observations"])

        missing_csrf, _ = self.dispatch_json(
            "POST",
            "/api/memory/apply",
            {
                "operation": "pin",
                "observationId": "obs-category",
                "projectId": "project-memory",
            },
            cookie=first_cookie,
        )
        forbidden, forbidden_value = self.dispatch_json(
            "POST",
            "/api/memory/apply",
            {
                "operation": "pin",
                "observationId": "obs-category",
                "projectId": "project-memory",
            },
            cookie=second_cookie,
            csrf_token=second_csrf,
        )
        self.assertEqual(403, missing_csrf.status)
        self.assertEqual(404, forbidden.status)
        self.assertEqual("NotFoundError", forbidden_value["error"])

        corrected, memory = self.dispatch_json(
            "POST",
            "/api/memory/apply",
            {
                "operation": "correct",
                "observationId": "obs-category",
                "replacementValue": {
                    "definition": "ExampleTest_",
                    "matchRule": "prefix",
                    "patterns": ["ExampleTest_"],
                },
                "projectId": "project-memory",
            },
            cookie=first_cookie,
            csrf_token=first_csrf,
        )
        self.assertEqual(200, corrected.status)
        self.assertEqual(
            "ExampleTest_",
            memory["context"]["confirmed_project"]["category"]["definition"],
        )
        replacement = next(item for item in memory["observations"] if item["key"] == "category")
        self.assertEqual("user-correction", replacement["source_type"])

        pinned, memory = self.dispatch_json(
            "POST",
            "/api/memory/apply",
            {
                "operation": "pin",
                "observationId": replacement["observation_id"],
                "projectId": "project-memory",
            },
            cookie=first_cookie,
            csrf_token=first_csrf,
        )
        self.assertEqual(200, pinned.status)
        self.assertTrue(
            next(
                item
                for item in memory["observations"]
                if item["observation_id"] == replacement["observation_id"]
            )["pinned"]
        )

        unpinned, memory = self.dispatch_json(
            "POST",
            "/api/memory/apply",
            {
                "operation": "unpin",
                "observationId": replacement["observation_id"],
                "projectId": "project-memory",
            },
            cookie=first_cookie,
            csrf_token=first_csrf,
        )
        self.assertEqual(200, unpinned.status)
        self.assertFalse(
            next(
                item
                for item in memory["observations"]
                if item["observation_id"] == replacement["observation_id"]
            )["pinned"]
        )

        retracted, memory = self.dispatch_json(
            "POST",
            "/api/memory/apply",
            {
                "operation": "retract",
                "observationId": "obs-paths",
                "projectId": "project-memory",
            },
            cookie=first_cookie,
            csrf_token=first_csrf,
        )
        self.assertEqual(200, retracted.status)
        self.assertNotIn("productPaths", memory["context"]["confirmed_project"])

        disabled, memory = self.dispatch_json(
            "POST",
            "/api/memory/apply",
            {
                "operation": "disable-learning",
                "kind": "affinity",
                "projectId": "project-memory",
            },
            cookie=first_cookie,
            csrf_token=first_csrf,
        )
        self.assertEqual(200, disabled.status)
        affinity = next(item for item in memory["learning_settings"] if item["kind"] == "affinity")
        self.assertFalse(affinity["enabled"])

    def test_logout_revokes_session_and_expires_cookie(self) -> None:
        cookie, csrf_token, _ = self.register("developer")
        response, _ = self.dispatch_json(
            "POST",
            "/api/auth/logout",
            {},
            cookie=cookie,
            csrf_token=csrf_token,
        )
        rejected, _ = self.dispatch_json("GET", "/api/me", cookie=cookie)

        self.assertEqual(200, response.status)
        self.assertIn("Max-Age=0", response.headers["Set-Cookie"])
        self.assertEqual(401, rejected.status)

    def test_invalid_json_is_rejected(self) -> None:
        response = self.application.dispatch("POST", "/api/auth/register", body=b"not-json")
        value = json.loads(response.body.decode("utf-8"))

        self.assertEqual(400, response.status)
        self.assertEqual("AccountValidationError", value["error"])

    def test_oversized_body_is_rejected(self) -> None:
        response = self.application.dispatch(
            "POST", "/api/auth/register", body=b"x" * (MAX_BODY_BYTES + 1)
        )
        value = json.loads(response.body.decode("utf-8"))

        self.assertEqual(400, response.status)
        self.assertEqual("AccountValidationError", value["error"])

    def test_secure_cookie_is_opt_in_for_https_deployment(self) -> None:
        secure_application = WebApplication(
            self.auth,
            self.application.intake,
            self.memory,
            secure_cookie=True,
        )
        response = secure_application.dispatch(
            "POST",
            "/api/auth/register",
            body=json.dumps(
                {
                    "username": "secure-user",
                    "password": "a secure password 1",
                    "displayName": "Secure User",
                }
            ).encode("utf-8"),
        )

        self.assertEqual(201, response.status)
        self.assertIn("Secure", response.headers["Set-Cookie"])


if __name__ == "__main__":
    unittest.main()
