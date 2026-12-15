# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Generate the Markdown report without rerunning coverage analysis or inspecting source."""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path

from ..errors import InvalidStateTransitionError
from ..plan import AnalysisPlan
from .generator import generate_markdown
from .models import ReportStatus, ReportView
from .service import MAX_REPORT_BYTES, ReportService

LOGGER = logging.getLogger(__name__)


class ReportExecutor:
    """Publish reports using an injected, hash-verifying B artifact reader."""

    def __init__(
        self,
        reports: ReportService,
        read_coverage: Callable[[str], bytes],
    ) -> None:
        self.reports = reports
        self.read_coverage = read_coverage

    def publish_run(self, run_id: str) -> ReportView | None:
        """Generate a completed run's report on the owner's behalf, without a browser.

        Returns None when the report is already published or another worker holds it.
        """
        with self.reports.database.connect() as connection:
            run = connection.execute(
                "SELECT initiated_by_profile_id FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        if run is None:
            return None
        owner = run["initiated_by_profile_id"]
        report = self.reports.request(run_id, actor_profile_id=owner)
        try:
            if report.status == ReportStatus.FAILED:
                report = self.reports.retry(report.report_id, actor_profile_ids=(owner,))
            if report.status != ReportStatus.PENDING:
                return None
            return self.execute(report.report_id, actor_profile_ids=(owner,))
        except InvalidStateTransitionError:
            # A browser claimed or retried the same report first.
            return None

    def execute(self, report_id: str, *, actor_profile_ids: Iterable[str]) -> ReportView:
        actors = tuple(actor_profile_ids)
        # Authorization and claiming occur outside the error handler: a caller
        # losing a claim must never fail another worker's running report.
        self.reports.get(report_id, actor_profile_ids=actors)
        task = self.reports.claim(report_id)
        temporary: Path | None = None
        try:
            with self.reports.database.connect() as connection:
                run = connection.execute(
                    "SELECT plan_id, plan_hash, status, report_hash FROM runs WHERE run_id = ?",
                    (task.run_id,),
                ).fetchone()
            if run is None or run["status"] != "completed":
                raise InvalidStateTransitionError("Coverage results are not complete")

            content = self.read_coverage(task.run_id)
            if hashlib.sha256(content).hexdigest() != run["report_hash"]:
                raise ValueError("Coverage artifact changed during report generation")
            plan = AnalysisPlan.model_validate_json(
                Path(task.plan_path).read_text(encoding="utf-8")
            )
            plan.verify_integrity(run["plan_hash"])
            if plan.plan_id != run["plan_id"]:
                raise ValueError("Frozen Plan identity does not match the Run")

            markdown = generate_markdown(run_id=task.run_id, plan=plan, coverage=content)
            encoded = markdown.encode("utf-8")
            if len(encoded) > MAX_REPORT_BYTES:
                raise ValueError("Generated Markdown exceeds the report size limit")
            artifact = Path(task.artifact_path).resolve()
            artifact.relative_to(self.reports.database.data_dir.resolve())
            if artifact.suffix.casefold() != ".md":
                raise ValueError("Report output must be Markdown")

            # Detect replacement/tampering between initial read and publication.
            if self.read_coverage(task.run_id) != content:
                raise ValueError("Coverage artifact changed during report generation")
            current_plan = AnalysisPlan.model_validate_json(
                Path(task.plan_path).read_text(encoding="utf-8")
            )
            current_plan.verify_integrity(run["plan_hash"])
            if current_plan.plan_id != plan.plan_id:
                raise ValueError("Frozen Plan changed during report generation")

            with tempfile.NamedTemporaryFile(
                dir=artifact.parent, prefix=".report-", suffix=".tmp", delete=False
            ) as stream:
                temporary = Path(stream.name)
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(artifact)
            temporary = None
            return self.reports.complete(report_id)
        except Exception as error:
            # Exception messages may include paths, model output or credentials.
            # Persist only the exception class and a bounded operational message.
            LOGGER.warning("Report generation failed (%s)", type(error).__name__)
            return self.reports.fail(
                report_id,
                f"Report generation failed ({type(error).__name__}). "
                "Check completed coverage, Frozen Plan integrity and report size.",
            )
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
