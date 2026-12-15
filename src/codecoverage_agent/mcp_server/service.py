# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""What each MCP tool does, without the MCP SDK, so it can be tested directly."""

from __future__ import annotations

import platform
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Callable, Protocol

from .. import __version__
from ..coverage import CoverageAnalysisService
from ..database import SCHEMA_VERSION, AgentDatabase
from ..errors import InvalidStateTransitionError, NotFoundError, WorkerLaunchError
from ..intake import (
    ConfigurePaths,
    DefineIntent,
    IndexJobService,
    IntakeDiscovery,
    IntakeRequest,
    IntakeState,
    IntakeView,
    IntakeWorkflow,
    PathConfig,
    SessionIntent,
)
from ..leases import WorkerLease, has_live_worker
from ..security import redact_log_text
from .paths import ProjectRoot, exclude_codegraph, project_identity
from .worker import ANALYSIS_ROLE

# MCP mode is single-user: every session belongs to the database's default Profile.
PROFILE_ID = "default-profile"
# Phases in which get_status may wait for a change.
TRANSIENT_PHASES = frozenset({"indexing", "analysis_starting", "analyzing"})
MAX_PAGE = 200

_NEXT_STEP = {
    "indexing": "Call get_status again (wait_seconds up to 50) until indexing finishes.",
    "index_failed": "Fix the reported cause, then call index_project again.",
    "select_headers": "Call list_headers, then select_headers with the product headers to measure.",
    "ready_to_run": "Call run_analysis, or select_headers again to change the target.",
    "analysis_starting": "Call get_status again until the analysis completes.",
    "analyzing": "Call get_status again until the analysis completes.",
    "analysis_failed": "Fix the reported cause, then call run_analysis again.",
    "completed": "Call get_coverage for the results.",
}


def host() -> str:
    """The name of the machine this server runs on, as the user knows it."""
    return platform.node() or "this machine"


class Launcher(Protocol):
    def index(self, job_id: str) -> None: ...

    def analyze(self, session_id: str, worker_id: str) -> None: ...


class CoverageTools:
    """Index a project, choose its target headers, analyze, and page the results.

    This process never runs CodeGraph or an analysis itself: it records the work
    and starts a detached worker for it, so a client that stops the server does
    not stop the work. Callers name a session by ``session_id`` only; the Intake
    revision is read fresh for every command.
    """

    def __init__(
        self,
        database: AgentDatabase,
        workflow: IntakeWorkflow,
        launcher: Launcher,
        *,
        check_codegraph: Callable[[], Mapping[str, Any]],
    ):
        self.database = database
        self.workflow = workflow
        self.launcher = launcher
        self.check_codegraph = check_codegraph
        self.index_jobs = IndexJobService(
            database, workflow, workflow.indexer, launcher=launcher.index
        )
        # Reads Runs and reclaims abandoned ones; analysis runs in workers.
        self.coverage = CoverageAnalysisService(database)

    def close(self) -> None:
        self.index_jobs.close()
        self.coverage.close()

    def check_setup(self, root: ProjectRoot | None, root_error: str | None) -> dict[str, Any]:
        codegraph = dict(self.check_codegraph())
        result: dict[str, Any] = {
            "ok": bool(codegraph.get("ok")) and root_error is None,
            "agentVersion": __version__,
            "schemaVersion": SCHEMA_VERSION,
            # The machine the server and the project are on, which over ssh is
            # not the client's.
            "host": host(),
            "dataDir": str(self.database.data_dir),
            "codegraph": codegraph,
        }
        if root is not None:
            result.update(projectRoot=str(root.path), rootSource=root.source)
        if root_error is not None:
            result["projectRootError"] = root_error
        return result

    def list_directories(
        self, root: ProjectRoot, path: str = ".", offset: int = 0, limit: int = 100
    ) -> dict[str, Any]:
        listing = IntakeDiscovery(root.path).list_directories(path or ".")
        offset, limit = _page(offset, limit)
        page = listing.directories[offset : offset + limit]
        total = len(listing.directories)
        return {
            "projectRoot": str(root.path),
            "rootSource": root.source,
            "path": listing.path,
            "parent": listing.parent,
            "total": total,
            "offset": offset,
            "nextOffset": offset + len(page) if offset + len(page) < total else None,
            "directories": [directory.path for directory in page],
        }

    def index_project(
        self, root: ProjectRoot, product_paths: Sequence[str], test_paths: Sequence[str]
    ) -> dict[str, Any]:
        self.recover()
        existing = self._indexing_session(root.path)
        if existing is not None:
            return {**self.status(existing), "rootSource": root.source, "reused": True}
        project_id, name = project_identity(root.path)
        view = self.workflow.start(
            IntakeRequest(profile_id=PROFILE_ID, project_id=project_id, project_name=name)
        )
        paths = PathConfig(
            str(root.path),
            tuple(_relative(root.path, path) for path in product_paths),
            tuple(_relative(root.path, path) for path in test_paths),
        )
        configured = self.workflow.handle(view.session_id, ConfigurePaths(paths), view.revision)
        git_exclude = exclude_codegraph(root.path)
        self.index_jobs.submit(view.session_id, configured.revision)
        return {
            **self.status(view.session_id),
            "rootSource": root.source,
            "reused": False,
            "gitExclude": git_exclude,
        }

    def status(self, session_id: str) -> dict[str, Any]:
        view = self._view(session_id)
        result: dict[str, Any] = {
            "sessionId": session_id,
            "projectRoot": (view.path_config or {}).get("project_root"),
        }
        details = self._phase(view)
        result.update(details)
        result["next"] = _NEXT_STEP.get(result["phase"])
        return result

    def list_headers(
        self, session_id: str, keyword: str | None, offset: int = 0, limit: int = 50
    ) -> dict[str, Any]:
        view = self._view(session_id)
        catalog = view.repository_catalog
        if catalog is None:
            phase = self._phase(view)["phase"]
            raise InvalidStateTransitionError(
                f"Headers are listed once indexing has finished; the session is {phase}"
            )
        headers = [item for item in catalog.get("header_candidates", ()) if _matches(item, keyword)]
        offset, limit = _page(offset, limit)
        page = headers[offset : offset + limit]
        return {
            "sessionId": session_id,
            "projectRoot": view.path_config["project_root"],
            "keyword": keyword or None,
            "total": len(headers),
            "offset": offset,
            "nextOffset": offset + len(page) if offset + len(page) < len(headers) else None,
            "headers": [_header_summary(item) for item in page],
        }

    def select_headers(self, session_id: str, headers: Sequence[str]) -> dict[str, Any]:
        view = self._view(session_id)
        if view.state not in {IntakeState.CLARIFYING, IntakeState.PLAN_REVIEW}:
            phase = self._phase(view)["phase"]
            raise InvalidStateTransitionError(
                f"Headers can be chosen only after indexing and before analysis; "
                f"the session is {phase}. Index the project again to analyze a new target."
            )
        updated = self.workflow.handle(
            session_id, DefineIntent(SessionIntent(headers=tuple(headers))), view.revision
        )
        preview = updated.plan_preview or {}
        health = preview.get("healthCheck", {})
        apis = preview.get("target", {}).get("apis", [])
        return {
            "sessionId": session_id,
            "projectRoot": view.path_config["project_root"],
            "headers": preview.get("target", {}).get("headers", []),
            "readyToRun": not health.get("blockers"),
            "apiCount": len(apis),
            "apis": [
                {
                    "name": api.get("qualifiedName") or api.get("name"),
                    "signature": api.get("signature"),
                    "filePath": api.get("filePath"),
                }
                for api in apis
            ],
            "warnings": health.get("warnings", []),
            "blockers": health.get("blockers", []),
            "next": _NEXT_STEP["ready_to_run" if not health.get("blockers") else "select_headers"],
        }

    def run_analysis(self, session_id: str) -> dict[str, Any]:
        self.recover()
        view = self._view(session_id)
        phase = self._phase(view)["phase"]
        if phase in {"analysis_starting", "analyzing", "completed"}:
            return {**self.status(session_id), "started": False}
        if view.state not in {IntakeState.PLAN_REVIEW, IntakeState.CONFIRMED}:
            raise InvalidStateTransitionError(
                f"Choose the target headers with select_headers first; the session is {phase}"
            )
        self.workflow.record_error(session_id, None)
        # Reserve the worker's lease first so the session reads as busy at once.
        lease = WorkerLease(self.database, ANALYSIS_ROLE, subject_id=session_id)
        lease.renew()
        try:
            self.launcher.analyze(session_id, lease.worker_id)
        except Exception as error:
            lease.close()
            detail = f"{type(error).__name__}: {redact_log_text(error)}"
            self.workflow.record_error(session_id, detail)
            raise WorkerLaunchError(f"Could not start the analysis worker: {detail}") from error
        return {**self.status(session_id), "started": True}

    def get_coverage(
        self,
        session_id: str,
        section: str = "not_covered",
        offset: int = 0,
        limit: int = 50,
        api: str | None = None,
    ) -> dict[str, Any]:
        if section not in {"covered", "not_covered"}:
            raise ValueError("section must be 'covered' or 'not_covered'")
        view = self._view(session_id)
        run = self.coverage.get(view.run_id) if view.state == IntakeState.CONFIRMED else None
        if run is None or run.status != "completed" or run.report is None:
            phase = self._phase(view)["phase"]
            raise InvalidStateTransitionError(
                f"Coverage results exist once the analysis has completed; the session is {phase}"
            )
        report = run.report
        classifications = list(report.get("classifications", ()))
        # The report names an API by its signature; the Plan also knows its name.
        names = {
            api.get("nodeId"): api
            for api in (view.frozen_plan or {}).get("target", {}).get("apis", ())
        }
        result: dict[str, Any] = {
            "sessionId": session_id,
            "projectRoot": report.get("project_root"),
            "coveragePath": run.coverage_path,
            "summary": _coverage_summary(report, classifications),
        }
        if api:
            wanted = api.strip()
            matches = [
                item
                for item in classifications
                if item.get("api_node_id") == wanted
                or wanted.casefold() in _api_names(item, names.get(item.get("api_node_id")))
            ]
            if not matches:
                raise NotFoundError(f"No target API is named {api}")
            result["api"] = matches
            return result
        selected = [item for item in classifications if item.get("coverage") == section]
        offset, limit = _page(offset, limit)
        page = selected[offset : offset + limit]
        result.update(
            section=section,
            total=len(selected),
            offset=offset,
            nextOffset=offset + len(page) if offset + len(page) < len(selected) else None,
            apis=[
                _classification_summary(item, names.get(item.get("api_node_id"))) for item in page
            ],
        )
        return result

    def recover(self) -> None:
        """Reclaim work whose worker died; cheap enough to run before each command."""
        self.index_jobs.recover_interrupted()
        self.coverage.recover_interrupted()

    def _view(self, session_id: str) -> IntakeView:
        try:
            return self.workflow.get(session_id, PROFILE_ID)
        except NotFoundError as error:
            # Usually a sessionId from the server of another machine.
            raise NotFoundError(
                f"No session {session_id} on {host()}: a sessionId belongs to the "
                "server that returned it, on the machine with its project"
            ) from error

    def _phase(self, view: IntakeView) -> dict[str, Any]:
        state = view.state
        if state == IntakeState.PATH_PENDING:
            return {"phase": "index_failed", "error": view.error or "Paths were not configured"}
        if state == IntakeState.INDEXING:
            job = self.index_jobs.status(view.session_id)
            return {
                "phase": "indexing",
                "progress": job.progress,
                "attempt": job.attempt,
                "startedAt": job.started_at,
                "updatedAt": job.updated_at,
            }
        if state == IntakeState.FAILED:
            return {"phase": "index_failed", "error": view.error}
        catalog = view.repository_catalog or {}
        if state == IntakeState.CLARIFYING:
            health = (view.plan_preview or {}).get("healthCheck", {})
            return {
                "phase": "select_headers",
                "headerCount": len(catalog.get("header_candidates", ())),
                "blockers": health.get("blockers", []),
            }
        analysing = has_live_worker(self.database, ANALYSIS_ROLE, view.session_id)
        if state == IntakeState.PLAN_REVIEW:
            if analysing:
                return {"phase": "analysis_starting", "progress": "Confirming the plan"}
            if view.error:
                return {"phase": "analysis_failed", "error": view.error}
            preview = view.plan_preview or {}
            return {
                "phase": "ready_to_run",
                "headers": preview.get("target", {}).get("headers", []),
                "apiCount": len(preview.get("target", {}).get("apis", [])),
            }
        run = self.coverage.get(view.run_id)
        if run.status == "analyzing":
            return {"phase": "analyzing", "progress": "Analyzing coverage"}
        if run.status == "completed" and run.report is not None:
            classifications = list(run.report.get("classifications", ()))
            return {"phase": "completed", "summary": _coverage_summary(run.report, classifications)}
        if analysing:
            return {"phase": "analysis_starting", "progress": "Starting the analysis"}
        if run.status == "failed" or view.error:
            return {"phase": "analysis_failed", "error": run.error or view.error}
        return {"phase": "ready_to_run"}

    def _indexing_session(self, root: Path) -> str | None:
        with self.database.connect() as connection:
            row = connection.execute(
                """SELECT session_id FROM intake_sessions
                   WHERE state = 'INDEXING' AND profile_id = ?
                     AND json_extract(path_config_json, '$.project_root') = ?""",
                (PROFILE_ID, str(root)),
            ).fetchone()
        return row["session_id"] if row else None


def _relative(root: Path, path: str) -> str:
    candidate = Path(path).expanduser()
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(root).as_posix()
        except ValueError:
            return path  # validation reports the path outside the project root
    return path


def _page(offset: int, limit: int) -> tuple[int, int]:
    return max(0, int(offset)), min(max(1, int(limit)), MAX_PAGE)


def _matches(header: Mapping[str, Any], keyword: str | None) -> bool:
    if not keyword or not keyword.strip():
        return True
    needle = keyword.strip().casefold()
    names = (str(header.get("path", "")), *map(str, header.get("declarations", ())))
    return any(needle in name.casefold() for name in names)


def _header_summary(header: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "path": header.get("path"),
        "declarationCount": header.get("declaration_count", 0),
        "groundedApiCount": len(header.get("api_node_ids", ())),
        "testReachedApiCount": header.get("test_reached_api_count", 0),
        "testFilesReferencing": len(header.get("test_references", ())),
        "unresolvedDeclarations": len(header.get("unresolved_declarations", ())),
        "diagnostics": list(header.get("diagnostics", ())),
    }


def _coverage_summary(
    report: Mapping[str, Any], classifications: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    total = len(classifications)
    covered = sum(item.get("coverage") == "covered" for item in classifications)
    summary = report.get("summary", {})
    return {
        "targetApiCount": total,
        "covered": covered,
        "notCovered": total - covered,
        "coveredPercent": round(100 * covered / total, 1) if total else None,
        "testEntryPoints": summary.get("testEntryPoints"),
        "crossLanguageEdges": summary.get("crossLanguageEdges"),
        "possibleCrossLanguagePaths": summary.get("possibleCrossLanguagePaths"),
        "diagnostics": len(report.get("diagnostics", ())),
        "sourceCommit": report.get("source_commit"),
        "codegraphVersion": report.get("codegraph_version"),
    }


def _api_names(item: Mapping[str, Any], api: Mapping[str, Any] | None) -> set[str]:
    names = {item.get("api_name"), *((api or {}).get(key) for key in ("name", "qualifiedName"))}
    return {str(name).casefold() for name in names if name}


def _classification_summary(
    item: Mapping[str, Any], api: Mapping[str, Any] | None
) -> dict[str, Any]:
    chain = item.get("call_chain") or []
    summary: dict[str, Any] = {
        "api": (api or {}).get("qualifiedName") or (api or {}).get("name") or item.get("api_name"),
        "signature": item.get("api_name"),
        "relation": item.get("relation"),
        "basis": item.get("basis"),
        "wrapperStatus": item.get("wrapper_status"),
    }
    if chain:
        summary["reachedFrom"] = chain[0].get("label")
        summary["callChainLength"] = len(chain)
    if item.get("possible_cross_language_path"):
        summary["possibleCrossLanguagePath"] = True
    return summary
