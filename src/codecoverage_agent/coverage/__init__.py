# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Static coverage analysis behind the frozen ``plan/2.0`` interface."""

from .contracts import AnalysisPlan, ApiTargetSelector, CoverageReport
from .models import CoverageRunView
from .service import CoverageAnalysisService
from .workflow import analyze

__all__ = [
    "AnalysisPlan",
    "ApiTargetSelector",
    "CoverageAnalysisService",
    "CoverageReport",
    "CoverageRunView",
    "analyze",
]
