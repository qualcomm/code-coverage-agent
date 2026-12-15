# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from codecoverage_agent.database import AgentDatabase
from codecoverage_agent.errors import MemoryValidationError
from codecoverage_agent.memory import (
    MemoryCommand,
    MemoryKind,
    MemoryObservation,
    MemoryOperation,
    MemoryService,
    SignalKind,
)


class MemoryServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database = AgentDatabase(self.temporary.name)
        self.database.initialize()
        self.database.ensure_profile("profile-a")
        self.database.ensure_profile("profile-b")
        self.database.ensure_project("project-1")
        self.memory = MemoryService(self.database)
        self.now = datetime(2026, 8, 17, tzinfo=timezone.utc)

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
        weight: float = 1.0,
        observed_at: datetime | None = None,
        source_type: str = "test",
    ) -> MemoryObservation:
        return MemoryObservation(
            observation_id=observation_id,
            profile_id=profile_id,
            project_id=project_id,
            kind=kind,
            key=key,
            value=value if value is not None else {"definition": "ExampleApi_"},
            signal=signal,
            weight=weight,
            source_type=source_type,
            source_id=observation_id,
            observed_at=observed_at or self.now,
        )

    def test_profile_memory_is_isolated(self) -> None:
        self.memory.record(
            [
                self.observation("obs-a"),
                self.observation(
                    "obs-b",
                    profile_id="profile-b",
                    value={"definition": "Android_"},
                ),
            ]
        )
        context_a = self.memory.context("profile-a", "project-1", self.now)
        context_b = self.memory.context("profile-b", "project-1", self.now)
        self.assertEqual("ExampleApi_", context_a.confirmed_project["category"]["definition"])
        self.assertEqual("Android_", context_b.confirmed_project["category"]["definition"])

    def test_coverage_fields_are_rejected(self) -> None:
        with self.assertRaises(MemoryValidationError):
            self.memory.record([self.observation("obs-coverage", value={"coverage": 0.92})])

    def test_soft_signal_decay_is_deterministic(self) -> None:
        self.memory.record(
            [
                self.observation(
                    "obs-affinity",
                    project_id=None,
                    kind=MemoryKind.AFFINITY,
                    key="domain:networking",
                    value={"domainId": "networking"},
                    signal=SignalKind.SOFT,
                    weight=0.8,
                    observed_at=self.now - timedelta(days=90),
                )
            ]
        )
        first = self.memory.context("profile-a", "project-1", self.now)
        second = self.memory.context("profile-a", "project-1", self.now)
        self.assertEqual(first, second)
        self.assertAlmostEqual(0.4, first.affinity[0]["weight"], places=6)

    def test_project_affinity_overrides_user_affinity(self) -> None:
        self.memory.record(
            [
                self.observation(
                    "obs-user",
                    project_id=None,
                    kind=MemoryKind.AFFINITY,
                    key="domain:networking",
                    value={"domainId": "networking"},
                    signal=SignalKind.SOFT,
                    weight=0.9,
                ),
                self.observation(
                    "obs-project",
                    kind=MemoryKind.AFFINITY,
                    key="domain:networking",
                    value={"domainId": "networking"},
                    signal=SignalKind.SOFT,
                    weight=0.4,
                ),
            ]
        )
        context = self.memory.context("profile-a", "project-1", self.now)
        self.assertEqual("project", context.affinity[0]["scope"])
        self.assertEqual(["obs-project"], context.affinity[0]["sources"])

    def test_conflicting_hard_signals_are_visible(self) -> None:
        self.memory.record(
            [
                self.observation("obs-one", value={"definition": "One_"}),
                self.observation("obs-two", value={"definition": "Two_"}),
            ]
        )
        context = self.memory.context("profile-a", "project-1", self.now)
        self.assertEqual(1, len(context.conflicts))
        self.assertEqual("category", context.conflicts[0].key)

    def test_new_explicit_confirmation_supersedes_old_hard_signal(self) -> None:
        self.memory.record(
            [
                self.observation(
                    "obs-old",
                    value={"definition": "Old_"},
                    source_type="plan-confirmation",
                ),
                self.observation(
                    "obs-new",
                    value={"definition": "New_"},
                    observed_at=self.now + timedelta(minutes=1),
                    source_type="plan-confirmation",
                ),
            ]
        )
        context = self.memory.context("profile-a", "project-1", self.now + timedelta(minutes=2))
        self.assertEqual("New_", context.confirmed_project["category"]["definition"])
        self.assertEqual((), context.conflicts)

    def test_disabling_learning_blocks_soft_observations_only(self) -> None:
        self.memory.apply(
            MemoryCommand(
                operation=MemoryOperation.DISABLE_LEARNING,
                profile_id="profile-a",
                kind=MemoryKind.AFFINITY,
            )
        )
        self.memory.record(
            [
                self.observation(
                    "obs-disabled",
                    project_id=None,
                    kind=MemoryKind.AFFINITY,
                    key="domain:kernel",
                    value={"domainId": "kernel"},
                    signal=SignalKind.SOFT,
                ),
                self.observation("obs-hard"),
            ]
        )
        context = self.memory.context("profile-a", "project-1", self.now)
        self.assertEqual((), context.affinity)
        self.assertIn("category", context.confirmed_project)

    def test_retraction_is_immediately_reflected(self) -> None:
        self.memory.record([self.observation("obs-retract")])
        context = self.memory.apply(
            MemoryCommand(
                operation=MemoryOperation.RETRACT,
                profile_id="profile-a",
                observation_id="obs-retract",
            )
        )
        self.assertNotIn("category", context.confirmed_project)

    def test_correction_replaces_the_selected_value(self) -> None:
        self.memory.record([self.observation("obs-before")])
        replacement = self.observation(
            "obs-after",
            value={"definition": "Corrected_"},
            source_type="user-correction",
        )
        context = self.memory.apply(
            MemoryCommand(
                operation=MemoryOperation.CORRECT,
                profile_id="profile-a",
                observation_id="obs-before",
                replacement=replacement,
            )
        )
        self.assertEqual("Corrected_", context.confirmed_project["category"]["definition"])

    def test_simple_replacement_value_creates_a_user_correction(self) -> None:
        self.memory.record([self.observation("obs-simple")])

        context = self.memory.apply(
            MemoryCommand(
                operation=MemoryOperation.CORRECT,
                profile_id="profile-a",
                observation_id="obs-simple",
                replacement_value={"definition": "Simpler_"},
            )
        )

        self.assertEqual("Simpler_", context.confirmed_project["category"]["definition"])
        with self.database.connect() as connection:
            replacement = connection.execute(
                """
                SELECT * FROM memory_observations
                WHERE source_type = 'user-correction' AND source_id = 'obs-simple'
                """
            ).fetchone()
        self.assertIsNotNone(replacement)
        self.assertEqual("hard", replacement["signal"])

    def test_simple_correction_still_rejects_coverage_fields(self) -> None:
        self.memory.record([self.observation("obs-safe")])

        with self.assertRaises(MemoryValidationError):
            self.memory.apply(
                MemoryCommand(
                    operation=MemoryOperation.CORRECT,
                    profile_id="profile-a",
                    observation_id="obs-safe",
                    replacement_value={"coveragePercentage": 95},
                )
            )

    def test_other_profile_cannot_mutate_an_observation(self) -> None:
        self.memory.record([self.observation("obs-private")])

        with self.assertRaises(Exception) as raised:
            self.memory.apply(
                MemoryCommand(
                    operation=MemoryOperation.PIN,
                    profile_id="profile-b",
                    observation_id="obs-private",
                )
            )

        self.assertEqual("NotFoundError", type(raised.exception).__name__)


if __name__ == "__main__":
    unittest.main()
