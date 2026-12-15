# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Application use cases shared by Web and CLI for the complete A/B flow."""

from __future__ import annotations

from dataclasses import dataclass

from .coverage import CoverageAnalysisService
from .coverage.models import CoverageRunView
from .intake import (
    ConfigurePaths,
    ConfirmPlan,
    IndexJobService,
    IntakeState,
    IntakeView,
    IntakeWorkflow,
    PathConfig,
)


@dataclass(frozen=True)
class ConfirmedAnalysis:
    intake: IntakeView
    analysis: CoverageRunView


class AnalysisApplication:
    def __init__(
        self, intake: IntakeWorkflow, index_jobs: IndexJobService, coverage: CoverageAnalysisService
    ):
        self.intake = intake
        self.index_jobs = index_jobs
        self.coverage = coverage

    def configure(
        self,
        session_id: str,
        paths: PathConfig,
        revision: int,
        *,
        actor_profile_id: str | None = None,
        asynchronous: bool = True,
    ) -> IntakeView:
        configured = self.intake.handle(
            session_id, ConfigurePaths(paths), revision, actor_profile_id=actor_profile_id
        )
        operation = self.index_jobs.submit if asynchronous else self.index_jobs.execute
        return operation(session_id, configured.revision)

    def confirm(
        self,
        session_id: str,
        revision: int,
        *,
        actor_profile_id: str | None = None,
        asynchronous: bool = True,
    ) -> ConfirmedAnalysis:
        view = self.intake.get(session_id, actor_profile_id=actor_profile_id)
        if view.state != IntakeState.CONFIRMED:
            view = self.intake.handle(
                session_id, ConfirmPlan(), revision, actor_profile_id=actor_profile_id
            )
        operation = self.coverage.submit if asynchronous else self.coverage.execute
        analysis = operation(view.run_id, actor_profile_id=actor_profile_id)
        return ConfirmedAnalysis(intake=view, analysis=analysis)
