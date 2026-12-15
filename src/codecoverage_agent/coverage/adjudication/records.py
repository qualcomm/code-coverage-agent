# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from codecoverage_agent.coverage.engine.evidence import hash_object


def create_record(
    request: dict[str, Any],
    validation: dict[str, Any],
    *,
    model: str,
    prompt_version: str,
) -> dict[str, Any]:
    if not validation.get("valid"):
        raise ValueError("cannot record an invalid decision")
    decision = validation["normalizedDecision"]
    record = {
        "schemaVersion": "wrapper-equivalence-record/1.0",
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "candidateApiNodeId": request["candidateApiNodeId"],
        "comparatorApiNodeId": request["comparatorApiNodeId"],
        "sharedTargetNodeId": request["sharedTargetNodeId"],
        "requestHash": request["requestHash"],
        "evidenceBundleHash": request["evidenceBundleHash"],
        "agentContextHash": request["agentContextHash"],
        "decision": decision["decision"],
        "validatedDecision": decision,
        "modelRevision": model,
        "promptVersion": prompt_version,
    }
    record["recordHash"] = hash_object(record)
    return record


def append_record(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
