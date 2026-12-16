# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Durable Markdown report handoff owned jointly by Web and the report generator."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from pathlib import Path

from ..database import AgentDatabase
from ..errors import AuthorizationError, InvalidStateTransitionError, NotFoundError
from ..security import redact_log_text
from ..serialization import isoformat, utc_now
from .models import ReportStatus, ReportTask, ReportView

MAX_REPORT_BYTES = 10 * 1024 * 1024


class ReportService:
    """Owns the Frozen Plan → report generator → Markdown artifact seam."""

    def __init__(self, database: AgentDatabase) -> None:
        self.database = database
        self.database.initialize()

    def recover_interrupted(self) -> int:
        """Fail interrupted claims only at explicit single-server startup.

        Never infer success from leftover Markdown. Pending requests remain
        available for deliberate generation; constructors remain read-only
        with respect to task states.
        """
        now = isoformat(utc_now())
        with self.database.transaction(immediate=True) as connection:
            result = connection.execute(
                """UPDATE report_requests
                SET status = ?, error = ?, updated_at = ?, completed_at = ?
                WHERE status = ?""",
                (
                    str(ReportStatus.FAILED),
                    "Report generation was interrupted by server shutdown; retry generation.",
                    now,
                    now,
                    str(ReportStatus.RUNNING),
                ),
            )
            return result.rowcount

    def request(self, run_id: str, *, actor_profile_id: str) -> ReportView:
        now = isoformat(utc_now())
        with self.database.transaction(immediate=True) as connection:
            run = connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if run is None:
                raise NotFoundError(f"Run not found: {run_id}")
            if run["initiated_by_profile_id"] != actor_profile_id:
                raise AuthorizationError("Only the Run owner may request its report")
            existing = connection.execute(
                "SELECT report_id FROM report_requests WHERE run_id = ?", (run_id,)
            ).fetchone()
            if existing is None:
                report_id = f"report-{uuid.uuid4().hex}"
                artifact_path = Path(run["plan_path"]).resolve().with_name("report.md")
                self._assert_managed_path(artifact_path)
                connection.execute(
                    """
                    INSERT INTO report_requests(
                        report_id, run_id, requested_by_profile_id, status, format,
                        artifact_path, created_at, updated_at
                    ) VALUES(?, ?, ?, ?, 'markdown', ?, ?, ?)
                    """,
                    (
                        report_id,
                        run_id,
                        actor_profile_id,
                        str(ReportStatus.PENDING),
                        str(artifact_path),
                        now,
                        now,
                    ),
                )
            else:
                report_id = existing["report_id"]
        return self.get(report_id, actor_profile_ids=(actor_profile_id,))

    def get_for_run(
        self,
        run_id: str,
        *,
        actor_profile_ids: Iterable[str],
        saved_profile_id: str | None = None,
    ) -> ReportView:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT report_id FROM report_requests WHERE run_id = ?", (run_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError(f"Report not found for Run: {run_id}")
        return self.get(
            row["report_id"],
            actor_profile_ids=actor_profile_ids,
            saved_profile_id=saved_profile_id,
        )

    def get(
        self,
        report_id: str,
        *,
        actor_profile_ids: Iterable[str] = (),
        saved_profile_id: str | None = None,
    ) -> ReportView:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM report_requests WHERE report_id = ?", (report_id,)
            ).fetchone()
            self._authorize(connection, row, tuple(actor_profile_ids))
            saved = False
            if saved_profile_id:
                saved = (
                    connection.execute(
                        """
                    SELECT 1 FROM saved_reports
                    WHERE profile_id = ? AND report_id = ?
                    """,
                        (saved_profile_id, report_id),
                    ).fetchone()
                    is not None
                )
        return self._view(row, saved=saved)

    def claim(self, report_id: str) -> ReportTask:
        """Claim one pending report and return the only inputs the report generator needs."""

        now = isoformat(utc_now())
        with self.database.transaction(immediate=True) as connection:
            row = connection.execute(
                """
                SELECT reports.*, runs.plan_path
                FROM report_requests reports
                JOIN runs ON runs.run_id = reports.run_id
                WHERE reports.report_id = ?
                """,
                (report_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Report not found: {report_id}")
            if row["status"] != ReportStatus.PENDING:
                raise InvalidStateTransitionError(f"Report cannot start from {row['status']}")
            connection.execute(
                """
                UPDATE report_requests SET status = ?, error = NULL, updated_at = ?
                WHERE report_id = ?
                """,
                (str(ReportStatus.RUNNING), now, report_id),
            )
        return ReportTask(
            report_id=report_id,
            run_id=row["run_id"],
            plan_path=row["plan_path"],
            artifact_path=row["artifact_path"],
        )

    def complete(self, report_id: str) -> ReportView:
        """Publish the Markdown file already written by the report generator."""

        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM report_requests WHERE report_id = ?", (report_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError(f"Report not found: {report_id}")
        if row["status"] != ReportStatus.RUNNING:
            raise InvalidStateTransitionError(f"Report cannot complete from {row['status']}")
        artifact = Path(row["artifact_path"]).resolve()
        self._assert_markdown_artifact(artifact)
        now = isoformat(utc_now())
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """
                UPDATE report_requests SET status = ?, error = NULL,
                    updated_at = ?, completed_at = ?
                WHERE report_id = ? AND status = ?
                """,
                (
                    str(ReportStatus.COMPLETED),
                    now,
                    now,
                    report_id,
                    str(ReportStatus.RUNNING),
                ),
            )
        return self.get(report_id, actor_profile_ids=(row["requested_by_profile_id"],))

    def fail(self, report_id: str, error: str) -> ReportView:
        now = isoformat(utc_now())
        with self.database.transaction(immediate=True) as connection:
            row = connection.execute(
                "SELECT * FROM report_requests WHERE report_id = ?", (report_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Report not found: {report_id}")
            if row["status"] not in {ReportStatus.PENDING, ReportStatus.RUNNING}:
                raise InvalidStateTransitionError(f"Report cannot fail from {row['status']}")
            connection.execute(
                """
                UPDATE report_requests SET status = ?, error = ?,
                    updated_at = ?, completed_at = ?
                WHERE report_id = ?
                """,
                (
                    str(ReportStatus.FAILED),
                    redact_log_text(error),
                    now,
                    now,
                    report_id,
                ),
            )
        return self.get(report_id, actor_profile_ids=(row["requested_by_profile_id"],))

    def retry(self, report_id: str, *, actor_profile_ids: Iterable[str]) -> ReportView:
        actors = tuple(actor_profile_ids)
        now = isoformat(utc_now())
        with self.database.transaction(immediate=True) as connection:
            row = connection.execute(
                "SELECT * FROM report_requests WHERE report_id = ?", (report_id,)
            ).fetchone()
            self._authorize(connection, row, actors)
            if row["status"] != ReportStatus.FAILED:
                raise InvalidStateTransitionError(f"Report cannot retry from {row['status']}")
            connection.execute(
                """
                UPDATE report_requests SET status = ?, error = NULL,
                    updated_at = ?, completed_at = NULL
                WHERE report_id = ?
                """,
                (str(ReportStatus.PENDING), now, report_id),
            )
        return self.get(report_id, actor_profile_ids=actors)

    def read_markdown(self, report_id: str, *, actor_profile_ids: Iterable[str]) -> str:
        actors = tuple(actor_profile_ids)
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM report_requests WHERE report_id = ?", (report_id,)
            ).fetchone()
            self._authorize(connection, row, actors)
        if row["status"] != ReportStatus.COMPLETED:
            raise InvalidStateTransitionError("Report Markdown is not ready")
        artifact = Path(row["artifact_path"]).resolve()
        self._assert_markdown_artifact(artifact)
        return artifact.read_text(encoding="utf-8")

    def save_to_profile(
        self,
        report_id: str,
        profile_id: str,
        *,
        actor_profile_ids: Iterable[str],
    ) -> ReportView:
        actors = tuple(actor_profile_ids)
        now = isoformat(utc_now())
        with self.database.transaction(immediate=True) as connection:
            row = connection.execute(
                "SELECT * FROM report_requests WHERE report_id = ?", (report_id,)
            ).fetchone()
            self._authorize(connection, row, actors)
            if row["status"] != ReportStatus.COMPLETED:
                raise InvalidStateTransitionError("Only a completed report can be saved")
            account = connection.execute(
                "SELECT 1 FROM accounts WHERE profile_id = ? AND status = 'active'",
                (profile_id,),
            ).fetchone()
            if account is None:
                raise AuthorizationError("Saving to Profile requires an Account")
            connection.execute(
                """
                INSERT INTO saved_reports(profile_id, report_id, saved_at)
                VALUES(?, ?, ?)
                ON CONFLICT(profile_id, report_id) DO UPDATE SET saved_at = excluded.saved_at
                """,
                (profile_id, report_id, now),
            )
        return self.get(
            report_id,
            actor_profile_ids=(*actors, profile_id),
            saved_profile_id=profile_id,
        )

    def _view(self, row: object, *, saved: bool) -> ReportView:
        status = ReportStatus(row["status"])
        artifact_path = None
        if status == ReportStatus.COMPLETED:
            artifact_path = (
                Path(row["artifact_path"]).resolve().relative_to(self.database.data_dir).as_posix()
            )
        return ReportView(
            report_id=row["report_id"],
            status=status,
            format=row["format"],
            artifact_path=artifact_path,
            error=row["error"],
            run_id=row["run_id"],
            saved_to_profile=saved,
        )

    @staticmethod
    def _authorize(connection: object, row: object, actors: tuple[str, ...]) -> None:
        if row is None:
            raise NotFoundError("Report not found")
        if row["requested_by_profile_id"] in actors:
            return
        if actors:
            placeholders = ",".join("?" for _ in actors)
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            saved = connection.execute(
                f"""
                SELECT 1 FROM saved_reports
                WHERE report_id = ? AND profile_id IN ({placeholders})
                """,
                (row["report_id"], *actors),
            ).fetchone()
            if saved is not None:
                return
        raise AuthorizationError("Report belongs to another session or Profile")

    def _assert_markdown_artifact(self, artifact: Path) -> None:
        self._assert_managed_path(artifact)
        if artifact.suffix.casefold() != ".md":
            raise ValueError("report artifact must be a .md file")
        if not artifact.is_file():
            raise FileNotFoundError(f"report artifact does not exist: {artifact}")
        if artifact.stat().st_size > MAX_REPORT_BYTES:
            raise ValueError("report artifact is too large")

    def _assert_managed_path(self, artifact: Path) -> None:
        try:
            artifact.resolve().relative_to(self.database.data_dir)
        except ValueError as error:
            raise ValueError("Report artifact must stay inside the Agent data directory") from error
