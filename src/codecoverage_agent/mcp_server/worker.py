# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Entry points of the detached worker processes that the MCP server starts."""

from __future__ import annotations

import logging

from ..coverage import CoverageAnalysisService
from ..database import AgentDatabase
from ..errors import ConcurrentModificationError
from ..intake import ConfirmPlan, IndexJobService, IntakeState, IntakeView, IntakeWorkflow
from ..leases import WorkerLease
from ..security import redact_log_text

LOGGER = logging.getLogger("codecoverage_agent.mcp_server.worker")

INDEX_ROLE = "index-worker"
# Leased per Intake session, from confirmation until the Run is finished; a live
# lease of this role means the session's analysis is under way.
ANALYSIS_ROLE = "analysis-worker"


def run_index_worker(database: AgentDatabase, workflow: IntakeWorkflow, job_id: str) -> int:
    """Claim and run one queued index job; return 0 when it succeeded."""
    with WorkerLease(database, INDEX_ROLE, subject_id=job_id) as lease:
        jobs = IndexJobService(database, workflow, workflow.indexer, lease=lease)
        try:
            jobs.run_job(job_id)
        finally:
            jobs.close()
    with database.connect() as connection:
        row = connection.execute(
            "SELECT status, error FROM index_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
    if row is None or row["status"] != "succeeded":
        LOGGER.error(
            "Index job %s ended %s: %s", job_id, row and row["status"], row and row["error"]
        )
        return 1
    return 0


def run_analysis_worker(
    database: AgentDatabase, workflow: IntakeWorkflow, session_id: str, worker_id: str | None
) -> int:
    """Confirm the session's Plan if needed and run its analysis; 0 when completed.

    ``worker_id`` adopts the lease the MCP server reserved before starting this
    process, so the session reads as busy without a gap.
    """
    with WorkerLease(database, ANALYSIS_ROLE, subject_id=session_id, worker_id=worker_id) as lease:
        coverage = CoverageAnalysisService(
            database, lease=lease, agent_overrides={"enabled": False}
        )
        try:
            view = _confirmed(workflow, session_id)
            result = coverage.execute(view.run_id)
        except Exception as error:
            detail = f"{type(error).__name__}: {redact_log_text(error)}"
            LOGGER.error("Analysis of %s did not start: %s", session_id, detail)
            workflow.record_error(session_id, detail)
            return 1
        finally:
            coverage.close()
    if result.status != "completed":
        LOGGER.error("Analysis of %s ended %s: %s", session_id, result.status, result.error)
        return 1
    return 0


def _confirmed(workflow: IntakeWorkflow, session_id: str) -> IntakeView:
    view = workflow.get(session_id)
    if view.state == IntakeState.CONFIRMED:
        return view
    try:
        return workflow.handle(session_id, ConfirmPlan(), view.revision)
    except ConcurrentModificationError:
        # Another worker confirmed it first; its Run is the one to execute.
        view = workflow.get(session_id)
        if view.state == IntakeState.CONFIRMED:
            return view
        raise
