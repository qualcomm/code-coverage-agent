# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Small standard-library Web application for Guest-first coverage planning."""

from __future__ import annotations

import json
import logging
import mimetypes
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse

from ..application import AnalysisApplication
from ..coverage import CoverageAnalysisService
from ..errors import (
    AccountValidationError,
    AuthenticationError,
    AuthenticationRateLimitError,
    AuthorizationError,
    CodeCoverageAgentError,
    ConcurrentModificationError,
    InvalidStateTransitionError,
    ModelConnectionError,
    ModelConnectionRequiredError,
    ModelConversationError,
    ModelProviderError,
    NotFoundError,
    PathValidationError,
    PlanBlockedError,
    ProjectIndexBusyError,
    TestGapAnalysisError,
)
from ..identity import (
    AuthenticatedPrincipal,
    AuthResult,
    AuthService,
    GuestAuthResult,
    GuestPrincipal,
)
from ..intake import (
    ClarificationAnswer,
    ClarificationContext,
    ClarificationInput,
    ConfigurePaths,
    ConversationAgent,
    DefineIntent,
    IndexJobService,
    IntakeDiscovery,
    IntakeRequest,
    IntakeState,
    IntakeWorkflow,
    IntakeWorkspace,
    PathConfig,
    PlanFreshnessService,
    RepositoryCatalogBuilder,
    SessionIntent,
)
from ..memory import (
    MemoryCommand,
    MemoryKind,
    MemoryOperation,
    MemoryService,
    MemoryView,
)
from ..reports import ReportService
from ..reports.executor import ReportExecutor
from ..security import redact_log_text
from ..serialization import isoformat, jsonable
from ..test_gaps import TestGapAnalysisService

SESSION_COOKIE = "cca_session"
GUEST_COOKIE = "cca_guest"
MAX_BODY_BYTES = 1024 * 1024
LOGGER = logging.getLogger("codecoverage_agent.web")


@dataclass(frozen=True)
class WebResponse:
    status: int
    body: bytes = b""
    content_type: str = "application/json; charset=utf-8"
    headers: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class WebIdentity:
    account: AuthenticatedPrincipal | None = None
    guest: GuestPrincipal | None = None

    @property
    def primary(self) -> AuthenticatedPrincipal | GuestPrincipal:
        principal = self.account or self.guest
        if principal is None:
            raise AuthenticationError("Session required")
        return principal

    @property
    def profile_ids(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                principal.profile_id
                for principal in (self.account, self.guest)
                if principal is not None
            )
        )

    @property
    def model_owner_id(self) -> str:
        principal = self.guest or self.account
        if principal is None:
            raise AuthenticationError("Session required")
        return principal.profile_id


class WebApplication:
    """Routes Guest and Account sessions into Intake, reports, and Profile data."""

    def __init__(
        self,
        auth: AuthService,
        intake: IntakeWorkflow,
        memory: MemoryService,
        *,
        workspace: IntakeWorkspace | None = None,
        index_jobs: IndexJobService | None = None,
        analysis: CoverageAnalysisService | None = None,
        conversation: ConversationAgent | None = None,
        memory_view: MemoryView | None = None,
        freshness: PlanFreshnessService | None = None,
        discovery: IntakeDiscovery | None = None,
        reports: ReportService | None = None,
        test_gaps: TestGapAnalysisService | None = None,
        secure_cookie: bool = False,
    ):
        self.auth = auth
        self.intake = intake
        self.memory = memory
        self.workspace = workspace or IntakeWorkspace(intake.database, intake)
        self.index_jobs = index_jobs or IndexJobService(
            intake.database,
            intake,
            intake.indexer,
        )
        self.analysis = analysis or CoverageAnalysisService(intake.database)
        self.application = AnalysisApplication(self.intake, self.index_jobs, self.analysis)
        self.conversation = conversation or ConversationAgent()
        self.memory_view = memory_view or MemoryView(intake.database, memory)
        self.freshness = freshness or PlanFreshnessService(intake.database, intake)
        self.discovery = discovery or IntakeDiscovery()
        self.reports = reports or ReportService(intake.database)
        # Reports publish when a run completes, whether or not a browser is open.
        self._report_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="report")
        self.analysis.completion_hooks.append(self._schedule_report)
        self.test_gaps = test_gaps or TestGapAnalysisService(
            intake.database,
            self.analysis,
            self.conversation,
        )
        self.secure_cookie = secure_cookie
        self.assets = Path(__file__).with_name("assets")

    def _schedule_report(self, run_id: str) -> None:
        self._report_worker.submit(self._publish_report, run_id)

    def _publish_report(self, run_id: str) -> None:
        try:
            ReportExecutor(self.reports, self.analysis.read_coverage).publish_run(run_id)
        except Exception:  # noqa: BLE001 - the browser can still request the report
            LOGGER.exception("Automatic report generation failed for run %s", run_id)

    def close(self) -> None:
        """Release asynchronous indexing, analysis, report and AI workers."""

        self.index_jobs.close()
        self.analysis.close()
        self._report_worker.shutdown(wait=True)
        self.test_gaps.close()
        self.conversation.close()

    def dispatch(
        self,
        method: str,
        target: str,
        headers: Mapping[str, str] | None = None,
        body: bytes = b"",
        source_ip: str | None = None,
    ) -> WebResponse:
        normalized_headers = {key.lower(): value for key, value in (headers or {}).items()}
        parsed = urlparse(target)
        path = parsed.path
        try:
            if method == "GET" and path in {"/", "/index.html"}:
                return self._asset("index.html")
            if method == "GET" and path.startswith("/assets/"):
                return self._asset(path.removeprefix("/assets/"))
            if path == "/api/health" and method == "GET":
                return self._json(HTTPStatus.OK, {"status": "ready"})
            if path == "/api/session" and method == "GET":
                return self._session_response(normalized_headers, source_ip=source_ip)
            if path == "/api/auth/register" and method == "POST":
                payload = self._json_body(body)
                result = self.auth.register(
                    str(payload.get("username", "")),
                    str(payload.get("password", "")),
                    str(payload.get("displayName", "")) or None,
                    source_ip=source_ip,
                )
                return self._auth_response(HTTPStatus.CREATED, result)
            if path == "/api/auth/login" and method == "POST":
                payload = self._json_body(body)
                result = self.auth.login(
                    str(payload.get("username", "")),
                    str(payload.get("password", "")),
                    source_ip=source_ip,
                )
                return self._auth_response(HTTPStatus.OK, result)

            identity = self._identity(normalized_headers)

            if path == "/api/model-connection" and method == "GET":
                return self._json(
                    HTTPStatus.OK,
                    self._model_connection_json(identity),
                )
            if path == "/api/model-catalog" and method == "POST":
                self._require_mutation(identity, normalized_headers)
                payload = self._json_body(body)
                models = self.conversation.available_models(str(payload.get("apiKey", "")))
                return self._json(
                    HTTPStatus.OK,
                    {
                        "provider": self.conversation.provider,
                        "baseUrl": self.conversation.base_url,
                        "models": [
                            {"id": option.model_id, "label": option.label} for option in models
                        ],
                    },
                )
            if path == "/api/model-connection" and method == "POST":
                self._require_mutation(identity, normalized_headers)
                payload = self._json_body(body)
                if "baseUrl" in payload:
                    raise ModelConnectionError("The model service URL cannot be changed")
                status = self.conversation.connect(
                    identity.model_owner_id,
                    str(payload.get("apiKey", "")),
                    model=str(payload.get("model", "")),
                )
                return self._json(
                    HTTPStatus.OK,
                    {
                        **self._model_status_json(status),
                        "keyEntryAllowed": True,
                    },
                )
            if path == "/api/model-connection/disconnect" and method == "POST":
                self._require_mutation(identity, normalized_headers)
                status = self.conversation.disconnect(identity.model_owner_id)
                return self._json(
                    HTTPStatus.OK,
                    {
                        **self._model_status_json(status),
                        "keyEntryAllowed": True,
                    },
                )

            if path == "/api/directories" and method == "GET":
                query = parse_qs(parsed.query)
                relative_path = query.get("path", ["."])[0]
                build_root = query.get("buildRoot", [None])[0]
                return self._json(
                    HTTPStatus.OK,
                    jsonable(
                        self.discovery.list_directories(
                            relative_path,
                            build_root=build_root,
                        )
                    ),
                )
            if path == "/api/me" and method == "GET":
                return self._json(
                    HTTPStatus.OK,
                    self._principal_json(self._account(identity)),
                )
            if path == "/api/auth/logout" and method == "POST":
                account = self._account(identity)
                self._require_account_mutation(account, normalized_headers)
                self.auth.logout(self._cookie_token(normalized_headers, SESSION_COOKIE))
                return self._json(
                    HTTPStatus.OK,
                    {"status": "logged-out"},
                    headers={"Set-Cookie": self._expired_cookie(SESSION_COOKIE)},
                )
            if path == "/api/memory" and method == "GET":
                account = self._account(identity)
                project_id = parse_qs(parsed.query).get("projectId", [None])[0]
                return self._json(
                    HTTPStatus.OK,
                    jsonable(self.memory_view.get(account.profile_id, project_id)),
                )
            if path == "/api/memory/apply" and method == "POST":
                account = self._account(identity)
                self._require_account_mutation(account, normalized_headers)
                payload = self._json_body(body)
                command = self._memory_command(account.profile_id, payload)
                self.memory.apply(command)
                project_id = str(payload["projectId"]).strip() if payload.get("projectId") else None
                return self._json(
                    HTTPStatus.OK,
                    jsonable(self.memory_view.get(account.profile_id, project_id)),
                )
            if path == "/api/workspace" and method == "GET":
                account = self._account(identity)
                return self._json(
                    HTTPStatus.OK,
                    jsonable(self.workspace.list(account.profile_id)),
                )
            workspace_session_id = self._workspace_resume_route(path)
            if workspace_session_id and method == "GET":
                account = self._account(identity)
                return self._json(
                    HTTPStatus.OK,
                    jsonable(self.workspace.resume(account.profile_id, workspace_session_id)),
                )
            if path == "/api/intake/guided" and method == "POST":
                self._require_mutation(identity, normalized_headers)
                payload = self._json_body(body)
                spec = self.discovery.discover(
                    str(payload.get("buildRoot", "")),
                    str(payload.get("projectPath", "")),
                    str(payload.get("testPath", "")),
                    str(payload.get("targetApi", "")),
                )
                principal = identity.primary
                view = self.intake.start(
                    IntakeRequest(
                        profile_id=principal.profile_id,
                        profile_name=self._profile_name(principal),
                        project_id=spec.project_id,
                        project_name=spec.project_name,
                    )
                )
                view = self.application.configure(
                    view.session_id,
                    spec.path_config,
                    view.revision,
                    actor_profile_id=principal.profile_id,
                )
                return self._json(
                    HTTPStatus.CREATED,
                    {
                        "intake": jsonable(view),
                        "inference": {
                            "buildRoot": spec.build_root,
                            "projectPath": spec.project_path,
                            "testPath": spec.test_path,
                            "productPaths": list(spec.path_config.product_paths),
                            "targetText": spec.target_text,
                            "intent": jsonable(spec.intent),
                        },
                    },
                )
            if path == "/api/intake/start" and method == "POST":
                self._require_mutation(identity, normalized_headers)
                payload = self._json_body(body)
                principal = identity.primary
                view = self.intake.start(
                    IntakeRequest(
                        profile_id=principal.profile_id,
                        profile_name=self._profile_name(principal),
                        project_id=str(payload.get("projectId", "")).strip(),
                        project_name=str(payload.get("projectName", "")).strip() or None,
                    )
                )
                return self._json(HTTPStatus.CREATED, jsonable(view))

            run_route = self._run_route(path)
            if run_route:
                run_id, action = run_route
                if method == "GET" and action == "analysis":
                    self._run_actor(identity, run_id)
                    return self._json(
                        HTTPStatus.OK,
                        jsonable(self.analysis.get(run_id)),
                    )
                if method == "GET" and action == "coverage":
                    self._run_actor(identity, run_id)
                    return WebResponse(
                        status=HTTPStatus.OK,
                        body=self.analysis.read_coverage(run_id),
                        headers={"Content-Disposition": 'attachment; filename="coverage.json"'},
                    )
                if method == "POST" and action == "analyze":
                    self._require_mutation(identity, normalized_headers)
                    actor_profile_id = self._run_actor(identity, run_id)
                    return self._json(
                        HTTPStatus.ACCEPTED,
                        jsonable(self.analysis.submit(run_id, actor_profile_id=actor_profile_id)),
                    )
                if action in {"test-gaps", "test-gaps/download", "test-gaps/status"}:
                    self._run_actor(identity, run_id)
                    if action == "test-gaps/status" and method == "GET":
                        return self._json(
                            HTTPStatus.OK,
                            self.test_gaps.status(run_id, actor_profile_ids=identity.profile_ids),
                            headers={"Cache-Control": "no-store"},
                        )
                    if action == "test-gaps/download" and method == "GET":
                        markdown = self.test_gaps.read_markdown(
                            run_id,
                            actor_profile_ids=identity.profile_ids,
                        )
                        return WebResponse(
                            HTTPStatus.OK,
                            markdown,
                            "text/markdown; charset=utf-8",
                            {
                                "Cache-Control": "no-store",
                                "Content-Disposition": (
                                    f'attachment; filename="{run_id}-test-gaps.md"'
                                ),
                            },
                        )
                    if action == "test-gaps" and method == "GET":
                        return self._json(
                            HTTPStatus.OK,
                            jsonable(
                                self.test_gaps.get(
                                    run_id,
                                    actor_profile_ids=identity.profile_ids,
                                )
                            ),
                            headers={"Cache-Control": "no-store"},
                        )
                    if action == "test-gaps" and method == "POST":
                        self._require_mutation(identity, normalized_headers)
                        payload = self._json_body(body)
                        raw_ids = payload.get("apiNodeIds")
                        if not isinstance(raw_ids, list) or not all(
                            isinstance(item, str) for item in raw_ids
                        ):
                            raise ValueError("apiNodeIds must be a list of API node IDs")
                        job = self.test_gaps.submit(
                            run_id,
                            actor_profile_ids=identity.profile_ids,
                            model_owner_id=identity.model_owner_id,
                            selected_api_node_ids=tuple(raw_ids),
                        )
                        return self._json(
                            HTTPStatus.ACCEPTED, job, headers={"Cache-Control": "no-store"}
                        )
                    return self._json(
                        HTTPStatus.METHOD_NOT_ALLOWED,
                        {"error": "MethodNotAllowed"},
                    )
                if action == "report" and method == "GET":
                    return self._json(
                        HTTPStatus.OK,
                        jsonable(
                            self.reports.get_for_run(
                                run_id,
                                actor_profile_ids=identity.profile_ids,
                                saved_profile_id=(
                                    identity.account.profile_id if identity.account else None
                                ),
                            )
                        ),
                    )
                if action == "report" and method == "POST":
                    self._require_mutation(identity, normalized_headers)
                    actor_profile_id = self._run_actor(identity, run_id)
                    return self._json(
                        HTTPStatus.ACCEPTED,
                        jsonable(
                            self.reports.request(
                                run_id,
                                actor_profile_id=actor_profile_id,
                            )
                        ),
                    )
                if method == "GET" and action == "freshness":
                    return self._json(
                        HTTPStatus.OK,
                        jsonable(self.freshness.assess(run_id)),
                    )
                if method == "POST" and action == "followup":
                    account = self._account(identity)
                    self._require_account_mutation(account, normalized_headers)
                    start = self.freshness.start_followup(
                        run_id,
                        account.profile_id,
                        account.display_name,
                    )
                    if start.intake and start.intake.state == IntakeState.INDEXING:
                        self.index_jobs.submit(start.intake.session_id, start.intake.revision)
                    return self._json(
                        HTTPStatus.CREATED if start.intake else HTTPStatus.OK,
                        jsonable(start),
                    )
                return self._json(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    {"error": "MethodNotAllowed"},
                )

            report_route = self._report_route(path)
            if report_route:
                report_id, action = report_route
                if method == "GET" and action is None:
                    return self._json(
                        HTTPStatus.OK,
                        jsonable(
                            self.reports.get(
                                report_id,
                                actor_profile_ids=identity.profile_ids,
                                saved_profile_id=(
                                    identity.account.profile_id if identity.account else None
                                ),
                            )
                        ),
                    )
                if method == "GET" and action in {"content", "download"}:
                    markdown = self.reports.read_markdown(
                        report_id,
                        actor_profile_ids=identity.profile_ids,
                    )
                    headers_out: dict[str, str] = {"Cache-Control": "no-store"}
                    if action == "download":
                        headers_out["Content-Disposition"] = (
                            f'attachment; filename="{report_id}.md"'
                        )
                    return WebResponse(
                        HTTPStatus.OK,
                        markdown.encode("utf-8"),
                        "text/markdown; charset=utf-8",
                        headers_out,
                    )
                if method == "POST" and action == "generate":
                    self._require_mutation(identity, normalized_headers)
                    result = ReportExecutor(self.reports, self.analysis.read_coverage).execute(
                        report_id, actor_profile_ids=identity.profile_ids
                    )
                    return self._json(HTTPStatus.OK, jsonable(result))
                if method == "POST" and action == "retry":
                    self._require_mutation(identity, normalized_headers)
                    return self._json(
                        HTTPStatus.ACCEPTED,
                        jsonable(
                            self.reports.retry(
                                report_id,
                                actor_profile_ids=identity.profile_ids,
                            )
                        ),
                    )
                if method == "POST" and action == "save":
                    account = self._account(identity)
                    self._require_account_mutation(account, normalized_headers)
                    return self._json(
                        HTTPStatus.OK,
                        jsonable(
                            self.reports.save_to_profile(
                                report_id,
                                account.profile_id,
                                actor_profile_ids=identity.profile_ids,
                            )
                        ),
                    )
                return self._json(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    {"error": "MethodNotAllowed"},
                )

            route = self._intake_route(path)
            if route:
                session_id, action = route
                actor_profile_id = self._intake_actor(identity, session_id)
                if method == "GET" and action is None:
                    return self._json(
                        HTTPStatus.OK,
                        jsonable(self.intake.get(session_id, actor_profile_id=actor_profile_id)),
                    )
                if method == "GET" and action == "index-status":
                    self.intake.get(session_id, actor_profile_id=actor_profile_id)
                    return self._json(
                        HTTPStatus.OK,
                        jsonable(self.index_jobs.status(session_id)),
                    )
                if method != "POST":
                    return self._json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "MethodNotAllowed"})
                self._require_mutation(identity, normalized_headers)
                payload = self._json_body(body)
                if action == "clarify":
                    view = self.intake.get(session_id, actor_profile_id=actor_profile_id)
                    if view.state not in {
                        IntakeState.CLARIFYING,
                        IntakeState.PLAN_REVIEW,
                    }:
                        raise InvalidStateTransitionError(
                            f"Clarification is not allowed from {view.state}"
                        )
                    if not self.conversation.status(identity.model_owner_id).connected:
                        raise ModelConnectionRequiredError(
                            "The Agent connection has expired or the server restarted. "
                            "Reconnect the Agent, then retry your message."
                        )
                    if "targetApi" in payload:
                        # One source of truth: header references come from ``text`` or ``draft``.
                        raise ValueError("Send the target in text, or a selected draft")
                    draft_payload = payload.get("draft")
                    draft = (
                        self._session_intent(draft_payload)
                        if isinstance(draft_payload, dict)
                        else None
                    )
                    current_intent = view.session_intent
                    suggestions_only = payload.get("suggestionsOnly", False)
                    if not isinstance(suggestions_only, bool):
                        raise ValueError("suggestionsOnly must be a boolean")
                    if "selectedHeaders" in payload:
                        selected = self._session_intent({"headers": payload["selectedHeaders"]})
                        grounded = (
                            RepositoryCatalogBuilder.resolve_headers(
                                view.repository_catalog or {}, selected.headers
                            )
                            if selected.headers
                            else ()
                        )
                        current_intent = {"headers": [str(item["path"]) for item in grounded]}
                    proposal = self.conversation.turn(
                        identity.model_owner_id,
                        ClarificationContext(
                            repository_catalog=view.repository_catalog or {},
                            memory_context=view.memory_context,
                            current_intent=current_intent,
                            path_config=view.path_config,
                        ),
                        ClarificationInput(
                            text=str(payload.get("text", "")),
                            draft=draft,
                            rejected_candidate_ids=tuple(
                                str(value)
                                for value in (payload.get("rejectedCandidateIds") or ())
                                if str(value).strip()
                            ),
                            history=self._conversation_history(payload),
                            suggestions_only=suggestions_only,
                        ),
                    )
                    return self._json(HTTPStatus.OK, jsonable(proposal))
                revision = int(payload.get("revision", -1))
                if action == "paths":
                    command = ConfigurePaths(
                        PathConfig(
                            project_root=str(payload.get("projectRoot", "")),
                            product_paths=tuple(payload.get("productPaths") or ()),
                            test_paths=tuple(payload.get("testPaths") or ()),
                        )
                    )
                elif action == "intent":
                    command = DefineIntent(
                        self._session_intent(payload),
                        clarification_answers=self._clarification_answers(payload),
                    )
                elif action == "confirm":
                    result = self.application.confirm(
                        session_id, revision, actor_profile_id=actor_profile_id
                    )
                    return self._json(HTTPStatus.ACCEPTED, jsonable(result))
                else:
                    command = None
                if action == "retry":
                    self.intake.get(session_id, actor_profile_id=actor_profile_id)
                    view = self.index_jobs.retry(session_id, revision)
                elif command is None:
                    return self._json(HTTPStatus.NOT_FOUND, {"error": "NotFound"})
                else:
                    if isinstance(command, ConfigurePaths):
                        view = self.application.configure(
                            session_id,
                            command.path_config,
                            revision,
                            actor_profile_id=actor_profile_id,
                        )
                    else:
                        view = self.intake.handle(
                            session_id, command, revision, actor_profile_id=actor_profile_id
                        )
                return self._json(HTTPStatus.OK, jsonable(view))

            return self._json(HTTPStatus.NOT_FOUND, {"error": "NotFound"})
        except Exception as error:
            return self._error_response(error)

    def _asset(self, name: str) -> WebResponse:
        if name not in {"index.html", "styles.css", "app.js"}:
            return self._json(HTTPStatus.NOT_FOUND, {"error": "NotFound"})
        path = self.assets / name
        if not path.is_file():
            return self._json(HTTPStatus.NOT_FOUND, {"error": "NotFound"})
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type == "application/javascript":
            content_type += "; charset=utf-8"
        return WebResponse(
            HTTPStatus.OK,
            path.read_bytes(),
            content_type,
            {"Cache-Control": "no-store"},
        )

    def _auth_response(self, status: int, result: AuthResult) -> WebResponse:
        return self._json(
            status,
            self._principal_json(result.principal),
            headers={"Set-Cookie": self._cookie(result, SESSION_COOKIE)},
        )

    def _session_response(
        self,
        headers: Mapping[str, str],
        *,
        source_ip: str | None = None,
    ) -> WebResponse:
        account = self._optional_account(headers)
        guest_result: GuestAuthResult | None = None
        guest = self._optional_guest(headers)
        response_headers: dict[str, str] = {}
        if account is None and guest is None:
            guest_result = self.auth.open_guest()
            guest = guest_result.principal
            response_headers["Set-Cookie"] = self._cookie(guest_result, GUEST_COOKIE)
        identity = WebIdentity(account=account, guest=guest)
        primary = identity.primary
        model_connection = self._model_connection_json(identity)
        return self._json(
            HTTPStatus.OK,
            {
                "authenticated": account is not None,
                "account": self._principal_json(account) if account else None,
                "guestSession": guest is not None,
                "csrfToken": primary.csrf_token,
                "expiresAt": isoformat(primary.expires_at),
                "workspaceRoot": self.discovery.workspace_label,
                "modelConnection": model_connection,
            },
            headers=response_headers,
        )

    def _cookie(self, result: AuthResult | GuestAuthResult, name: str) -> str:
        seconds = max(
            0,
            int(result.principal.expires_at.timestamp() - time.time()),
        )
        attributes = [
            f"{name}={result.session_token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Strict",
            f"Max-Age={seconds}",
        ]
        if self.secure_cookie:
            attributes.append("Secure")
        return "; ".join(attributes)

    def _expired_cookie(self, name: str) -> str:
        attributes = [
            f"{name}=",
            "Path=/",
            "HttpOnly",
            "SameSite=Strict",
            "Max-Age=0",
        ]
        if self.secure_cookie:
            attributes.append("Secure")
        return "; ".join(attributes)

    @staticmethod
    def _principal_json(principal: AuthenticatedPrincipal) -> dict[str, Any]:
        return {
            "accountId": principal.account_id,
            "username": principal.username,
            "profile": {
                "profileId": principal.profile_id,
                "displayName": principal.display_name,
            },
            "csrfToken": principal.csrf_token,
            "expiresAt": isoformat(principal.expires_at),
        }

    @staticmethod
    def _cookie_token(headers: Mapping[str, str], name: str) -> str:
        cookie = SimpleCookie()
        cookie.load(headers.get("cookie", ""))
        morsel = cookie.get(name)
        return morsel.value if morsel else ""

    def _optional_account(self, headers: Mapping[str, str]) -> AuthenticatedPrincipal | None:
        token = self._cookie_token(headers, SESSION_COOKIE)
        if not token:
            return None
        try:
            return self.auth.authenticate(token)
        except AuthenticationError:
            return None

    def _optional_guest(self, headers: Mapping[str, str]) -> GuestPrincipal | None:
        token = self._cookie_token(headers, GUEST_COOKIE)
        if not token:
            return None
        try:
            return self.auth.authenticate_guest(token)
        except AuthenticationError:
            return None

    def _identity(self, headers: Mapping[str, str]) -> WebIdentity:
        identity = WebIdentity(
            account=self._optional_account(headers),
            guest=self._optional_guest(headers),
        )
        if not identity.profile_ids:
            raise AuthenticationError("Open a Guest Session before using the Agent")
        return identity

    @staticmethod
    def _account(identity: WebIdentity) -> AuthenticatedPrincipal:
        if identity.account is None:
            raise AuthenticationError("Log in to use Profile features")
        return identity.account

    @staticmethod
    def _profile_name(principal: AuthenticatedPrincipal | GuestPrincipal) -> str:
        if isinstance(principal, AuthenticatedPrincipal):
            return principal.display_name
        return "Guest session"

    def _require_mutation(self, identity: WebIdentity, headers: Mapping[str, str]) -> None:
        supplied = headers.get("x-csrf-token")
        for principal in (identity.account, identity.guest):
            if principal is None:
                continue
            try:
                self.auth.require_csrf(principal, supplied)
                return
            except AuthorizationError:
                continue
        raise AuthorizationError("Invalid CSRF token")

    def _require_account_mutation(
        self,
        account: AuthenticatedPrincipal,
        headers: Mapping[str, str],
    ) -> None:
        self.auth.require_csrf(account, headers.get("x-csrf-token"))

    def _intake_actor(self, identity: WebIdentity, session_id: str) -> str:
        with self.intake.database.connect() as connection:
            row = connection.execute(
                "SELECT profile_id FROM intake_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if row is None:
            raise NotFoundError(f"Intake session not found: {session_id}")
        return self._authorized_actor(identity, row["profile_id"])

    def _run_actor(self, identity: WebIdentity, run_id: str) -> str:
        with self.intake.database.connect() as connection:
            row = connection.execute(
                "SELECT initiated_by_profile_id FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            raise NotFoundError(f"Run not found: {run_id}")
        return self._authorized_actor(identity, row["initiated_by_profile_id"])

    @staticmethod
    def _authorized_actor(identity: WebIdentity, owner_profile_id: str) -> str:
        if owner_profile_id not in identity.profile_ids:
            raise AuthorizationError("Resource belongs to another session or Profile")
        return owner_profile_id

    @staticmethod
    def _intake_route(path: str) -> tuple[str, str | None] | None:
        parts = [part for part in path.split("/") if part]
        if len(parts) < 3 or parts[:2] != ["api", "intake"]:
            return None
        if len(parts) == 3:
            return parts[2], None
        if len(parts) == 4:
            return parts[2], parts[3]
        return None

    @staticmethod
    def _workspace_resume_route(path: str) -> str | None:
        parts = [part for part in path.split("/") if part]
        if len(parts) == 4 and parts[:2] == ["api", "workspace"] and parts[3] == "resume":
            return parts[2]
        return None

    @staticmethod
    def _run_route(path: str) -> tuple[str, str] | None:
        parts = [part for part in path.split("/") if part]
        if len(parts) >= 4 and len(parts) <= 5 and parts[:2] == ["api", "runs"]:
            return parts[2], "/".join(parts[3:])
        return None

    @staticmethod
    def _report_route(path: str) -> tuple[str, str | None] | None:
        parts = [part for part in path.split("/") if part]
        if len(parts) < 3 or parts[:2] != ["api", "reports"]:
            return None
        if len(parts) == 3:
            return parts[2], None
        if len(parts) == 4:
            return parts[2], parts[3]
        return None

    @staticmethod
    def _json_body(body: bytes) -> dict[str, Any]:
        if len(body) > MAX_BODY_BYTES:
            raise AccountValidationError("Request body is too large")
        try:
            value = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise AccountValidationError("Request body must be valid JSON") from error
        if not isinstance(value, dict):
            raise AccountValidationError("Request body must be a JSON object")
        return value

    @staticmethod
    def _session_intent(payload: Mapping[str, Any]) -> SessionIntent:
        unexpected = set(payload) - {"headers", "revision", "clarificationAnswers"}
        if unexpected:
            raise ValueError("Unsupported intent fields: " + ", ".join(sorted(unexpected)))
        headers = payload.get("headers")
        if not isinstance(headers, list) or not all(isinstance(item, str) for item in headers):
            raise ValueError("headers must be a list of header paths")
        return SessionIntent(headers=tuple(headers))

    @staticmethod
    def _clarification_answers(
        payload: Mapping[str, Any],
    ) -> tuple[ClarificationAnswer, ...]:
        raw_answers = payload.get("clarificationAnswers") or []
        if not isinstance(raw_answers, list):
            raise ValueError("clarificationAnswers must be a list")
        answers: list[ClarificationAnswer] = []
        for raw in raw_answers:
            if not isinstance(raw, dict) or not isinstance(raw.get("value"), dict):
                raise ValueError("Clarification answers must be structured objects")
            answers.append(
                ClarificationAnswer(
                    question_key=str(raw.get("questionKey", "")),
                    answer_source=str(raw.get("answerSource", "")),
                    candidate_id=(str(raw["candidateId"]) if raw.get("candidateId") else None),
                    value=raw["value"],
                )
            )
        return tuple(answers)

    @staticmethod
    def _conversation_history(payload: Mapping[str, Any]) -> tuple[Mapping[str, str], ...]:
        raw_history = payload.get("history") or []
        if not isinstance(raw_history, list):
            raise ValueError("history must be a list")
        history: list[Mapping[str, str]] = []
        for raw in raw_history[-12:]:
            if not isinstance(raw, dict):
                raise ValueError("Conversation history entries must be objects")
            role = str(raw.get("role", ""))
            text = str(raw.get("text", ""))[:4000]
            if role not in {"user", "agent"} or not text.strip():
                continue
            history.append({"role": role, "text": text})
        return tuple(history)

    def _model_connection_json(
        self,
        identity: WebIdentity,
    ) -> dict[str, Any]:
        return {
            **self._model_status_json(self.conversation.status(identity.model_owner_id)),
            "keyEntryAllowed": True,
        }

    @staticmethod
    def _model_status_json(status: Any) -> dict[str, Any]:
        return {
            "connected": bool(status.connected),
            "provider": str(status.provider),
            "model": str(status.model),
            "baseUrl": str(status.base_url),
            "expiresAt": status.expires_at,
        }

    @staticmethod
    def _memory_command(profile_id: str, payload: Mapping[str, Any]) -> MemoryCommand:
        operation = MemoryOperation(str(payload.get("operation", "")))
        kind = MemoryKind(str(payload["kind"])) if payload.get("kind") else None
        return MemoryCommand(
            operation=operation,
            profile_id=profile_id,
            observation_id=(
                str(payload["observationId"]) if payload.get("observationId") else None
            ),
            kind=kind,
            replacement_value=payload.get("replacementValue"),
        )

    @staticmethod
    def _json(
        status: int,
        value: Any,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> WebResponse:
        return WebResponse(
            status=int(status),
            body=json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8"),
            headers=headers or {},
        )

    def _error_response(self, error: Exception) -> WebResponse:
        if isinstance(error, AuthenticationRateLimitError):
            status = HTTPStatus.TOO_MANY_REQUESTS
        elif isinstance(error, AuthenticationError):
            status = HTTPStatus.UNAUTHORIZED
        elif isinstance(error, ModelConnectionRequiredError):
            status = HTTPStatus.PRECONDITION_REQUIRED
        elif isinstance(error, AuthorizationError):
            status = HTTPStatus.FORBIDDEN
        elif isinstance(error, NotFoundError):
            status = HTTPStatus.NOT_FOUND
        elif isinstance(error, (ConcurrentModificationError, ProjectIndexBusyError)):
            status = HTTPStatus.CONFLICT
        elif isinstance(
            error,
            (
                AccountValidationError,
                ModelConnectionError,
                PathValidationError,
                PlanBlockedError,
                TestGapAnalysisError,
                ValueError,
            ),
        ):
            status = HTTPStatus.BAD_REQUEST
        elif isinstance(error, ModelConversationError):
            status = HTTPStatus.BAD_GATEWAY
        elif isinstance(error, ModelProviderError):
            status = HTTPStatus.BAD_GATEWAY
        elif isinstance(error, CodeCoverageAgentError):
            status = HTTPStatus.CONFLICT
        else:
            status = HTTPStatus.INTERNAL_SERVER_ERROR
        return self._json(
            status,
            {"error": type(error).__name__, "detail": redact_log_text(error)},
        )


class _AgentHTTPServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], application: WebApplication):
        super().__init__(address, AgentRequestHandler)
        self.application = application


class AgentRequestHandler(BaseHTTPRequestHandler):
    server: _AgentHTTPServer

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length < 0 or length > MAX_BODY_BYTES:
                raise AccountValidationError("Request body is too large")
            body = self.rfile.read(length) if length else b""
            response = self.server.application.dispatch(
                method,
                self.path,
                dict(self.headers.items()),
                body,
                source_ip=self.client_address[0],
            )
        except (ValueError, AccountValidationError) as error:
            response = self.server.application._error_response(
                AccountValidationError(str(error) or "Invalid Content-Length")
            )
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'",
        )
        for key, value in response.headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(response.body)

    def log_message(self, format: str, *args: Any) -> None:
        LOGGER.info("%s", redact_log_text(format % args))


def serve(application: WebApplication, host: str = "127.0.0.1", port: int = 8080) -> None:
    server = _AgentHTTPServer((host, port), application)
    shutdown_started = threading.Event()
    previous_handlers: dict[signal.Signals, Any] = {}

    def request_shutdown(signum: int, _frame: Any) -> None:
        if shutdown_started.is_set():
            return
        shutdown_started.set()
        LOGGER.info("Received signal %s; stopping Web server", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        for signal_name in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[signal_name] = signal.getsignal(signal_name)
            signal.signal(signal_name, request_shutdown)

    print(f"CodeCoverageAgent Web UI: http://{host}:{server.server_port}")
    if not application.secure_cookie:
        print(
            "Development mode: Secure cookies are disabled. "
            "Use HTTPS and --secure-cookie for deployment."
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for signal_name, previous_handler in previous_handlers.items():
            signal.signal(signal_name, previous_handler)
        server.server_close()
        application.close()
