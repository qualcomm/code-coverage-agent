# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Run-owned execution of the coverage analysis module."""

from __future__ import annotations

import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from codecoverage_agent.coverage.workflow import analyze
from codecoverage_agent.plan import AnalysisPlan

from ..artifacts import sha256_file
from ..database import AgentDatabase
from ..errors import AuthorizationError, InvalidStateTransitionError, NotFoundError
from ..leases import LIVE_WORKER_IDS, WorkerLease, lease_cutoff, prune_expired_workers
from ..security import redact_log_text
from ..serialization import isoformat, utc_now
from .models import CoverageRunView

Analyzer = Callable[[AnalysisPlan], Mapping[str, Any]]
LOGGER = logging.getLogger(__name__)


class CoverageAnalysisService:
    """Runs coverage analysis from a frozen ``plan/2.0`` and owns Run persistence.

    Claimed Runs are owned by ``lease``; recovery reclaims only Runs whose owner is
    gone, and a reclaimed Run's late result is discarded.
    """

    def __init__(
        self,
        database: AgentDatabase,
        *,
        analyzer: Analyzer = analyze,
        agent_overrides: Mapping[str, Any] | None = None,
        max_workers: int = 1,
        lease: WorkerLease | None = None,
    ) -> None:
        self.database = database
        self.lease = lease
        self.analyzer = analyzer
        self.agent_overrides = dict(agent_overrides or {})
        self.database.initialize()
        # Called with the run ID after a run commits as completed.
        self.completion_hooks: list[Callable[[str], None]] = []
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="coverage-analysis"
        )

    def close(self) -> None:
        self._executor.shutdown(wait=True)

    def get(self, run_id: str) -> CoverageRunView:
        row = self._run_row(run_id)
        content = self._coverage_content(row)
        return CoverageRunView(
            run_id=row["run_id"],
            project_id=row["project_id"],
            status=row["status"],
            plan_path=row["plan_path"],
            coverage_path=row["coverage_path"],
            report_hash=row["report_hash"],
            error=row["error"],
            created_at=row["created_at"],
            completed_at=row["completed_at"],
            report=json.loads(content) if content is not None else None,
        )

    def read_coverage(self, run_id: str) -> bytes:
        """Return the exact completed artifact bytes that match the Run's hash."""
        content = self._coverage_content(self._run_row(run_id))
        if content is None:
            raise InvalidStateTransitionError("Coverage results are not complete")
        return content

    def _run_row(self, run_id: str) -> Any:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"Run not found: {run_id}")
        return row

    @staticmethod
    def _coverage_content(row: Any) -> bytes | None:
        if row["status"] != "completed":
            return None
        coverage_path = Path(row["coverage_path"]) if row["coverage_path"] else None
        if coverage_path is None or not coverage_path.is_file():
            raise FileNotFoundError("The completed Run's coverage artifact is missing")
        content = coverage_path.read_bytes()
        if hashlib.sha256(content).hexdigest() != row["report_hash"]:
            raise ValueError("Coverage artifact no longer matches the completed Run")
        return content

    def submit(self, run_id: str, *, actor_profile_id: str | None = None) -> CoverageRunView:
        claimed = self._claim(run_id, actor_profile_id=actor_profile_id)
        if claimed:
            # The durable claim is the single scheduling gate. A failed worker may
            # still be unwinding when a retry arrives; its Future must not suppress it.
            self._executor.submit(self._execute_claimed, run_id)
        return self.get(run_id)

    def execute(self, run_id: str, *, actor_profile_id: str | None = None) -> CoverageRunView:
        if self._claim(run_id, actor_profile_id=actor_profile_id):
            self._execute_claimed(run_id)
        return self.get(run_id)

    def _claim(self, run_id: str, *, actor_profile_id: str | None) -> bool:
        with self.database.transaction(immediate=True) as connection:
            row = connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Run not found: {run_id}")
            if actor_profile_id and row["initiated_by_profile_id"] != actor_profile_id:
                raise AuthorizationError("Only the initiating Profile may start this Run")
            if row["status"] == "completed":
                coverage_path = Path(row["coverage_path"] or "")
                if coverage_path.is_file():
                    return False
            if row["status"] == "analyzing":
                return False
            if row["status"] not in {"planned", "failed"}:
                raise InvalidStateTransitionError(
                    f"Coverage analysis is not allowed from {row['status']}"
                )
            connection.execute(
                """
                UPDATE runs SET status = 'analyzing', worker_id = ?, error = NULL,
                    report_hash = NULL, coverage_path = NULL, completed_at = NULL
                WHERE run_id = ?
                """,
                (self._owner_id, run_id),
            )
        return True

    def _execute_claimed(self, run_id: str) -> None:
        try:
            with self.database.connect() as connection:
                row = connection.execute(
                    "SELECT plan_path, plan_hash FROM runs WHERE run_id = ?", (run_id,)
                ).fetchone()
            if row is None:
                raise NotFoundError(f"Run not found: {run_id}")
            plan_path = Path(row["plan_path"])
            if not plan_path.is_file():
                raise FileNotFoundError(f"Frozen Plan does not exist: {plan_path}")
            plan = AnalysisPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
            plan.verify_integrity(row["plan_hash"])
            agent = plan.agent.model_copy(update=self.agent_overrides)
            plan = plan.model_copy(
                update={
                    "output_dir": plan_path.parent.resolve(),
                    "task_store_path": self.database.db_path,
                    "agent": agent,
                }
            )
            self.analyzer(plan)
            coverage_path = plan.output_dir / "coverage.json"
            if not coverage_path.is_file():
                raise FileNotFoundError(
                    f"Coverage analysis did not produce coverage.json: {coverage_path}"
                )
            now = isoformat(utc_now())
            with self.database.transaction(immediate=True) as connection:
                completed = connection.execute(
                    """
                    UPDATE runs SET status = 'completed', coverage_path = ?,
                        report_hash = ?, error = NULL, completed_at = ?
                    WHERE run_id = ? AND status = 'analyzing' AND worker_id IS ?
                    """,
                    (str(coverage_path), sha256_file(coverage_path), now, run_id, self._owner_id),
                ).rowcount
        except Exception as error:
            now = isoformat(utc_now())
            detail = f"{type(error).__name__}: {redact_log_text(error)}"
            with self.database.transaction(immediate=True) as connection:
                connection.execute(
                    """
                    UPDATE runs SET status = 'failed', error = ?, completed_at = ?
                    WHERE run_id = ? AND status = 'analyzing' AND worker_id IS ?
                    """,
                    (detail, now, run_id, self._owner_id),
                )
            return
        if not completed:
            return
        # Hooks follow the commit and never change the Run's outcome.
        for hook in tuple(self.completion_hooks):
            try:
                hook(run_id)
            except Exception:  # noqa: BLE001
                LOGGER.exception("Run completion hook failed for %s", run_id)

    @property
    def _owner_id(self) -> str | None:
        return self.lease.worker_id if self.lease else None

    def recover_interrupted(self, *, now: datetime | None = None) -> int:
        """Fail analyzing Runs that no live process owns; return how many.

        Safe to call from any process at any time: a Run owned by a live lease is
        never touched. Runs claimed without a lease have no owner to wait for.
        """
        current = isoformat(now or utc_now())
        cutoff = lease_cutoff(now)
        detail = "Coverage analysis was interrupted; retry the Run"
        with self.database.transaction(immediate=True) as connection:
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            updated = connection.execute(
                f"""
                UPDATE runs SET status = 'failed', error = :detail, completed_at = :now
                WHERE status = 'analyzing'
                  AND (worker_id IS NULL OR worker_id NOT IN ({LIVE_WORKER_IDS}))
                """,
                {"detail": detail, "now": current, "cutoff": cutoff},
            )
            prune_expired_workers(connection, cutoff)
        return updated.rowcount
