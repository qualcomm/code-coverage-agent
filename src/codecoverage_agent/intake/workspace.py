# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Profile-owned Intake recovery and shared Project summaries."""

from __future__ import annotations

from ..database import AgentDatabase
from ..errors import InvalidStateTransitionError
from .models import IntakeState, IntakeView, WorkspaceProject, WorkspaceSession, WorkspaceView
from .workflow import IntakeWorkflow


class IntakeWorkspace:
    """Deep module for workspace visibility, ordering, and recovery eligibility.

    Its Interface is intentionally limited to ``list`` and ``resume``.  Callers
    never need to know which session states are recoverable, how they are
    sorted, or which Project fields are shared across Profiles.
    """

    _RESUMABLE_STATES = (
        IntakeState.PATH_PENDING,
        IntakeState.INDEXING,
        IntakeState.CLARIFYING,
        IntakeState.PLAN_REVIEW,
        IntakeState.FAILED,
    )

    def __init__(self, database: AgentDatabase, intake: IntakeWorkflow):
        self.database = database
        self.intake = intake
        self.database.initialize()

    def list(self, profile_id: str) -> WorkspaceView:
        """Return Profile-owned recoverable sessions and shared Project facts.

        Sessions are newest first with a stable session-id tie-breaker.  Paths,
        Plan contents, and Memory stay out of the shared Project projection.
        """

        states = tuple(str(state) for state in self._RESUMABLE_STATES)
        placeholders = ", ".join("?" for _ in states)
        with self.database.connect() as connection:
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            session_rows = connection.execute(
                f"""
                SELECT
                    sessions.session_id,
                    sessions.project_id,
                    projects.name AS project_name,
                    sessions.run_id,
                    sessions.state,
                    sessions.revision,
                    CASE WHEN sessions.state = 'INDEXING' THEN 'indexing' WHEN sessions.state = 'FAILED' THEN 'failed' WHEN indexes.snapshot_id IS NOT NULL THEN 'ready' ELSE 'not_initialized' END AS graph_status,
                    sessions.updated_at,
                    sessions.error
                FROM intake_sessions AS sessions
                JOIN projects ON projects.project_id = sessions.project_id
                LEFT JOIN index_snapshots AS indexes
                    ON indexes.snapshot_id = sessions.snapshot_id
                WHERE sessions.profile_id = ? AND sessions.state IN ({placeholders})
                ORDER BY sessions.updated_at DESC, sessions.session_id DESC
                """,
                (profile_id, *states),
            ).fetchall()
            project_rows = connection.execute(
                """
                SELECT
                    projects.project_id,
                    projects.name AS project_name,
                    CASE WHEN latest_session.state = 'INDEXING' THEN 'indexing' WHEN latest_session.state = 'FAILED' THEN 'failed' WHEN indexes.snapshot_id IS NOT NULL THEN 'ready' ELSE 'not_initialized' END AS graph_status,
                    indexes.indexed_at,
                    latest_run.run_id AS frozen_run_id,
                    latest_run.status AS frozen_run_status
                FROM projects
                LEFT JOIN intake_sessions AS latest_session ON latest_session.session_id = (
                    SELECT session_id FROM intake_sessions WHERE project_id = projects.project_id
                    ORDER BY updated_at DESC, session_id DESC LIMIT 1)
                LEFT JOIN index_snapshots AS indexes ON indexes.snapshot_id = latest_session.snapshot_id
                LEFT JOIN runs AS latest_run
                    ON latest_run.run_id = (
                        SELECT runs.run_id
                        FROM runs
                        WHERE runs.project_id = projects.project_id
                        ORDER BY runs.created_at DESC, runs.run_id DESC
                        LIMIT 1
                    )
                ORDER BY projects.updated_at DESC, projects.project_id DESC
                """
            ).fetchall()

        return WorkspaceView(
            resumable_sessions=tuple(
                WorkspaceSession(
                    session_id=row["session_id"],
                    project_id=row["project_id"],
                    project_name=row["project_name"],
                    run_id=row["run_id"],
                    state=IntakeState(row["state"]),
                    revision=int(row["revision"]),
                    graph_status=row["graph_status"],
                    updated_at=row["updated_at"],
                    error=row["error"],
                )
                for row in session_rows
            ),
            projects=tuple(
                WorkspaceProject(
                    project_id=row["project_id"],
                    project_name=row["project_name"],
                    graph_status=row["graph_status"],
                    indexed_at=row["indexed_at"],
                    frozen_run_id=row["frozen_run_id"],
                    frozen_run_status=row["frozen_run_status"],
                )
                for row in project_rows
            ),
        )

    def resume(self, profile_id: str, session_id: str) -> IntakeView:
        """Return an incomplete Intake for its owner; frozen work is read-only."""

        view = self.intake.get(session_id, actor_profile_id=profile_id)
        if view.state not in self._RESUMABLE_STATES:
            raise InvalidStateTransitionError(
                "Only incomplete Intake sessions can be resumed; frozen Plans are read-only"
            )
        return view
