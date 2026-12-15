# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Assess a Frozen Plan against its own content snapshot, never a Project's latest index."""

from __future__ import annotations

import json
from pathlib import Path

from ..artifacts import sha256_file
from ..database import AgentDatabase
from ..errors import NotFoundError
from ..plan import AnalysisPlan
from ..snapshots import source_manifest
from .models import ChangeImpact, IntakeRequest, PlanFreshnessAssessment, PlanFreshnessStart
from .workflow import IntakeWorkflow


class PlanFreshnessService:
    REVIEW_FIELDS = ("target.headers",)

    def __init__(self, database: AgentDatabase, intake: IntakeWorkflow):
        self.database = database
        self.intake = intake

    def assess(self, run_id: str) -> PlanFreshnessAssessment:
        row, payload = self._load(run_id)
        plan = AnalysisPlan.model_validate(payload)
        plan.verify_integrity(row["plan_hash"])
        root = plan.project_root
        paths_exist = root.is_dir() and all(
            (root / path).is_dir() for path in (*plan.project.product_paths, *plan.test_paths)
        )
        graph_changed = (
            not plan.codegraph_db.is_file() or sha256_file(plan.codegraph_db) != plan.graph_db_hash
        )
        current = source_manifest(root) if paths_exist else {}
        changed = tuple(
            sorted(
                name
                for name in current.keys() | plan.source.files.keys()
                if current.get(name) != plan.source.files.get(name)
            )
        )
        if not paths_exist or graph_changed:
            impact = ChangeImpact.INVALID
            reasons = (
                "Configured paths or the immutable graph snapshot are unavailable or changed",
            )
            fields = ("project.paths",)
        elif changed:
            impact = ChangeImpact.REVIEW
            reasons = ("Source inputs changed since confirmation; index and confirm a new Plan",)
            fields = self.REVIEW_FIELDS
        else:
            impact = ChangeImpact.REUSABLE
            reasons = ("All analysis inputs still match the confirmed snapshot",)
            fields = ()
        return PlanFreshnessAssessment(
            run_id=run_id,
            project_id=row["project_id"],
            impact=impact,
            reasons=reasons,
            affected_fields=fields,
            baseline_commit=plan.source_commit,
            current_commit=plan.source_commit if not changed else None,
            changed_paths=changed,
            dirty=bool(changed),
            graph_changed=graph_changed,
        )

    def start_followup(
        self, run_id: str, profile_id: str, profile_name: str | None = None
    ) -> PlanFreshnessStart:
        assessment = self.assess(run_id)
        if assessment.impact == ChangeImpact.REUSABLE:
            return PlanFreshnessStart(assessment=assessment)
        row, plan = self._load(run_id)
        request = IntakeRequest(
            profile_id=profile_id,
            profile_name=profile_name,
            project_id=row["project_id"],
            project_name=row["project_name"],
            parent_run_id=run_id,
        )
        view = (
            self.intake.start_review(request, plan, self.REVIEW_FIELDS)
            if assessment.impact == ChangeImpact.REVIEW
            else self.intake.start(request)
        )
        return PlanFreshnessStart(assessment=assessment, intake=view)

    def _load(self, run_id: str):
        with self.database.connect() as connection:
            row = connection.execute(
                """SELECT runs.*, projects.name AS project_name FROM runs
                   JOIN projects ON projects.project_id = runs.project_id WHERE run_id = ?""",
                (run_id,),
            ).fetchone()
        if row is None:
            raise NotFoundError(f"Run not found: {run_id}")
        path = Path(row["plan_path"])
        if not path.is_file():
            raise NotFoundError(f"Frozen Plan not found for Run: {run_id}")
        return row, json.loads(path.read_text(encoding="utf-8"))
