# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Read-only, explainable Web view over structured Profile Memory."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from ..database import AgentDatabase, canonical_json
from ..serialization import isoformat, parse_datetime, utc_now
from .models import (
    MemoryCandidateView,
    MemoryContext,
    MemoryKind,
    MemoryLearningSetting,
    MemoryObservationView,
    MemoryViewModel,
)
from .service import MemoryService


class MemoryView:
    """Turns observations and code facts into one explainable read model."""

    def __init__(self, database: AgentDatabase, memory: MemoryService):
        self.database = database
        self.memory = memory

    def get(
        self,
        profile_id: str,
        project_id: str | None = None,
        now: datetime | None = None,
    ) -> MemoryViewModel:
        now = now or utc_now()
        context = self.memory.context(profile_id, project_id, now)
        rows, catalog, settings = self._load(profile_id, project_id, now)
        observations = tuple(self._observation_view(row) for row in rows)
        candidates = self._candidates(context, rows, catalog, project_id)
        learning_settings = tuple(
            MemoryLearningSetting(kind=str(kind), enabled=settings.get(str(kind), True))
            for kind in MemoryKind
        )
        return MemoryViewModel(
            project_id=project_id,
            context=context,
            candidates=candidates,
            observations=observations,
            learning_settings=learning_settings,
        )

    def _load(
        self,
        profile_id: str,
        project_id: str | None,
        now: datetime,
    ) -> tuple[list[Any], dict[str, Any], dict[str, bool]]:
        with self.database.connect() as connection:
            if project_id is None:
                rows = connection.execute(
                    """
                    SELECT observation.*, project.name AS project_name
                    FROM memory_observations AS observation
                    LEFT JOIN projects AS project
                      ON project.project_id = observation.project_id
                    WHERE observation.profile_id = ?
                      AND observation.retracted_at IS NULL
                      AND (observation.expires_at IS NULL OR observation.expires_at > ?)
                    ORDER BY observation.pinned DESC,
                             observation.observed_at DESC,
                             observation.observation_id
                    """,
                    (profile_id, isoformat(now)),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT observation.*, project.name AS project_name
                    FROM memory_observations AS observation
                    LEFT JOIN projects AS project
                      ON project.project_id = observation.project_id
                    WHERE observation.profile_id = ?
                      AND (observation.project_id = ? OR observation.project_id IS NULL)
                      AND observation.retracted_at IS NULL
                      AND (observation.expires_at IS NULL OR observation.expires_at > ?)
                    ORDER BY observation.pinned DESC,
                             observation.observed_at DESC,
                             observation.observation_id
                    """,
                    (profile_id, project_id, isoformat(now)),
                ).fetchall()
            catalog_row = (
                connection.execute(
                    """
                    SELECT catalog_json FROM intake_sessions
                    WHERE project_id = ? AND profile_id = ? AND catalog_json IS NOT NULL
                    ORDER BY updated_at DESC, session_id DESC LIMIT 1
                    """,
                    (project_id, profile_id),
                ).fetchone()
                if project_id
                else None
            )
            setting_rows = connection.execute(
                """
                SELECT kind, enabled FROM profile_learning_settings
                WHERE profile_id = ?
                """,
                (profile_id,),
            ).fetchall()
        catalog = (
            json.loads(catalog_row["catalog_json"])
            if catalog_row and catalog_row["catalog_json"]
            else {}
        )
        settings = {row["kind"]: bool(row["enabled"]) for row in setting_rows}
        return list(rows), catalog, settings

    def _candidates(
        self,
        context: MemoryContext,
        rows: list[Any],
        catalog: dict[str, Any],
        project_id: str | None,
    ) -> tuple[MemoryCandidateView, ...]:
        candidates: list[MemoryCandidateView] = []
        conflict_ids = {
            observation_id
            for conflict in context.conflicts
            for observation_id in conflict.observation_ids
        }

        for key, value in context.confirmed_project.items():
            source_rows = [
                row
                for row in rows
                if row["project_id"] == project_id
                and row["kind"] == str(MemoryKind.CONFIRMED_PROJECT)
                and row["key"] == key
                and canonical_json(json.loads(row["value_json"])) == canonical_json(value)
            ]
            observation_ids = tuple(row["observation_id"] for row in source_rows)
            candidates.append(
                MemoryCandidateView(
                    candidate_id=(
                        f"memory:{observation_ids[0]}"
                        if observation_ids
                        else f"memory:{project_id}:{key}"
                    ),
                    key=key,
                    value=value,
                    source="project-hard-signal",
                    reason="Previously confirmed by this Profile for this Project.",
                    observation_ids=observation_ids,
                    priority=10,
                    review_required=bool(conflict_ids.intersection(observation_ids)),
                )
            )

        for item in catalog.get("header_candidates", ()):
            if item.get("source") != "header":
                continue
            label = str(item.get("label", "")).strip()
            if not label:
                continue
            evidence_count = int(item.get("evidence_count", 0))
            candidates.append(
                MemoryCandidateView(
                    candidate_id=str(item.get("candidate_id") or f"codegraph:header:{label}"),
                    key="headers",
                    value=[label],
                    source="code-fact",
                    reason=f"CodeGraph found {evidence_count} matching symbols.",
                    priority=20,
                )
            )

        for item in context.affinity:
            sources = tuple(str(value) for value in item.get("sources", ()))
            scope = str(item.get("scope", "user"))
            candidates.append(
                MemoryCandidateView(
                    candidate_id=f"affinity:{scope}:{item.get('domainId', '')}",
                    key="domain",
                    value={
                        "domainId": item.get("domainId"),
                        "weight": item.get("weight"),
                    },
                    source=("project-affinity" if scope == "project" else "profile-affinity"),
                    reason=(
                        "Repeated activity in this Project suggests this domain."
                        if scope == "project"
                        else "This Profile frequently works in this domain across Projects."
                    ),
                    observation_ids=sources,
                    priority=30 if scope == "project" else 40,
                    review_required=bool(conflict_ids.intersection(sources)),
                )
            )

        if "scope" not in context.confirmed_project:
            candidates.append(
                MemoryCandidateView(
                    candidate_id="default:scope:subsystem",
                    key="scope",
                    value={"type": "subsystem", "value": "", "apiList": None},
                    source="system-default",
                    reason="No confirmed scope exists; subsystem is the conservative default.",
                    priority=90,
                )
            )

        return tuple(
            sorted(
                candidates,
                key=lambda item: (item.priority, item.key, item.candidate_id),
            )
        )

    @staticmethod
    def _observation_view(row: Any) -> MemoryObservationView:
        source_label, reason = MemoryView._source_explanation(row)
        actions = ["retract", "pin" if not bool(row["pinned"]) else "unpin"]
        if row["kind"] in {
            str(MemoryKind.CONFIRMED_PROJECT),
            str(MemoryKind.REPORT_PREFERENCE),
        }:
            actions.insert(0, "correct")
        return MemoryObservationView(
            observation_id=row["observation_id"],
            project_id=row["project_id"],
            project_name=row["project_name"],
            kind=row["kind"],
            key=row["key"],
            value=json.loads(row["value_json"]),
            signal=row["signal"],
            weight=float(row["weight"]),
            source_type=row["source_type"],
            source_id=row["source_id"],
            source_label=source_label,
            reason=reason,
            observed_at=parse_datetime(row["observed_at"]),
            pinned=bool(row["pinned"]),
            actions=tuple(actions),
        )

    @staticmethod
    def _source_explanation(row: Any) -> tuple[str, str]:
        if row["source_type"] == "plan-confirmation":
            return (
                "Project HardSignal",
                f"Confirmed in frozen Plan {row['source_id']}.",
            )
        if row["source_type"] == "user-correction":
            return (
                "User correction",
                f"Explicitly corrected from observation {row['source_id']}.",
            )
        if row["kind"] == str(MemoryKind.AFFINITY):
            scope = "Project" if row["project_id"] else "Profile"
            return (
                f"{scope} affinity",
                "Learned from repeated structured activity; it remains a candidate only.",
            )
        if row["signal"] == "hard":
            return (
                "Explicit preference",
                f"Stored from {row['source_type']} ({row['source_id']}).",
            )
        return (
            "Learned preference",
            f"Soft signal from {row['source_type']} ({row['source_id']}).",
        )
