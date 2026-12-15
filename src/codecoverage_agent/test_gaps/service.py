# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Run-authorized persistence and execution for AI test-gap analysis."""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Iterable

from pydantic import ValidationError

from ..coverage import CoverageAnalysisService
from ..database import AgentDatabase, canonical_json
from ..errors import (
    AuthorizationError,
    CodeCoverageAgentError,
    InvalidStateTransitionError,
    NotFoundError,
    TestGapAnalysisError,
)
from ..plan import AnalysisPlan
from .analyzer import analyze_test_gaps, artifact_paths, render_markdown
from .models import GapFailure, TestChangeSuggestion, TestGapAnalysisArtifact

LOGGER = logging.getLogger(__name__)
MAX_ARTIFACT_BYTES = 4 * 1024 * 1024
MAX_MARKDOWN_BYTES = 2 * 1024 * 1024
MAX_CONCURRENT_ANALYSES = 2


class TestGapAnalysisService:
    def __init__(
        self,
        database: AgentDatabase,
        analysis: CoverageAnalysisService,
        responder,
    ) -> None:
        self.database = database
        self.analysis = analysis
        self.responder = responder
        # Model calls take minutes, so requests run here instead of on an HTTP thread.
        self._executor = ThreadPoolExecutor(
            max_workers=MAX_CONCURRENT_ANALYSES, thread_name_prefix="test-gaps"
        )
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}

    def _run(self, run_id: str, actor_profile_ids: Iterable[str]):
        with self.database.connect() as connection:
            row = connection.execute(
                """
                SELECT run_id, initiated_by_profile_id, plan_id, plan_hash, plan_path,
                       status, report_hash, coverage_path
                FROM runs WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
        if row is None:
            raise NotFoundError("Run not found")
        if row["initiated_by_profile_id"] not in set(actor_profile_ids):
            raise AuthorizationError("Run does not belong to this Profile or Guest Session")
        return row

    @staticmethod
    def _plan(row) -> AnalysisPlan:
        plan = AnalysisPlan.model_validate_json(Path(row["plan_path"]).read_text(encoding="utf-8"))
        plan.verify_integrity(row["plan_hash"])
        if plan.plan_id != row["plan_id"]:
            raise TestGapAnalysisError("Frozen Plan identity does not match the Run")
        return plan

    @staticmethod
    def _atomic_write(path: Path, content: bytes, *, limit: int) -> None:
        if len(content) > limit:
            raise TestGapAnalysisError("AI test-gap artifact exceeds its size limit")
        temporary: Path | None = None
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with tempfile.NamedTemporaryFile(
                dir=path.parent,
                prefix=f".{path.name}-",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temporary = Path(stream.name)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def execute(
        self,
        run_id: str,
        *,
        actor_profile_ids: Iterable[str],
        model_owner_id: str,
        selected_api_node_ids: tuple[str, ...],
        on_progress: Callable[[TestChangeSuggestion | GapFailure, tuple[dict, ...]], None]
        | None = None,
    ) -> TestGapAnalysisArtifact:
        row = self._run(run_id, actor_profile_ids)
        if row["status"] != "completed":
            raise InvalidStateTransitionError("Coverage results are not complete")
        content = self.analysis.read_coverage(run_id)
        coverage_hash = hashlib.sha256(content).hexdigest()
        if coverage_hash != row["report_hash"]:
            raise TestGapAnalysisError("Coverage artifact changed before AI analysis")
        plan = self._plan(row)
        artifact = analyze_test_gaps(
            responder=self.responder,
            owner_id=model_owner_id,
            run_id=run_id,
            plan=plan,
            coverage_bytes=content,
            selected_api_node_ids=selected_api_node_ids,
            on_progress=on_progress,
        )

        # Re-check immutable inputs after the model call before publishing.
        current_row = self._run(run_id, actor_profile_ids)
        current = self.analysis.read_coverage(run_id)
        if (
            current_row["status"] != "completed"
            or hashlib.sha256(current).hexdigest() != coverage_hash
            or current != content
        ):
            raise TestGapAnalysisError("Coverage artifact changed during AI analysis")
        self._plan(current_row)

        if not row["coverage_path"]:
            raise TestGapAnalysisError("Run has no managed coverage artifact path")
        run_directory = Path(row["coverage_path"]).resolve().parent
        json_path, markdown_path = artifact_paths(run_directory)
        try:
            json_path.resolve().relative_to(self.database.data_dir.resolve())
            markdown_path.resolve().relative_to(self.database.data_dir.resolve())
        except ValueError as error:
            raise TestGapAnalysisError(
                "AI artifact path escapes the Agent data directory"
            ) from error

        encoded_json = canonical_json(artifact.model_dump(mode="json", by_alias=True)).encode(
            "utf-8"
        )
        encoded_markdown = render_markdown(artifact).encode("utf-8")
        self._atomic_write(json_path, encoded_json, limit=MAX_ARTIFACT_BYTES)
        self._atomic_write(markdown_path, encoded_markdown, limit=MAX_MARKDOWN_BYTES)
        return artifact

    def submit(
        self,
        run_id: str,
        *,
        actor_profile_ids: Iterable[str],
        model_owner_id: str,
        selected_api_node_ids: tuple[str, ...],
    ) -> dict[str, Any]:
        """Start one background analysis per run; poll :meth:`status` for its progress."""
        actors = tuple(actor_profile_ids)
        row = self._run(run_id, actors)
        if row["status"] != "completed":
            raise InvalidStateTransitionError("Coverage results are not complete")
        with self._lock:
            if self._jobs.get(run_id, {}).get("status") == "running":
                raise InvalidStateTransitionError("AI test-gap analysis is already running")
            job = {
                "status": "running",
                "error": None,
                "apiNodeIds": list(
                    dict.fromkeys(item.strip() for item in selected_api_node_ids if item.strip())
                ),
                "suggestions": [],
                "failures": [],
                # The files that the suggestions so far cite.
                "evidenceManifest": [],
            }
            self._jobs[run_id] = job
            self._executor.submit(
                self._work, run_id, job, actors, model_owner_id, tuple(selected_api_node_ids)
            )
            return dict(job)

    def _work(self, run_id, job, actors, model_owner_id, selected_api_node_ids) -> None:
        def progress(item: TestChangeSuggestion | GapFailure, evidence: tuple[dict, ...]) -> None:
            key = "failures" if isinstance(item, GapFailure) else "suggestions"
            with self._lock:
                job[key].append(item.model_dump(mode="json", by_alias=True))
                known = {entry["refId"] for entry in job["evidenceManifest"]}
                job["evidenceManifest"].extend(
                    entry for entry in evidence if entry["refId"] not in known
                )

        try:
            self.execute(
                run_id,
                actor_profile_ids=actors,
                model_owner_id=model_owner_id,
                selected_api_node_ids=selected_api_node_ids,
                on_progress=progress,
            )
        except CodeCoverageAgentError as error:
            outcome = {"status": "failed", "error": str(error)}
        except Exception as error:  # noqa: BLE001 - the worker must always record an outcome
            LOGGER.exception("AI test-gap analysis failed for run %s", run_id)
            outcome = {
                "status": "failed",
                "error": f"AI test-gap analysis failed ({type(error).__name__}).",
            }
        else:
            outcome = {"status": "completed", "error": None}
        with self._lock:
            job.update(outcome)

    def status(self, run_id: str, *, actor_profile_ids: Iterable[str]) -> dict[str, Any]:
        self._run(run_id, actor_profile_ids)
        with self._lock:
            job = self._jobs.get(run_id)
            if job is None:
                return {"status": "idle", "error": None}
            # Answers arrive one API at a time; copy them so the page can show each early.
            return {
                key: list(value) if isinstance(value, list) else value for key, value in job.items()
            }

    def close(self) -> None:
        self._executor.shutdown(wait=True, cancel_futures=True)

    def get(
        self,
        run_id: str,
        *,
        actor_profile_ids: Iterable[str],
    ) -> TestGapAnalysisArtifact:
        row = self._run(run_id, actor_profile_ids)
        self._plan(row)
        if not row["coverage_path"]:
            raise TestGapAnalysisError("Run has no managed coverage artifact path")
        json_path, _ = artifact_paths(Path(row["coverage_path"]).resolve().parent)
        if not json_path.is_file():
            raise NotFoundError("AI test-gap analysis not found")
        if json_path.stat().st_size > MAX_ARTIFACT_BYTES:
            raise TestGapAnalysisError("AI test-gap artifact exceeds its size limit")
        try:
            artifact = TestGapAnalysisArtifact.model_validate_json(
                json_path.read_text(encoding="utf-8")
            )
        except (OSError, UnicodeDecodeError, ValidationError) as error:
            raise TestGapAnalysisError("AI test-gap artifact is invalid") from error
        if (
            artifact.run_id != run_id
            or artifact.plan_id != row["plan_id"]
            or artifact.plan_hash != row["plan_hash"]
            or artifact.coverage_hash != row["report_hash"]
        ):
            raise TestGapAnalysisError("AI test-gap artifact lineage is invalid")
        return artifact

    def read_markdown(
        self,
        run_id: str,
        *,
        actor_profile_ids: Iterable[str],
    ) -> bytes:
        row = self._run(run_id, actor_profile_ids)
        self._plan(row)
        if not row["coverage_path"]:
            raise TestGapAnalysisError("Run has no managed coverage artifact path")
        _, markdown_path = artifact_paths(Path(row["coverage_path"]).resolve().parent)
        if not markdown_path.is_file():
            raise NotFoundError("AI test-gap Markdown not found")
        content = markdown_path.read_bytes()
        if len(content) > MAX_MARKDOWN_BYTES:
            raise TestGapAnalysisError("AI test-gap Markdown exceeds its size limit")
        # Require the JSON artifact and lineage to be valid before serving Markdown.
        self.get(run_id, actor_profile_ids=actor_profile_ids)
        return content
