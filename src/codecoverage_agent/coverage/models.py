# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Run read models owned by coverage execution."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class CoverageRunView:
    """Durable status and optional authoritative coverage report for one Run."""

    run_id: str
    project_id: str
    status: str
    plan_path: str
    coverage_path: str | None
    report_hash: str | None
    error: str | None
    created_at: str
    completed_at: str | None
    report: Mapping[str, Any] | None = None
