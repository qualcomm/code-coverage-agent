# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Domain values owned by structured Profile Memory."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Mapping, Sequence


class MemoryKind(StrEnum):
    CONFIRMED_PROJECT = "confirmed-project"
    AFFINITY = "affinity"
    REPORT_PREFERENCE = "report-preference"
    SUGGESTION_FEEDBACK = "suggestion-feedback"


class SignalKind(StrEnum):
    HARD = "hard"
    SOFT = "soft"


class MemoryOperation(StrEnum):
    CORRECT = "correct"
    RETRACT = "retract"
    PIN = "pin"
    UNPIN = "unpin"
    ENABLE_LEARNING = "enable-learning"
    DISABLE_LEARNING = "disable-learning"


@dataclass(frozen=True)
class MemoryObservation:
    observation_id: str
    profile_id: str
    project_id: str | None
    kind: MemoryKind
    key: str
    value: Mapping[str, Any] | Sequence[Any] | str | int | float | bool | None
    signal: SignalKind
    source_type: str
    source_id: str
    observed_at: datetime
    weight: float = 1.0
    expires_at: datetime | None = None
    pinned: bool = False


@dataclass(frozen=True)
class MemoryCommand:
    operation: MemoryOperation
    profile_id: str
    observation_id: str | None = None
    kind: MemoryKind | None = None
    replacement: MemoryObservation | None = None
    replacement_value: Any = None


@dataclass(frozen=True)
class MemoryConflict:
    kind: str
    key: str
    observation_ids: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class MemoryContext:
    reducer_version: str
    confirmed_project: Mapping[str, Any] = field(default_factory=dict)
    affinity: tuple[Mapping[str, Any], ...] = ()
    report_preference: Mapping[str, Any] = field(default_factory=dict)
    suggestion_feedback: tuple[Mapping[str, Any], ...] = ()
    conflicts: tuple[MemoryConflict, ...] = ()


@dataclass(frozen=True)
class MemoryCandidateView:
    candidate_id: str
    key: str
    value: Any
    source: str
    reason: str
    observation_ids: tuple[str, ...] = ()
    priority: int = 100
    review_required: bool = False


@dataclass(frozen=True)
class MemoryObservationView:
    observation_id: str
    project_id: str | None
    project_name: str | None
    kind: str
    key: str
    value: Any
    signal: str
    weight: float
    source_type: str
    source_id: str
    source_label: str
    reason: str
    observed_at: datetime
    pinned: bool
    actions: tuple[str, ...]


@dataclass(frozen=True)
class MemoryLearningSetting:
    kind: str
    enabled: bool


@dataclass(frozen=True)
class MemoryViewModel:
    project_id: str | None
    context: MemoryContext
    candidates: tuple[MemoryCandidateView, ...]
    observations: tuple[MemoryObservationView, ...]
    learning_settings: tuple[MemoryLearningSetting, ...]
