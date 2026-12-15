# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone

from codecoverage_agent.database import AgentDatabase, canonical_json
from codecoverage_agent.memory import (
    MemoryKind,
    MemoryObservation,
    MemoryService,
    MemoryView,
    SignalKind,
)


class MemoryViewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database = AgentDatabase(self.temporary.name)
        self.database.initialize()
        self.database.ensure_profile("profile-a")
        self.database.ensure_profile("profile-b")
        self.database.ensure_project("project-1", "Example Project")
        self.memory = MemoryService(self.database)
        self.view = MemoryView(self.database, self.memory)
        self.now = datetime(2026, 8, 19, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def observation(
        self,
        observation_id: str,
        *,
        profile_id: str = "profile-a",
        project_id: str | None = "project-1",
        kind: MemoryKind = MemoryKind.CONFIRMED_PROJECT,
        key: str = "category",
        value=None,
        signal: SignalKind = SignalKind.HARD,
        source_type: str = "plan-confirmation",
        pinned: bool = False,
    ) -> MemoryObservation:
        return MemoryObservation(
            observation_id=observation_id,
            profile_id=profile_id,
            project_id=project_id,
            kind=kind,
            key=key,
            value=value if value is not None else {"definition": "ExampleApi_"},
            signal=signal,
            source_type=source_type,
            source_id="plan-1",
            observed_at=self.now,
            pinned=pinned,
        )

    def add_catalog(self) -> None:
        catalog = {
            "header_candidates": [
                {
                    "candidate_id": "header:src/public_api.h",
                    "label": "ExampleApi_",
                    "source": "header",
                    "evidence_count": 12,
                }
            ]
        }
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO intake_sessions(session_id, profile_id, project_id, run_id, state,
                    revision, questions_json, created_at, updated_at, catalog_json)
                VALUES('session-1', 'profile-a', 'project-1', 'run-1', 'CLARIFYING', 0, '[]', 'now', 'now', ?)
                """,
                (canonical_json(catalog),),
            )

    def test_exposes_project_memory_code_facts_affinity_and_default_sources(self) -> None:
        self.memory.record(
            [
                self.observation("obs-category"),
                self.observation(
                    "obs-affinity",
                    project_id=None,
                    kind=MemoryKind.AFFINITY,
                    key="domain:networking",
                    value={"domainId": "networking"},
                    signal=SignalKind.SOFT,
                    source_type="run-behavior",
                ),
            ]
        )
        self.add_catalog()

        model = self.view.get("profile-a", "project-1", self.now)

        sources = {candidate.source for candidate in model.candidates}
        self.assertIn("project-hard-signal", sources)
        self.assertIn("code-fact", sources)
        self.assertIn("profile-affinity", sources)
        self.assertIn("system-default", sources)
        self.assertEqual("project-hard-signal", model.candidates[0].source)
        category = next(
            item for item in model.observations if item.observation_id == "obs-category"
        )
        self.assertEqual("Project HardSignal", category.source_label)
        self.assertIn("correct", category.actions)
        self.assertIn("pin", category.actions)

    def test_project_affinity_is_ranked_before_profile_affinity(self) -> None:
        self.memory.record(
            [
                self.observation(
                    "obs-user-affinity",
                    project_id=None,
                    kind=MemoryKind.AFFINITY,
                    key="domain:kernel",
                    value={"domainId": "kernel"},
                    signal=SignalKind.SOFT,
                    source_type="run-behavior",
                ),
                self.observation(
                    "obs-project-affinity",
                    kind=MemoryKind.AFFINITY,
                    key="domain:networking",
                    value={"domainId": "networking"},
                    signal=SignalKind.SOFT,
                    source_type="run-behavior",
                ),
            ]
        )

        model = self.view.get("profile-a", "project-1", self.now)
        affinity = [item for item in model.candidates if item.key == "domain"]

        self.assertEqual("project-affinity", affinity[0].source)
        self.assertEqual("networking", affinity[0].value["domainId"])

    def test_conflicting_hard_signals_require_review(self) -> None:
        self.memory.record(
            [
                self.observation("obs-one", value={"definition": "One_"}, source_type="import"),
                self.observation("obs-two", value={"definition": "Two_"}, source_type="import"),
            ]
        )

        model = self.view.get("profile-a", "project-1", self.now)

        self.assertEqual(1, len(model.context.conflicts))
        selected = next(
            item
            for item in model.candidates
            if item.source == "project-hard-signal" and item.key == "category"
        )
        self.assertTrue(selected.review_required)

    def test_view_is_profile_isolated_and_reports_learning_settings(self) -> None:
        self.memory.record(
            [
                self.observation("obs-a"),
                self.observation("obs-b", profile_id="profile-b", value={"definition": "Android_"}),
            ]
        )
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO profile_learning_settings(profile_id, kind, enabled, updated_at)
                VALUES('profile-a', 'affinity', 0, ?)
                """,
                (self.now.isoformat(),),
            )

        model = self.view.get("profile-a", None, self.now)

        self.assertEqual(["obs-a"], [item.observation_id for item in model.observations])
        affinity = next(item for item in model.learning_settings if item.kind == "affinity")
        self.assertFalse(affinity.enabled)
        self.assertNotIn("Android_", json.dumps(model, default=str))


if __name__ == "__main__":
    unittest.main()
