# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import json
import unittest

from codecoverage_agent.serialization import jsonable
from codecoverage_agent.test_gaps.models import TestGapAnalysisArtifact as GapArtifact


class SerializationTests(unittest.TestCase):
    def test_pydantic_models_use_json_mode_and_aliases(self):
        artifact = GapArtifact(
            schemaVersion="test-gap-analysis/1.0",
            analysisId="gap-1",
            runId="run-1",
            planId="plan-1",
            planHash="a" * 64,
            coverageHash="b" * 64,
            generatedAt="2026-01-01T00:00:00Z",
            model="test-model",
            promptVersion="test-gap-prompt/1.0",
            coverageCredit=False,
            selectedApiNodeIds=("api-1",),
            suggestions=(
                {
                    "apiNodeId": "api-1",
                    "apiLabel": "ExampleApi_close()",
                    "confidence": "low",
                    "uncoveredReason": (
                        {
                            "claim": "No recorded path.",
                            "citations": (
                                {
                                    "refId": "source-1",
                                    "startLine": 1,
                                    "endLine": 1,
                                },
                            ),
                        },
                    ),
                    "targetTestFile": None,
                    "changeStrategy": ("Review the API contract.",),
                    "fixturesAndMocks": (),
                    "setupSteps": (),
                    "assertions": ("Use a documented assertion.",),
                    "candidateGtest": "",
                    "assumptions": (),
                    "risks": (),
                    "missingEvidence": ("Behavior contract missing.",),
                },
            ),
            evidenceManifest=(),
        )

        value = jsonable(artifact)

        self.assertEqual("run-1", value["runId"])
        self.assertEqual("api-1", value["suggestions"][0]["apiNodeId"])
        self.assertEqual("", value["suggestions"][0]["candidateGtest"])
        self.assertNotIn("run_id", value)
        # Regression: the value returned by WebApplication._json must be serializable.
        json.dumps(value)
