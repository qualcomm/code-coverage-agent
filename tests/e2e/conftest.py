# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""App builder for Intake end-to-end scenarios."""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import pytest

from codecoverage_agent.database import AgentDatabase
from codecoverage_agent.identity import AuthService
from codecoverage_agent.intake import (
    ConversationAgent,
    IntakeDiscovery,
    IntakeWorkflow,
    PlanFreshnessService,
    QGenieConversationModel,
    QGenieModelCatalog,
)
from codecoverage_agent.memory import MemoryService
from codecoverage_agent.web import WebApplication, WebResponse
from tests.e2e.manifest_indexer import ManifestCodeGraphIndexer
from tests.e2e.scripted_qgenie import MODEL_ID, ScriptedQGenie
from tests.support import MODEL_SERVICE_URL

FIXTURE = Path(__file__).parents[1] / "fixtures" / "intake_multimodule_project"
EXPECTATIONS = json.loads((FIXTURE / "expectations.json").read_text(encoding="utf-8"))
WORKSPACE_LABEL = "/srv/projects/e2e"


@dataclass
class Harness:
    application: WebApplication
    qgenie: ScriptedQGenie
    indexer: ManifestCodeGraphIndexer
    database: AgentDatabase
    build_root: Path
    cookie: str = ""
    csrf: str = ""
    responses: list[bytes] = field(default_factory=list)

    def request(
        self, method: str, path: str, payload: dict | None = None, *, cookie: str | None = None
    ) -> tuple[WebResponse, dict]:
        response = self.raw(method, path, payload, cookie=cookie)
        return response, json.loads(response.body.decode("utf-8"))

    def raw(
        self, method: str, path: str, payload: dict | None = None, *, cookie: str | None = None
    ) -> WebResponse:
        headers = {"Cookie": cookie if cookie is not None else self.cookie}
        if self.csrf:
            headers["X-CSRF-Token"] = self.csrf
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        response = self.application.dispatch(method, path, headers, body)
        self.responses.append(response.body)
        for value in response.headers.values():
            self.responses.append(str(value).encode("utf-8"))
        return response

    def open_guest(self) -> dict:
        response, session = self.request("GET", "/api/session", cookie="")
        self.cookie = response.headers["Set-Cookie"].split(";", 1)[0]
        self.csrf = str(session["csrfToken"])
        return session

    def connect(self) -> dict:
        response, value = self.request(
            "POST", "/api/model-connection", {"apiKey": self.qgenie.api_key, "model": MODEL_ID}
        )
        assert response.status == 200, value
        return value

    def wait_for(self, session_id: str, pending: str = "INDEXING") -> dict:
        # Generous upper bound for slow CI disks; the loop exits early.
        deadline = time.monotonic() + 60
        _, view = self.request("GET", f"/api/intake/{session_id}")
        while view["state"] == pending and time.monotonic() < deadline:
            time.sleep(0.02)
            _, view = self.request("GET", f"/api/intake/{session_id}")
        return view

    def start_intake(self, test_paths: tuple[str, ...] | None = None) -> dict:
        """Start an Intake with every Test Path, including the nested one."""
        response, view = self.request(
            "POST", "/api/intake/start", {"projectId": "e2e-multimodule", "projectName": "E2E"}
        )
        assert response.status == 201, view
        response, view = self.request(
            "POST",
            f"/api/intake/{view['session_id']}/paths",
            {
                "revision": view["revision"],
                "projectRoot": str(self.build_root),
                "productPaths": EXPECTATIONS["productPaths"],
                "testPaths": list(test_paths or EXPECTATIONS["testPaths"]),
            },
        )
        assert response.status == 200, view
        view = self.wait_for(view["session_id"])
        assert view["state"] == "CLARIFYING", view.get("error")
        return view

    def clarify(self, view: dict, text: str, **payload: object) -> tuple[WebResponse, dict]:
        return self.request(
            "POST", f"/api/intake/{view['session_id']}/clarify", {"text": text, **payload}
        )

    def define(self, view: dict, headers: list[str]) -> tuple[WebResponse, dict]:
        return self.request(
            "POST",
            f"/api/intake/{view['session_id']}/intent",
            {"revision": view["revision"], "headers": headers},
        )

    def view(self, session_id: str) -> dict:
        return self.request("GET", f"/api/intake/{session_id}")[1]

    def assert_no_key_leak(self) -> None:
        secret = self.qgenie.api_key.encode("utf-8")
        assert not any(secret in body for body in self.responses), "API key reached the browser"
        for recorded in self.qgenie.requests:
            assert secret not in recorded.body


def build_harness(tmp_path: Path, *, connection_ttl: timedelta = timedelta(hours=1)) -> Harness:
    workspace = tmp_path / "workspace"
    build_root = workspace / EXPECTATIONS["buildRoot"]
    shutil.copytree(FIXTURE, build_root)
    database = AgentDatabase(tmp_path / "agent-data")
    memory = MemoryService(database)
    auth = AuthService(
        database,
        password_iterations=1_000,
        session_ttl=timedelta(hours=1),
        max_login_failures=3,
        max_registration_attempts=3,
    )
    indexer = ManifestCodeGraphIndexer()
    intake = IntakeWorkflow(database, memory, indexer)
    qgenie = ScriptedQGenie()
    client = qgenie.client()
    conversation = ConversationAgent(
        base_url=MODEL_SERVICE_URL,
        connection_ttl=connection_ttl,
        catalog=QGenieModelCatalog(base_url=MODEL_SERVICE_URL, client=client),
        model=QGenieConversationModel(client=client),
    )
    application = WebApplication(
        auth,
        intake,
        memory,
        conversation=conversation,
        freshness=PlanFreshnessService(database, intake),
        discovery=IntakeDiscovery(workspace, workspace_label=WORKSPACE_LABEL),
    )
    return Harness(application, qgenie, indexer, database, build_root)


@pytest.fixture
def harness(tmp_path: Path):
    built = build_harness(tmp_path)
    try:
        yield built
        built.qgenie.assert_clean()
        built.assert_no_key_leak()
    finally:
        built.application.close()
