# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Persistent asynchronous CodeGraph jobs bound to Intake sessions."""

from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ..database import AgentDatabase
from ..errors import (
    ConcurrentModificationError,
    InvalidStateTransitionError,
    NotFoundError,
    ProjectIndexBusyError,
    WorkerLaunchError,
)
from ..leases import LIVE_WORKER_IDS, WorkerLease, lease_cutoff, prune_expired_workers
from ..security import redact_log_text
from ..serialization import isoformat, utc_now
from .codegraph import CodeGraphIndexer
from .models import (
    IndexJobState,
    IndexJobView,
    IntakeState,
    RetryIndex,
)
from .workflow import IntakeWorkflow


class IndexJobService:
    """Deep module for durable CodeGraph execution, progress, and retry.

    Queues, worker threads, Build Root locks, and database updates
    remain implementation details so that Web callers cannot forge progress.

    Jobs run on this process's worker threads, owned by ``lease``. With a
    ``launcher``, ``submit`` instead hands each queued job to a detached worker
    process, which claims it under its own lease through ``run_job``.
    """

    _ACTIVE_STATES = (IndexJobState.QUEUED, IndexJobState.RUNNING)

    def __init__(
        self,
        database: AgentDatabase,
        intake: IntakeWorkflow,
        indexer: CodeGraphIndexer,
        *,
        max_workers: int = 1,
        lease: WorkerLease | None = None,
        launcher: Callable[[str], None] | None = None,
    ):
        self.database = database
        self.intake = intake
        self.indexer = indexer
        self.lease = lease
        self.launcher = launcher
        self.database.initialize()
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="codegraph-index"
        )
        self._futures: dict[str, Future[None]] = {}
        self._lock = threading.Lock()

    def submit(self, session_id: str, expected_revision: int):
        """Persist and schedule the configured session, returning immediately."""

        view = self.intake.get(session_id)
        if view.state != IntakeState.INDEXING:
            raise InvalidStateTransitionError(f"IndexJob submit is not allowed from {view.state}")
        if not view.path_config:
            raise InvalidStateTransitionError("Cannot submit indexing before paths are configured")

        root = str(view.path_config["project_root"])
        if self.launcher is None:
            self._schedule(self._enqueue(session_id, expected_revision, root, self._owner_id))
            return view
        # The detached worker claims the job; until then it is unowned and is
        # reclaimed only if no worker picks it up within a lease period.
        job_id = self._enqueue(session_id, expected_revision, root, None)
        try:
            self.launcher(job_id)
        except Exception as error:
            detail = f"{type(error).__name__}: {redact_log_text(error)}"
            if self._finish(job_id, IndexJobState.FAILED, "Worker did not start", detail, None):
                self.intake.fail_index(session_id, detail)
            raise WorkerLaunchError(f"Could not start the indexing worker: {detail}") from error
        return view

    def run_job(self, job_id: str) -> None:
        """Claim and run one queued job in this process; used by detached workers."""
        self._run(job_id)

    def execute(self, session_id: str, expected_revision: int):
        """Run the same durable indexing operation synchronously for CLI callers."""
        view = self.intake.get(session_id)
        if not view.path_config:
            raise InvalidStateTransitionError("Configure paths before indexing")
        job_id = self._enqueue(
            session_id, expected_revision, str(view.path_config["project_root"]), self._owner_id
        )
        self._run(job_id)
        return self.intake.get(session_id)

    def status(self, session_id: str) -> IndexJobView:
        """Return server-authored job progress for one Intake session."""

        with self.database.connect() as connection:
            session = connection.execute(
                "SELECT session_id FROM intake_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if session is None:
                raise NotFoundError(f"Intake session not found: {session_id}")
            row = connection.execute(
                "SELECT * FROM index_jobs WHERE session_id = ?", (session_id,)
            ).fetchone()
        if row is None:
            return IndexJobView(
                session_id=session_id,
                job_id=None,
                state=IndexJobState.MISSING,
                attempt=0,
                progress="Waiting for an indexing job",
                error=None,
                updated_at=None,
            )
        return IndexJobView(
            session_id=row["session_id"],
            job_id=row["job_id"],
            state=IndexJobState(row["status"]),
            attempt=int(row["attempt"]),
            progress=row["progress"],
            error=row["error"],
            updated_at=row["updated_at"],
            started_at=row["started_at"],
        )

    def retry(self, session_id: str, expected_revision: int):
        """Requeue a failed indexing job without creating a new Intake or Run."""

        configured = self.intake.handle(session_id, RetryIndex(), expected_revision)
        return self.submit(session_id, configured.revision)

    def close(self) -> None:
        """Wait for active workers; used by process shutdown and module tests."""

        self._executor.shutdown(wait=True)

    @property
    def _owner_id(self) -> str | None:
        return self.lease.worker_id if self.lease else None

    def _enqueue(
        self, session_id: str, expected_revision: int, build_root: str, owner_id: str | None
    ) -> str:
        now = isoformat(utc_now())
        active_values = tuple(str(state) for state in self._ACTIVE_STATES)
        placeholders = ", ".join("?" for _ in active_values)
        with self.database.transaction(immediate=True) as connection:
            session = connection.execute(
                "SELECT revision, state, project_id FROM intake_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if session is None:
                raise NotFoundError(f"Intake session not found: {session_id}")
            if int(session["revision"]) != expected_revision:
                raise ConcurrentModificationError(
                    f"Expected revision {expected_revision}, current revision is {session['revision']}"
                )
            if IntakeState(session["state"]) != IntakeState.INDEXING:
                raise InvalidStateTransitionError(
                    f"IndexJob submit is not allowed from {session['state']}"
                )
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            active = connection.execute(
                f"""
                SELECT job_id, session_id FROM index_jobs
                WHERE build_root = ? AND status IN ({placeholders})
                """,
                (build_root, *active_values),
            ).fetchone()
            if active is not None and active["session_id"] != session_id:
                raise ProjectIndexBusyError("This Build Root is already being indexed")
            existing = connection.execute(
                "SELECT job_id, status FROM index_jobs WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if existing is None:
                job_id = f"index-{uuid.uuid4().hex}"
                connection.execute(
                    """
                    INSERT INTO index_jobs(
                        job_id, session_id, project_id, build_root, status, worker_id, attempt,
                        progress, error, created_at, updated_at
                    ) VALUES(?, ?, ?, ?, ?, ?, 1, 'Queued for CodeGraph', NULL, ?, ?)
                    """,
                    (
                        job_id,
                        session_id,
                        session["project_id"],
                        build_root,
                        str(IndexJobState.QUEUED),
                        owner_id,
                        now,
                        now,
                    ),
                )
            elif existing["status"] in {str(state) for state in self._ACTIVE_STATES}:
                job_id = existing["job_id"]
            elif existing["status"] == str(IndexJobState.FAILED):
                job_id = existing["job_id"]
                connection.execute(
                    """
                    UPDATE index_jobs SET
                        status = ?, worker_id = ?, attempt = attempt + 1,
                        progress = 'Queued for retry', error = NULL, updated_at = ?,
                        started_at = NULL, completed_at = NULL
                    WHERE job_id = ?
                    """,
                    (str(IndexJobState.QUEUED), owner_id, now, job_id),
                )
            else:
                raise InvalidStateTransitionError(
                    f"IndexJob {existing['job_id']} is already complete"
                )
        return job_id

    def _schedule(self, job_id: str) -> None:
        with self._lock:
            future = self._futures.get(job_id)
            if future is not None and not future.done():
                return
            self._futures[job_id] = self._executor.submit(self._run, job_id)

    def _run(self, job_id: str) -> None:
        session_id: str | None = None
        # The status this process holds the job in. Writes are refused once the job
        # was reclaimed (an expired lease) or requeued for another owner.
        held = IndexJobState.QUEUED
        try:
            job = self._start(job_id)
            if job is None:
                return
            held = IndexJobState.RUNNING
            session_id = job["session_id"]
            view = self.intake.get(session_id)
            if view.state != IntakeState.INDEXING or not view.path_config:
                self._finish(
                    job_id,
                    IndexJobState.FAILED,
                    "Index result superseded",
                    "The Intake was no longer indexing when the job started",
                    held,
                )
                return
            last_update = 0.0
            last_stage = ""

            def progress(message: str) -> None:
                nonlocal last_update, last_stage
                now = time.monotonic()
                stage = message.split(":", 1)[0]
                if stage != last_stage or now - last_update >= 1:
                    self._progress(job_id, message)
                    last_update, last_stage = now, stage

            progress("Building CodeGraph")
            result = self.indexer.index(self._project_root(view.path_config), progress=progress)
            progress("Building repository catalog")
            completed = self.intake.complete_index(session_id, result, progress=progress)
            if completed.state == IntakeState.CLARIFYING:
                self._finish(job_id, IndexJobState.SUCCEEDED, "CodeGraph ready", None, held)
            else:
                self._finish(
                    job_id,
                    IndexJobState.FAILED,
                    "Index result superseded",
                    "The Intake was no longer indexing when CodeGraph completed",
                    held,
                )
        except Exception as error:
            detail = f"{type(error).__name__}: {redact_log_text(error)}"
            # Publish the job failure before exposing the retryable Intake state.
            # A retry that arrives while this worker is still unwinding can then
            # mark the same durable job as queued; ``finally`` will reschedule it.
            published = self._finish(job_id, IndexJobState.FAILED, "CodeGraph failed", detail, held)
            if published and session_id is not None:
                try:
                    self.intake.fail_index(session_id, detail)
                except Exception:
                    pass
        finally:
            with self._lock:
                self._futures.pop(job_id, None)
            if self.launcher is None and self._is_queued(job_id):
                self._schedule(job_id)

    @staticmethod
    def _project_root(path_config: dict[str, Any]) -> Path:
        return Path(str(path_config["project_root"]))

    def _start(self, job_id: str) -> Any | None:
        now = isoformat(utc_now())
        with self.database.transaction(immediate=True) as connection:
            row = connection.execute(
                "SELECT * FROM index_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None or row["status"] != str(IndexJobState.QUEUED):
                return None
            connection.execute(
                """
                UPDATE index_jobs SET status = ?, worker_id = ?,
                    progress = 'Starting CodeGraph', updated_at = ?, started_at = ?
                WHERE job_id = ?
                """,
                (str(IndexJobState.RUNNING), self._owner_id, now, now, job_id),
            )
            return row

    def _progress(self, job_id: str, progress: str) -> None:
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """UPDATE index_jobs SET progress = ?, updated_at = ?
                   WHERE job_id = ? AND status = ? AND worker_id IS ?""",
                (
                    progress,
                    isoformat(utc_now()),
                    job_id,
                    str(IndexJobState.RUNNING),
                    self._owner_id,
                ),
            )

    def _finish(
        self,
        job_id: str,
        state: IndexJobState,
        progress: str,
        error: str | None,
        held: IndexJobState | None,
    ) -> bool:
        """Complete the job if this process still ``held`` it; None means unclaimed."""
        now = isoformat(utc_now())
        if held == IndexJobState.RUNNING:
            guard, parameters = "status = ? AND worker_id IS ?", (str(held), self._owner_id)
        else:
            guard, parameters = "status = ?", (str(IndexJobState.QUEUED),)
        with self.database.transaction(immediate=True) as connection:
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            updated = connection.execute(
                f"""
                UPDATE index_jobs SET status = ?, progress = ?, error = ?,
                    updated_at = ?, completed_at = ?
                WHERE job_id = ? AND {guard}
                """,
                (str(state), progress, error, now, now, job_id, *parameters),
            )
        return updated.rowcount > 0

    def _is_queued(self, job_id: str) -> bool:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT status FROM index_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        return row is not None and row["status"] == str(IndexJobState.QUEUED)

    def recover_interrupted(self, *, now: datetime | None = None) -> int:
        """Fail indexing that no live process owns; return the number of jobs reclaimed.

        Owned jobs are reclaimed once their owner's lease expires. Unowned jobs, and
        INDEXING sessions without an active job, are reclaimed once they have not
        changed for a lease period, which covers a worker that never started.
        Safe to call from any process at any time.
        """
        current = isoformat(now or utc_now())
        cutoff = lease_cutoff(now)
        detail = "CodeGraph indexing was interrupted; retry indexing"
        with self.database.transaction(immediate=True) as connection:
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            stale = connection.execute(
                f"""SELECT job_id, session_id FROM index_jobs
                    WHERE status IN ('queued', 'running') AND (
                        (worker_id IS NULL AND julianday(updated_at) < julianday(:cutoff))
                        OR (worker_id IS NOT NULL AND worker_id NOT IN ({LIVE_WORKER_IDS})))""",
                {"cutoff": cutoff},
            ).fetchall()
            connection.executemany(
                """UPDATE index_jobs SET status = 'failed', progress = 'Interrupted; retry required',
                   error = 'CodeGraph indexing was interrupted', updated_at = ?, completed_at = ?
                   WHERE job_id = ?""",
                [(current, current, row["job_id"]) for row in stale],
            )
            connection.executemany(
                """UPDATE intake_sessions SET state = 'FAILED', revision = revision + 1,
                   error = ?, updated_at = ? WHERE session_id = ? AND state = 'INDEXING'""",
                [(detail, current, row["session_id"]) for row in stale],
            )
            connection.execute(
                """UPDATE intake_sessions SET state = 'FAILED', revision = revision + 1,
                   error = :detail, updated_at = :now
                   WHERE state = 'INDEXING' AND julianday(updated_at) < julianday(:cutoff)
                     AND NOT EXISTS (
                         SELECT 1 FROM index_jobs
                         WHERE index_jobs.session_id = intake_sessions.session_id
                           AND status IN ('queued', 'running'))""",
                {"detail": detail, "now": current, "cutoff": cutoff},
            )
            prune_expired_workers(connection, cutoff)
        return len(stale)
