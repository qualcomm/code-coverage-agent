# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Verify live QGENIE catalog selection and conversation using synthetic repository data."""

from __future__ import annotations

import argparse
import json
import os
import sys

from codecoverage_agent.intake import (
    ClarificationContext,
    ClarificationInput,
    ConversationAgent,
)
from codecoverage_agent.memory import MemoryContext
from codecoverage_agent.security import redact_log_text


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model", action="append", required=True, help="Full catalog ID; repeatable"
    )
    parser.add_argument(
        "--model-service-url",
        default=os.getenv("COVERAGE_AGENT_MODEL_SERVICE_URL"),
        help="Base URL of the model service; defaults to COVERAGE_AGENT_MODEL_SERVICE_URL",
    )
    parser.add_argument("--ca-bundle", default=os.getenv("COVERAGE_AGENT_QGENIE_CA_BUNDLE"))
    parser.add_argument("--api-key-stdin", action="store_true", help="Read the key from stdin")
    arguments = parser.parse_args()
    if not arguments.model_service_url:
        parser.error("Set --model-service-url or COVERAGE_AGENT_MODEL_SERVICE_URL")
    key = (
        sys.stdin.readline().strip() if arguments.api_key_stdin else os.getenv("QGENIE_API_KEY", "")
    )
    if not key:
        parser.error("Set QGENIE_API_KEY or supply the key through stdin")
    context = ClarificationContext(
        repository_catalog={
            "symbol_count": 2,
            "languages": ["C"],
            "header_candidates": [
                {
                    "candidate_id": f"header:include/{name}.h",
                    "label": f"include/{name}.h",
                    "path": f"include/{name}.h",
                    "source": "header",
                    "evidence_count": 1,
                    "api_node_ids": [f"example-{name}"],
                }
                for name in ("client", "server")
            ],
        },
        memory_context=MemoryContext(reducer_version="live-verification"),
        path_config={"product_paths": ["include", "src"], "test_paths": ["tests"]},
    )
    agent = ConversationAgent(base_url=arguments.model_service_url, ca_bundle=arguments.ca_bundle)
    results = []
    try:
        available = {item.model_id for item in agent.available_models(key)}
        for model in arguments.model:
            try:
                if model not in available:
                    raise ValueError("Model is absent from the live catalog")
                agent.connect("live-verification", key, model=model)
                proposal = agent.turn(
                    "live-verification", context, ClarificationInput(text="Clarify my API scope")
                )
                if proposal.mode != "model":
                    raise ValueError("The conversation did not use the selected model")
                results.append({"model": model, "status": "ok"})
            except Exception as error:
                results.append(
                    {
                        "model": model,
                        "status": "failed",
                        "error": redact_log_text(error).replace(key, "[REDACTED]"),
                    }
                )
    finally:
        agent.close()
    print(json.dumps({"results": results}), flush=True)
    return int(any(item["status"] != "ok" for item in results))


if __name__ == "__main__":
    raise SystemExit(main())
