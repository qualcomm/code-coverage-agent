# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Structured, deterministic Memory shared by Intake and reporting."""

from __future__ import annotations

import json
import math
import uuid
from collections import defaultdict
from datetime import datetime
from typing import Any, Iterable

from ..database import AgentDatabase, canonical_json
from ..errors import MemoryValidationError, NotFoundError
from ..serialization import isoformat, parse_datetime, utc_now
from .models import (
    MemoryCommand,
    MemoryConflict,
    MemoryContext,
    MemoryKind,
    MemoryObservation,
    MemoryOperation,
    SignalKind,
)

REDUCER_VERSION = "profile-reducer/1"
SOFT_SIGNAL_HALF_LIFE_DAYS = 90.0

_FORBIDDEN_FIELD_TOKENS = {
    "adjudication",
    "coverage",
    "coveragestatus",
    "percentage",
    "reporthash",
    "unknownpersist",
    "verdict",
}


def _normalized_token(value: str) -> str:
    return "".join(character for character in value.lower() if character.isalnum())


def _walk_keys(value: Any) -> Iterable[str]:
    if isinstance(value, dict):
        for key, nested in value.items():
            yield str(key)
            yield from _walk_keys(nested)
    elif isinstance(value, (list, tuple)):
        for nested in value:
            yield from _walk_keys(nested)


class MemoryService:
    """Deep module that owns validation, persistence, reduction, and mutation."""

    def __init__(self, database: AgentDatabase):
        self.database = database

    def record(self, observations: Iterable[MemoryObservation]) -> None:
        materialized = tuple(observations)
        for observation in materialized:
            self._validate(observation)
            self.database.ensure_profile(observation.profile_id)
            if observation.project_id:
                self.database.ensure_project(observation.project_id)

        with self.database.transaction(immediate=True) as connection:
            for observation in materialized:
                self._insert_observation(connection, observation)

    def context(
        self,
        profile_id: str,
        project_id: str | None,
        now: datetime | None = None,
    ) -> MemoryContext:
        now = now or utc_now()
        with self.database.connect() as connection:
            if project_id is None:
                rows = connection.execute(
                    """
                    SELECT * FROM memory_observations
                    WHERE profile_id = ? AND project_id IS NULL
                      AND retracted_at IS NULL
                      AND (expires_at IS NULL OR expires_at > ?)
                    ORDER BY pinned DESC, observed_at DESC, observation_id
                    """,
                    (profile_id, isoformat(now)),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM memory_observations
                    WHERE profile_id = ?
                      AND (project_id = ? OR project_id IS NULL)
                      AND retracted_at IS NULL
                      AND (expires_at IS NULL OR expires_at > ?)
                    ORDER BY pinned DESC, observed_at DESC, observation_id
                    """,
                    (profile_id, project_id, isoformat(now)),
                ).fetchall()

        decoded = [self._decode_row(row, now) for row in rows]
        selected, conflicts = self._select_explicit_values(decoded)

        confirmed_project: dict[str, Any] = {}
        report_preference: dict[str, Any] = {}
        suggestion_feedback: list[dict[str, Any]] = []

        for item in selected:
            if item["kind"] == MemoryKind.CONFIRMED_PROJECT and item["project_id"] == project_id:
                confirmed_project[item["key"]] = item["value"]
            elif item["kind"] == MemoryKind.REPORT_PREFERENCE:
                report_preference[item["key"]] = item["value"]
            elif item["kind"] == MemoryKind.SUGGESTION_FEEDBACK:
                suggestion_feedback.append(
                    {
                        "key": item["key"],
                        "value": item["value"],
                        "source": item["observation_id"],
                    }
                )

        affinity = self._reduce_affinity(decoded, project_id)
        return MemoryContext(
            reducer_version=REDUCER_VERSION,
            confirmed_project=confirmed_project,
            affinity=tuple(affinity),
            report_preference=report_preference,
            suggestion_feedback=tuple(suggestion_feedback),
            conflicts=tuple(conflicts),
        )

    def apply(self, command: MemoryCommand) -> MemoryContext:
        self.database.ensure_profile(command.profile_id)
        if command.operation == MemoryOperation.CORRECT:
            if not command.observation_id or (
                command.replacement is None and command.replacement_value is None
            ):
                raise MemoryValidationError(
                    "observation_id and replacement value are required for correction"
                )
            if command.replacement is not None:
                if command.replacement.profile_id != command.profile_id:
                    raise MemoryValidationError("replacement must belong to the same Profile")
                self._validate(command.replacement)
                if command.replacement.project_id:
                    self.database.ensure_project(command.replacement.project_id)
            with self.database.transaction(immediate=True) as connection:
                row = connection.execute(
                    """
                    SELECT * FROM memory_observations
                    WHERE observation_id = ? AND profile_id = ?
                    """,
                    (command.observation_id, command.profile_id),
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"Memory observation not found: {command.observation_id}")
                replacement = command.replacement or MemoryObservation(
                    observation_id=f"obs-{uuid.uuid4().hex}",
                    profile_id=command.profile_id,
                    project_id=row["project_id"],
                    kind=MemoryKind(row["kind"]),
                    key=row["key"],
                    value=command.replacement_value,
                    signal=SignalKind.HARD,
                    source_type="user-correction",
                    source_id=command.observation_id,
                    observed_at=utc_now(),
                    pinned=bool(row["pinned"]),
                )
                self._validate(replacement)
                connection.execute(
                    "UPDATE memory_observations SET retracted_at = ? WHERE observation_id = ?",
                    (isoformat(utc_now()), command.observation_id),
                )
                self._insert_observation(connection, replacement)
            return self.context(command.profile_id, replacement.project_id)

        with self.database.transaction(immediate=True) as connection:
            if command.operation in {
                MemoryOperation.RETRACT,
                MemoryOperation.PIN,
                MemoryOperation.UNPIN,
            }:
                if not command.observation_id:
                    raise MemoryValidationError("observation_id is required")
                row = connection.execute(
                    """
                    SELECT project_id FROM memory_observations
                    WHERE observation_id = ? AND profile_id = ?
                    """,
                    (command.observation_id, command.profile_id),
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"Memory observation not found: {command.observation_id}")
                if command.operation == MemoryOperation.RETRACT:
                    connection.execute(
                        "UPDATE memory_observations SET retracted_at = ? WHERE observation_id = ?",
                        (isoformat(utc_now()), command.observation_id),
                    )
                else:
                    connection.execute(
                        "UPDATE memory_observations SET pinned = ? WHERE observation_id = ?",
                        (int(command.operation == MemoryOperation.PIN), command.observation_id),
                    )
                project_id = row["project_id"]
            else:
                if command.kind is None:
                    raise MemoryValidationError("kind is required for learning settings")
                enabled = command.operation == MemoryOperation.ENABLE_LEARNING
                connection.execute(
                    """
                    INSERT INTO profile_learning_settings(profile_id, kind, enabled, updated_at)
                    VALUES(?, ?, ?, ?)
                    ON CONFLICT(profile_id, kind) DO UPDATE SET
                        enabled = excluded.enabled,
                        updated_at = excluded.updated_at
                    """,
                    (command.profile_id, str(command.kind), int(enabled), isoformat(utc_now())),
                )
                project_id = None
        return self.context(command.profile_id, project_id)

    def _insert_observation(self, connection: Any, observation: MemoryObservation) -> None:
        if observation.signal == SignalKind.SOFT and not self._learning_enabled(
            connection, observation.profile_id, observation.kind
        ):
            return
        if observation.signal == SignalKind.HARD and observation.source_type in {
            "explicit-feedback",
            "explicit-preference",
            "plan-confirmation",
            "user-correction",
        }:
            connection.execute(
                """
                UPDATE memory_observations SET retracted_at = ?
                WHERE profile_id = ?
                  AND ((project_id = ?) OR (project_id IS NULL AND ? IS NULL))
                  AND kind = ? AND key = ? AND signal = 'hard'
                  AND retracted_at IS NULL AND observation_id <> ?
                """,
                (
                    isoformat(observation.observed_at),
                    observation.profile_id,
                    observation.project_id,
                    observation.project_id,
                    str(observation.kind),
                    observation.key,
                    observation.observation_id,
                ),
            )
        connection.execute(
            """
            INSERT INTO memory_observations(
                observation_id, profile_id, project_id, kind, key,
                value_json, signal, weight, source_type, source_id,
                observed_at, expires_at, pinned, retracted_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            ON CONFLICT(observation_id) DO NOTHING
            """,
            (
                observation.observation_id,
                observation.profile_id,
                observation.project_id,
                str(observation.kind),
                observation.key,
                canonical_json(observation.value),
                str(observation.signal),
                observation.weight,
                observation.source_type,
                observation.source_id,
                isoformat(observation.observed_at),
                isoformat(observation.expires_at),
                int(observation.pinned),
            ),
        )

    def _validate(self, observation: MemoryObservation) -> None:
        if not observation.observation_id or not observation.profile_id:
            raise MemoryValidationError("observation_id and profile_id are required")
        if not observation.key.strip():
            raise MemoryValidationError("Memory key cannot be empty")
        if not 0.0 <= observation.weight <= 1.0:
            raise MemoryValidationError("Memory weight must be between 0 and 1")
        candidate_keys = [observation.key, *_walk_keys(observation.value)]
        forbidden = {
            key
            for key in candidate_keys
            if any(token in _normalized_token(key) for token in _FORBIDDEN_FIELD_TOKENS)
        }
        if forbidden:
            raise MemoryValidationError(
                "Coverage and adjudication fields cannot be stored in user Memory: "
                + ", ".join(sorted(forbidden))
            )

    @staticmethod
    def _learning_enabled(connection: Any, profile_id: str, kind: MemoryKind) -> bool:
        row = connection.execute(
            """
            SELECT enabled FROM profile_learning_settings
            WHERE profile_id = ? AND kind = ?
            """,
            (profile_id, str(kind)),
        ).fetchone()
        return row is None or bool(row["enabled"])

    @staticmethod
    def _decode_row(row: Any, now: datetime) -> dict[str, Any]:
        observed_at = parse_datetime(row["observed_at"])
        signal = SignalKind(row["signal"])
        weight = float(row["weight"])
        if signal == SignalKind.SOFT and not bool(row["pinned"]):
            age_days = max(0.0, (now - observed_at).total_seconds() / 86400.0)
            weight *= math.pow(0.5, age_days / SOFT_SIGNAL_HALF_LIFE_DAYS)
        return {
            "observation_id": row["observation_id"],
            "project_id": row["project_id"],
            "kind": MemoryKind(row["kind"]),
            "key": row["key"],
            "value": json.loads(row["value_json"]),
            "signal": signal,
            "weight": weight,
            "observed_at": observed_at,
            "pinned": bool(row["pinned"]),
        }

    @staticmethod
    def _select_explicit_values(
        decoded: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[MemoryConflict]]:
        groups: dict[tuple[MemoryKind, str, str | None], list[dict[str, Any]]] = defaultdict(list)
        for item in decoded:
            if item["kind"] != MemoryKind.AFFINITY:
                groups[(item["kind"], item["key"], item["project_id"])].append(item)

        selected: list[dict[str, Any]] = []
        conflicts: list[MemoryConflict] = []
        for (kind, key, _project_id), items in groups.items():
            ordered = sorted(
                items,
                key=lambda item: (item["pinned"], item["observed_at"], item["observation_id"]),
                reverse=True,
            )
            selected.append(ordered[0])
            hard_items = [item for item in ordered if item["signal"] == SignalKind.HARD]
            distinct_values = {canonical_json(item["value"]) for item in hard_items}
            if len(distinct_values) > 1:
                conflicts.append(
                    MemoryConflict(
                        kind=str(kind),
                        key=key,
                        observation_ids=tuple(item["observation_id"] for item in hard_items),
                        reason="multiple active HardSignal values",
                    )
                )
        return selected, conflicts

    @staticmethod
    def _reduce_affinity(
        decoded: list[dict[str, Any]], project_id: str | None
    ) -> list[dict[str, Any]]:
        by_domain: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(
            lambda: {"project": [], "user": []}
        )
        for item in decoded:
            if item["kind"] != MemoryKind.AFFINITY:
                continue
            value = item["value"]
            domain_id = value.get("domainId") if isinstance(value, dict) else None
            domain_id = domain_id or item["key"].removeprefix("domain:")
            scope = "project" if item["project_id"] == project_id and project_id else "user"
            by_domain[domain_id][scope].append(item)

        reduced: list[dict[str, Any]] = []
        for domain_id, scopes in by_domain.items():
            active = scopes["project"] or scopes["user"]
            if not active:
                continue
            reduced.append(
                {
                    "domainId": domain_id,
                    "weight": round(min(1.0, sum(item["weight"] for item in active)), 6),
                    "scope": "project" if scopes["project"] else "user",
                    "sources": [item["observation_id"] for item in active],
                }
            )
        return sorted(reduced, key=lambda item: (-item["weight"], item["domainId"]))
