# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from pathlib import Path

import pytest
from pydantic import ValidationError

from codecoverage_agent.plan import AnalysisPlan


def frozen_plan(tmp_path: Path, apis: list[dict] | None = None) -> dict:
    from tests.support import plan_payload

    return plan_payload(
        tmp_path,
        apis
        if apis is not None
        else [
            {
                "nodeId": "api-open",
                "name": "Api_open",
                "qualifiedName": "Api_open",
                "signature": "int Api_open()",
                "filePath": "src/api.cpp",
            }
        ],
    )


def test_plan_reads_the_single_frozen_intake_contract(tmp_path: Path) -> None:
    plan = AnalysisPlan.model_validate(frozen_plan(tmp_path))

    assert plan.schema_version == "plan/2.0"
    assert plan.project_root == tmp_path.resolve()
    assert plan.codegraph_db == (tmp_path / ".codegraph" / "codegraph.db").resolve()
    assert plan.test_paths == ("tests",)
    assert plan.target_labels == ("int Api_open()",)
    assert plan.api_targets[0].node_id == "api-open"
    assert plan.defines == {}
    assert plan.current_build_only is False
    assert plan.max_depth == 12


def test_plan_requires_an_exact_frozen_denominator(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="target.apis must contain"):
        AnalysisPlan.model_validate(frozen_plan(tmp_path, []))


def test_plan_rejects_duplicate_target_nodes(tmp_path: Path) -> None:
    duplicate = {
        "nodeId": "api-open",
        "name": "Api_open",
        "qualifiedName": "Api_open",
        "signature": "int Api_open()",
    }
    with pytest.raises(ValidationError, match="nodeId values must be unique"):
        AnalysisPlan.model_validate(frozen_plan(tmp_path, [duplicate, duplicate]))
