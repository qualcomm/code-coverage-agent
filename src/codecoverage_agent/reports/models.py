# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Report handoff values shared by the Web application and the report generator."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class ReportStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True)
class ReportView:
    report_id: str
    status: ReportStatus
    format: str
    artifact_path: str | None
    error: str | None
    run_id: str
    saved_to_profile: bool = False


@dataclass(frozen=True)
class ReportTask:
    report_id: str
    run_id: str
    plan_path: str
    artifact_path: str
