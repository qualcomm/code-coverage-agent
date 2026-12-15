# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import json
import os
import re
import ssl
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Lock
from typing import Any, Protocol

import httpx

from codecoverage_agent.coverage.engine.evidence import hash_object
from codecoverage_agent.plan import AgentOptions

from .evidence_tools import EvidenceToolbox, expand_evidence_bundle
from .records import append_record, create_record
from .task_store import AdjudicationTaskStore, TaskRecord
from .validator import (
    VALIDATOR_VERSION,
    bind_decision,
    build_agent_request,
    validate_decision,
)

PROMPT_VERSION = "wrapper-equivalence-prompt/1.5"
RESEARCH_POLICY_VERSION = "wrapper-evidence-tools/2.0"

_UNSUPPORTED_RESPONSES_SCHEMA_KEYWORDS = {
    "uniqueItems",
    "minItems",
    "maxItems",
    "contains",
    "minContains",
    "maxContains",
    "minLength",
    "maxLength",
    "pattern",
    "format",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minProperties",
    "maxProperties",
    "patternProperties",
    "propertyNames",
    "unevaluatedProperties",
    "unevaluatedItems",
    "if",
    "then",
    "else",
    "not",
}


class _RequestRateLimiter:
    """Space model request starts globally while allowing bounded in-flight work."""

    def __init__(self, interval_ms: int) -> None:
        self._interval_seconds = interval_ms / 1000
        self._next_start_at = 0.0
        self._lock = Lock()

    def wait_for_turn(self) -> None:
        with self._lock:
            now = time.monotonic()
            scheduled = max(now, self._next_start_at)
            self._next_start_at = scheduled + self._interval_seconds
        delay = scheduled - now
        if delay > 0:
            time.sleep(delay)


class _ToolBudget:
    """Thread-safe run-wide budget for on-demand evidence tool calls."""

    def __init__(self, max_candidates: int, max_calls: int) -> None:
        self.max_candidates = max_candidates
        self.max_calls = max_calls
        self._candidate_keys: set[str] = set()
        self._call_count = 0
        self._lock = Lock()

    def can_offer_tools(self, candidate_key: str) -> bool:
        with self._lock:
            candidate_available = (
                candidate_key in self._candidate_keys
                or len(self._candidate_keys) < self.max_candidates
            )
            return candidate_available and self._call_count < self.max_calls

    def consume(self, candidate_key: str) -> bool:
        with self._lock:
            if candidate_key not in self._candidate_keys:
                if len(self._candidate_keys) >= self.max_candidates:
                    return False
                self._candidate_keys.add(candidate_key)
            if self._call_count >= self.max_calls:
                return False
            self._call_count += 1
            return True


class ReadableText(Protocol):
    def read_text(self, encoding: str = "utf-8") -> str: ...


def load_prompt(path: ReadableText) -> str:
    markdown = path.read_text(encoding="utf-8")
    version = re.search(r"Version:\s*`([^`]+)`", markdown)
    message = re.search(r"## System message\s*\n([\s\S]*?)\n## User message", markdown)
    if not version or version.group(1) != PROMPT_VERSION or not message:
        raise ValueError(f"Prompt must contain {PROMPT_VERSION} and a System message section")
    return message.group(1).strip()


def _semantic_schema() -> dict[str, Any]:
    citation = {
        "type": "object",
        "additionalProperties": False,
        "required": ["refId", "startLine", "endLine"],
        "properties": {
            "refId": {"type": "string"},
            "startLine": {"type": "integer", "minimum": 1},
            "endLine": {"type": "integer", "minimum": 1},
        },
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["decision", "witness", "evidenceRefs", "missingEvidence"],
        "properties": {
            "decision": {
                "type": "string",
                "enum": ["equivalent", "not_equivalent", "insufficient_evidence"],
            },
            "witness": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["category", "claim", "citations"],
                    "properties": {
                        "category": {
                            "type": "string",
                            "enum": [
                                "target_call",
                                "parameter_mapping",
                                "constant",
                                "return_behavior",
                                "side_effect",
                                "build_condition",
                                "observable_difference",
                            ],
                        },
                        "claim": {"type": "string"},
                        "citations": {"type": "array", "items": citation},
                    },
                },
            },
            "evidenceRefs": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
            "missingEvidence": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["category", "reason"],
                    "properties": {
                        "category": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                },
            },
        },
    }


def _prepare_responses_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return the strict-schema subset supported by the Responses endpoint."""
    prepared = json.loads(json.dumps(schema))

    def sanitize(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                sanitize(item)
            return
        if not isinstance(value, dict):
            return
        if "const" in value:
            value["enum"] = [value.pop("const")]
        for key in list(value):
            if key in _UNSUPPORTED_RESPONSES_SCHEMA_KEYWORDS:
                del value[key]
            else:
                sanitize(value[key])

    sanitize(prepared)
    return prepared


def _http_error_detail(error: httpx.HTTPStatusError) -> str:
    response = error.response
    try:
        payload = response.json()
        if isinstance(payload, dict):
            api_error = payload.get("error")
            if isinstance(api_error, dict) and api_error.get("message"):
                return str(api_error["message"])
            return json.dumps(payload, ensure_ascii=False)
    except (ValueError, json.JSONDecodeError):
        pass
    return response.text.strip() or str(error)


def _extract_output(response: dict[str, Any]) -> str:
    if isinstance(response.get("output_text"), str):
        return response["output_text"]
    for item in response.get("output", []):
        for content in item.get("content", []):
            if isinstance(content.get("text"), str):
                return content["text"]
    raise ValueError("Responses API returned no output text")


def _model_client(options: AgentOptions) -> httpx.Client:
    """Trust the deployment's private CA on top of the system roots, as Intake does."""
    ca_bundle = os.getenv("COVERAGE_AGENT_QGENIE_CA_BUNDLE")
    if not ca_bundle:
        return httpx.Client(timeout=options.timeout_seconds)
    context = ssl.create_default_context()
    try:
        context.load_verify_locations(cafile=ca_bundle)
    except (OSError, ssl.SSLError) as error:
        raise ValueError(
            f"COVERAGE_AGENT_QGENIE_CA_BUNDLE ({ca_bundle}) cannot be read as a PEM certificate file"
        ) from error
    return httpx.Client(timeout=options.timeout_seconds, verify=context)


def _post_responses(
    body: dict[str, Any],
    options: AgentOptions,
    api_key: str,
    *,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    endpoint = f"{options.base_url.rstrip('/')}/responses"
    if client is not None:
        response = client.post(
            endpoint,
            headers={"Authorization": f"Bearer {api_key}"},
            json=body,
        )
        response.raise_for_status()
        return response.json()
    with _model_client(options) as transient_client:
        response = transient_client.post(
            endpoint,
            headers={"Authorization": f"Bearer {api_key}"},
            json=body,
        )
        response.raise_for_status()
        return response.json()


def _prompt_cache_fields(options: AgentOptions) -> dict[str, str]:
    return {"prompt_cache_key": options.prompt_cache_key} if options.prompt_cache_key else {}


def _call_model(
    request: dict[str, Any],
    options: AgentOptions,
    instructions: str,
    api_key: str,
    *,
    repairs: list[dict[str, Any]] | None = None,
    client: httpx.Client | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    # The instructions stay the same on every call, and the repair turns come
    # after the request, so the provider can reuse the cached prompt prefix.
    body = {
        "model": options.model,
        "instructions": instructions,
        "input": [
            {"role": "user", "content": json.dumps(request, ensure_ascii=False)},
            *(repairs or []),
        ],
        "store": False,
        "tools": [],
        "max_output_tokens": options.max_output_tokens,
        "text": {
            "format": {
                "type": "json_schema",
                "name": "wrapper_equivalence_decision",
                "strict": True,
                "schema": _prepare_responses_schema(_semantic_schema()),
            }
        },
        **_prompt_cache_fields(options),
    }
    payload = (
        _post_responses(body, options, api_key, client=client)
        if client is not None
        else _post_responses(body, options, api_key)
    )
    return json.loads(_extract_output(payload)), {
        "responseId": payload.get("id"),
        "usage": payload.get("usage"),
    }


def _call_model_with_tools(
    bundle: dict[str, Any],
    request: dict[str, Any],
    options: AgentOptions,
    instructions: str,
    api_key: str,
    toolbox: EvidenceToolbox,
    tool_budget: _ToolBudget,
    rate_limiter: _RequestRateLimiter | None,
    *,
    client: httpx.Client,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Run one adjudicator conversation that may gather evidence before deciding."""
    candidate_key = "|".join(
        str(request[key])
        for key in (
            "candidateApiNodeId",
            "comparatorApiNodeId",
            "sharedTargetNodeId",
        )
    )
    conversation: list[dict[str, Any]] = [
        {"role": "user", "content": json.dumps(request, ensure_ascii=False)}
    ]
    tool_records: list[dict[str, Any]] = []
    response_ids: list[str] = []
    usages: list[dict[str, Any]] = []
    tool_rounds = 0

    while True:
        tools_available = (
            options.tool_calling_enabled
            and tool_rounds < options.max_tool_rounds
            and len(tool_records) < options.max_tool_calls
            and tool_budget.can_offer_tools(candidate_key)
        )
        body: dict[str, Any] = {
            "model": options.model,
            "instructions": instructions,
            "input": conversation,
            "store": False,
            "tools": toolbox.definitions if tools_available else [],
            "max_output_tokens": options.max_output_tokens,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "wrapper_equivalence_decision",
                    "strict": True,
                    "schema": _prepare_responses_schema(_semantic_schema()),
                }
            },
            **_prompt_cache_fields(options),
        }
        if tools_available:
            body["tool_choice"] = "auto"

        rate_attempt = 0
        while True:
            try:
                if rate_limiter:
                    rate_limiter.wait_for_turn()
                payload = _post_responses(body, options, api_key, client=client)
                break
            except httpx.HTTPStatusError as error:
                if (
                    error.response.status_code != 429
                    or rate_attempt >= options.max_rate_limit_retries
                ):
                    raise
                time.sleep(min(30, 3 * (2**rate_attempt)))
                rate_attempt += 1

        if payload.get("id"):
            response_ids.append(str(payload["id"]))
        if isinstance(payload.get("usage"), dict):
            usages.append(payload["usage"])
        output = payload.get("output") or []
        function_calls = [item for item in output if item.get("type") == "function_call"]
        if not function_calls:
            resolved_bundle = (
                expand_evidence_bundle(bundle, tool_records) if tool_records else bundle
            )
            return (
                json.loads(_extract_output(payload)),
                {
                    "responseIds": response_ids,
                    "usage": usages,
                    "toolCallCount": len(tool_records),
                    "toolRounds": tool_rounds,
                    "toolCalls": tool_records,
                },
                resolved_bundle,
            )

        conversation.extend(output)
        tool_outputs: list[dict[str, Any]] = []
        for call in function_calls:
            if len(tool_records) >= options.max_tool_calls:
                result = {"ok": False, "error": "bundle_tool_budget_exhausted"}
            elif not tool_budget.consume(candidate_key):
                result = {"ok": False, "error": "run_tool_budget_exhausted"}
            else:
                try:
                    arguments = json.loads(call.get("arguments") or "{}")
                    if not isinstance(arguments, dict):
                        raise ValueError("tool arguments must be an object")
                    result = toolbox.execute(str(call.get("name", "")), arguments)
                except (ValueError, json.JSONDecodeError) as error:
                    arguments = {}
                    result = {"ok": False, "error": str(error)}
                tool_records.append(
                    {
                        "callId": call.get("call_id"),
                        "name": call.get("name"),
                        "arguments": arguments,
                        "result": result,
                    }
                )
            tool_outputs.append(
                {
                    "type": "function_call_output",
                    "call_id": call.get("call_id"),
                    "output": json.dumps(result, ensure_ascii=False),
                }
            )
        conversation.extend(tool_outputs)
        tool_rounds += 1


def _research_with_tools(
    request: dict[str, Any],
    missing_evidence: list[dict[str, Any]],
    options: AgentOptions,
    api_key: str,
    toolbox: EvidenceToolbox,
    *,
    max_calls: int | None = None,
    client: httpx.Client | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if client is None:
        with _model_client(options) as managed_client:
            return _research_with_tools(
                request,
                missing_evidence,
                options,
                api_key,
                toolbox,
                max_calls=max_calls,
                client=managed_client,
            )
    call_limit = min(options.max_tool_calls, max_calls or options.max_tool_calls)
    instructions = (
        "You are a bounded evidence-research agent. The initial semantic judge returned "
        "insufficient_evidence. Use only the provided read-only tools to obtain facts that "
        "directly address missingEvidence. Prefer exact node IDs already present in the "
        "request. Do not decide coverage or wrapper equivalence. Stop when the missing facts "
        "are found or the available tools cannot provide them."
    )
    conversation: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": json.dumps(
                {
                    "request": request,
                    "missingEvidence": missing_evidence,
                    "limits": {
                        "maxToolRounds": options.max_tool_rounds,
                        "maxToolCalls": call_limit,
                    },
                },
                ensure_ascii=False,
            ),
        }
    ]
    records: list[dict[str, Any]] = []
    response_ids: list[str] = []
    for _round in range(options.max_tool_rounds):
        body = {
            "model": options.model,
            "instructions": instructions,
            "input": conversation,
            "store": False,
            "tools": toolbox.definitions,
            "tool_choice": "auto",
            "max_output_tokens": min(options.max_output_tokens, 2500),
            **_prompt_cache_fields(options),
        }
        payload = (
            _post_responses(body, options, api_key, client=client)
            if client is not None
            else _post_responses(body, options, api_key)
        )
        if payload.get("id"):
            response_ids.append(str(payload["id"]))
        output = payload.get("output") or []
        function_calls = [item for item in output if item.get("type") == "function_call"]
        if not function_calls:
            break
        conversation.extend(output)
        tool_outputs: list[dict[str, Any]] = []
        for call in function_calls:
            if len(records) >= call_limit:
                break
            try:
                arguments = json.loads(call.get("arguments") or "{}")
                if not isinstance(arguments, dict):
                    raise ValueError("tool arguments must be an object")
                result = toolbox.execute(str(call.get("name", "")), arguments)
            except (ValueError, json.JSONDecodeError) as error:
                arguments = {}
                result = {"ok": False, "error": str(error)}
            records.append(
                {
                    "callId": call.get("call_id"),
                    "name": call.get("name"),
                    "arguments": arguments,
                    "result": result,
                }
            )
            tool_outputs.append(
                {
                    "type": "function_call_output",
                    "call_id": call.get("call_id"),
                    "output": json.dumps(result, ensure_ascii=False),
                }
            )
        conversation.extend(tool_outputs)
        if len(records) >= call_limit:
            break
    return records, {"responseIds": response_ids, "toolCallCount": len(records)}


def enrich_insufficient_bundles(
    bundles: list[dict[str, Any]],
    results: list[dict[str, Any]],
    options: AgentOptions,
    toolbox: EvidenceToolbox,
    *,
    client: httpx.Client | None = None,
    task_store_path: Path | None = None,
    task_run_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not options.enabled or options.dry_run or not options.tool_calling_enabled:
        return [], []
    api_key = os.getenv("COVERAGE_AGENT_API_KEY") or os.getenv("OPENAI_API_KEY")
    task_store = (
        AdjudicationTaskStore(task_store_path, lease_seconds=options.task_lease_seconds)
        if task_store_path and task_run_id
        else None
    )
    insufficient = {
        (
            item.get("candidateApiNodeId"),
            item.get("comparatorApiNodeId"),
            item.get("sharedTargetNodeId"),
        ): item
        for item in results
        if item.get("decision") == "insufficient_evidence"
    }
    expanded: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    researched_candidates = 0
    total_tool_calls = 0
    skipped_candidates = 0
    for ordinal, bundle in enumerate(bundles):
        identity = (
            bundle.get("candidateApiNodeId"),
            bundle.get("comparatorApiNodeId"),
            bundle.get("sharedTargetNodeId"),
        )
        result = insufficient.get(identity)
        if not result:
            continue
        missing = (result.get("evidence") or {}).get("missingEvidence", [])
        task: TaskRecord | None = None
        request: dict[str, Any] | None = None
        if task_store:
            try:
                request = build_agent_request(bundle)
                cache_key = hash_object(
                    {
                        "schemaVersion": "wrapper-research-cache-key/1.0",
                        "requestHash": request["requestHash"],
                        "missingEvidence": missing,
                        "researchPolicyVersion": RESEARCH_POLICY_VERSION,
                        "modelRevision": options.model,
                        "maxToolRounds": options.max_tool_rounds,
                        "maxToolCalls": options.max_tool_calls,
                        "maxSupplementalSourceLines": options.max_supplemental_source_lines,
                    }
                )
                task = task_store.enqueue(
                    run_id=task_run_id,
                    stage="research",
                    ordinal=ordinal,
                    cache_key=cache_key,
                    payload={"request": request, "missingEvidence": missing},
                    max_attempts=options.max_task_attempts,
                    reuse_completed=options.reuse_completed_tasks,
                )
                if task.status == "completed" and task.result is not None:
                    if task.result.get("expandedBundle"):
                        expanded.append(task.result["expandedBundle"])
                    diagnostics.extend(task.result.get("diagnostics", []))
                    continue
                if task.status in {"failed", "rejected"}:
                    diagnostics.extend(
                        (task.result or {}).get(
                            "diagnostics",
                            [
                                {
                                    "code": "TOOL_RESEARCH_ERROR",
                                    "candidateApiNodeId": identity[0],
                                    "comparatorApiNodeId": identity[1],
                                    "message": "research task exhausted its retry budget",
                                }
                            ],
                        )
                    )
                    continue
            except Exception as error:
                diagnostics.append(
                    {
                        "code": "TOOL_RESEARCH_TASK_INVALID",
                        "candidateApiNodeId": identity[0],
                        "comparatorApiNodeId": identity[1],
                        "message": str(error),
                    }
                )
                continue
        if (
            researched_candidates >= options.max_tool_candidates
            or total_tool_calls >= options.max_total_tool_calls
        ):
            skipped_candidates += 1
            continue
        researched_candidates += 1
        if not api_key:
            diagnostic = {
                "code": "TOOL_RESEARCH_API_KEY_MISSING",
                "candidateApiNodeId": identity[0],
                "comparatorApiNodeId": identity[1],
            }
            diagnostics.append(diagnostic)
            if task_store and task:
                claimed = task_store.claim(task.id, f"research:{uuid.uuid4()}")
                if claimed:
                    task_store.fail(
                        task.id,
                        {"expandedBundle": None, "diagnostics": [diagnostic]},
                    )
            continue
        while True:
            claimed: TaskRecord | None = None
            try:
                request = request or build_agent_request(bundle)
                if task_store and task:
                    claimed = task_store.claim(task.id, f"research:{uuid.uuid4()}")
                    if not claimed:
                        diagnostics.append(
                            {
                                "code": "TOOL_RESEARCH_TASK_NOT_CLAIMED",
                                "candidateApiNodeId": identity[0],
                                "comparatorApiNodeId": identity[1],
                            }
                        )
                        break
                calls, metadata = _research_with_tools(
                    request,
                    missing,
                    options,
                    api_key,
                    toolbox,
                    max_calls=options.max_total_tool_calls - total_tool_calls,
                    client=client,
                )
                total_tool_calls += metadata["toolCallCount"]
                useful = [
                    call
                    for call in calls
                    if call["result"].get("ok")
                    and (
                        call["result"].get("sourceEvidence")
                        or call["result"].get("facts")
                        or call["result"].get("matches")
                    )
                ]
                if useful:
                    document = expand_evidence_bundle(bundle, useful)
                    document["expansion"]["research"] = metadata
                    document["evidenceBundleHash"] = hash_object(document, "evidenceBundleHash")
                    expanded.append(document)
                    task_result = {
                        "expandedBundle": document,
                        "diagnostics": [],
                        "metadata": metadata,
                    }
                else:
                    diagnostic = {
                        "code": "TOOL_RESEARCH_NO_EVIDENCE",
                        "candidateApiNodeId": identity[0],
                        "comparatorApiNodeId": identity[1],
                        **metadata,
                    }
                    diagnostics.append(diagnostic)
                    task_result = {
                        "expandedBundle": None,
                        "diagnostics": [diagnostic],
                        "metadata": metadata,
                    }
                if task_store and task:
                    task_store.complete(task.id, task_result)
                break
            except Exception as error:
                diagnostic = {
                    "code": "TOOL_RESEARCH_ERROR",
                    "candidateApiNodeId": identity[0],
                    "comparatorApiNodeId": identity[1],
                    "type": type(error).__name__,
                    "message": (
                        _http_error_detail(error)
                        if isinstance(error, httpx.HTTPStatusError)
                        else str(error)
                    ),
                }
                if task_store and task:
                    task_store.fail(
                        task.id,
                        {"expandedBundle": None, "diagnostics": [diagnostic]},
                    )
                    if task_store.requeue_failed(task.id):
                        time.sleep(
                            min(
                                30,
                                2 ** max(0, (claimed.attempt_count if claimed else 1) - 1),
                            )
                        )
                        continue
                diagnostics.append(diagnostic)
                break
    if skipped_candidates:
        diagnostics.append(
            {
                "code": "TOOL_RESEARCH_GLOBAL_BUDGET_EXHAUSTED",
                "researchedCandidates": researched_candidates,
                "toolCallCount": total_tool_calls,
                "skippedCandidates": skipped_candidates,
                "maxToolCandidates": options.max_tool_candidates,
                "maxTotalToolCalls": options.max_total_tool_calls,
            }
        )
    return expanded, diagnostics


def _adjudicate_bundle(
    bundle: dict[str, Any],
    options: AgentOptions,
    prompt: str,
    api_key: str | None,
    rate_limiter: _RequestRateLimiter | None,
    client: httpx.Client | None,
    toolbox: EvidenceToolbox | None = None,
    tool_budget: _ToolBudget | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    try:
        request = build_agent_request(bundle)
    except Exception as error:
        return (
            {
                "status": "request_invalid",
                "behaviorEquivalent": "unknown",
                "diagnostic": str(error),
            },
            None,
        )
    identity = {
        "candidateApiNodeId": request["candidateApiNodeId"],
        "comparatorApiNodeId": request["comparatorApiNodeId"],
        "sharedTargetNodeId": request["sharedTargetNodeId"],
        "requestHash": request["requestHash"],
    }
    if not options.enabled or options.dry_run:
        return ({**identity, "status": "request_ready", "behaviorEquivalent": "unknown"}, None)
    try:
        validation: dict[str, Any] | None = None
        metadata: dict[str, Any] = {}
        resolved_bundle = bundle
        repairs: list[dict[str, Any]] = []
        for _repair_attempt in range(options.max_decision_repair_retries + 1):
            if (
                _repair_attempt == 0
                and toolbox is not None
                and tool_budget is not None
                and options.tool_calling_enabled
                and options.max_tool_rounds > 0
            ):
                raw, metadata, resolved_bundle = _call_model_with_tools(
                    bundle,
                    request,
                    options,
                    prompt,
                    api_key or "",
                    toolbox,
                    tool_budget,
                    rate_limiter,
                    client=client,
                )
                request = build_agent_request(resolved_bundle)
                identity = {
                    "candidateApiNodeId": request["candidateApiNodeId"],
                    "comparatorApiNodeId": request["comparatorApiNodeId"],
                    "sharedTargetNodeId": request["sharedTargetNodeId"],
                    "requestHash": request["requestHash"],
                }
            else:
                rate_attempt = 0
                while True:
                    try:
                        if rate_limiter:
                            rate_limiter.wait_for_turn()
                        raw, repair_metadata = _call_model(
                            request,
                            options,
                            prompt,
                            api_key or "",
                            repairs=repairs,
                            client=client,
                        )
                        if _repair_attempt == 0:
                            metadata = repair_metadata
                        else:
                            metadata.setdefault("repairResponses", []).append(repair_metadata)
                        break
                    except httpx.HTTPStatusError as error:
                        if (
                            error.response.status_code != 429
                            or rate_attempt >= options.max_rate_limit_retries
                        ):
                            raise
                        time.sleep(min(30, 3 * (2**rate_attempt)))
                        rate_attempt += 1
            decision = bind_decision(raw, request)
            validation = validate_decision(request, decision)
            if validation["valid"]:
                break
            # The model sees the answer it gave and what was wrong with it.
            repairs += [
                {"role": "assistant", "content": json.dumps(raw, ensure_ascii=False)},
                {
                    "role": "user",
                    "content": "Correct the previous answer using these validator errors:\n"
                    + json.dumps(validation["errors"], ensure_ascii=False),
                },
            ]
        if not validation or not validation["valid"]:
            return (
                {
                    **identity,
                    "status": "decision_rejected",
                    "behaviorEquivalent": "unknown",
                    "validationErrors": validation["errors"] if validation else [],
                },
                None,
            )
        record = create_record(
            request,
            validation,
            model=options.model,
            prompt_version=PROMPT_VERSION,
        )
        decision_name = record["decision"]
        behavior = (
            True
            if decision_name == "equivalent"
            else False
            if decision_name == "not_equivalent"
            else "unknown"
        )
        return (
            {
                **identity,
                "status": "recorded",
                "decision": decision_name,
                "behaviorEquivalent": behavior,
                "evidence": validation["normalizedDecision"],
                "api": metadata,
                "recordHash": record["recordHash"],
                "_evidenceBundle": resolved_bundle,
            },
            record,
        )
    except Exception as error:
        message = (
            _http_error_detail(error) if isinstance(error, httpx.HTTPStatusError) else str(error)
        )
        return (
            {
                **identity,
                "status": "agent_error",
                "behaviorEquivalent": "unknown",
                "diagnostic": {
                    "type": type(error).__name__,
                    "message": message,
                    **(
                        {"status": error.response.status_code}
                        if isinstance(error, httpx.HTTPStatusError)
                        else {}
                    ),
                },
            },
            None,
        )


def adjudicate_bundles(
    bundles: list[dict[str, Any]],
    options: AgentOptions,
    *,
    prompt_path: ReadableText,
    records_path: Path,
    task_store_path: Path | None = None,
    task_run_id: str | None = None,
    task_stage: str = "judgment",
    toolbox: EvidenceToolbox | None = None,
) -> list[dict[str, Any]]:
    prompt = load_prompt(prompt_path)
    api_key = os.getenv("COVERAGE_AGENT_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not bundles:
        return []

    task_store = (
        AdjudicationTaskStore(task_store_path, lease_seconds=options.task_lease_seconds)
        if task_store_path and task_run_id
        else None
    )
    results: list[dict[str, Any] | None] = [None] * len(bundles)
    requests: list[dict[str, Any] | None] = [None] * len(bundles)
    pending: list[tuple[int, dict[str, Any], TaskRecord | None]] = []
    for index, bundle in enumerate(bundles):
        try:
            request = build_agent_request(bundle)
        except Exception as error:
            results[index] = {
                "status": "request_invalid",
                "behaviorEquivalent": "unknown",
                "diagnostic": str(error),
            }
            continue
        requests[index] = request
        if not task_store:
            pending.append((index, bundle, None))
            continue
        cache_key = hash_object(
            {
                "schemaVersion": "wrapper-judgment-cache-key/2.0",
                "stage": task_stage,
                "requestHash": request["requestHash"],
                "promptVersion": PROMPT_VERSION,
                "validatorVersion": VALIDATOR_VERSION,
                "modelRevision": options.model,
                "toolPolicyVersion": RESEARCH_POLICY_VERSION,
                "toolCallingEnabled": options.tool_calling_enabled,
                "maxToolRounds": options.max_tool_rounds,
                "maxToolCalls": options.max_tool_calls,
                "maxToolCandidates": options.max_tool_candidates,
                "maxTotalToolCalls": options.max_total_tool_calls,
                "executionMode": "dry_run" if options.dry_run or not options.enabled else "live",
            }
        )
        task = task_store.enqueue(
            run_id=task_run_id,
            stage=task_stage,
            ordinal=index,
            cache_key=cache_key,
            payload={"request": request, "bundle": bundle},
            max_attempts=options.max_task_attempts,
            reuse_completed=options.reuse_completed_tasks,
        )
        if task.status == "completed" and task.result is not None:
            results[index] = {
                **task.result,
                "task": {
                    "id": task.id,
                    "status": task.status,
                    "reused": task.reused_from_task_id is not None,
                    "reusedFromTaskId": task.reused_from_task_id,
                },
            }
        elif task.status in {"failed", "rejected", "skipped"}:
            results[index] = {
                **(task.result or {"status": "agent_error", "behaviorEquivalent": "unknown"}),
                "task": {"id": task.id, "status": task.status, "reused": False},
            }
        else:
            pending.append((index, bundle, task))

    # Bundles of one candidate API run in order, so the first equivalent answer
    # can close the rest; different candidates still run in parallel.
    stop_after_equivalent = (
        options.stop_after_equivalent and options.enabled and not options.dry_run
    )
    equivalent_by_candidate: dict[str, str] = {}
    if stop_after_equivalent:
        for result in results:
            if result and result.get("decision") == "equivalent":
                equivalent_by_candidate.setdefault(
                    str(result.get("candidateApiNodeId")), str(result.get("requestHash"))
                )
    groups: dict[Any, list[tuple[int, dict[str, Any], TaskRecord | None]]] = {}
    for item in pending:
        index = item[0]
        key = requests[index]["candidateApiNodeId"] if stop_after_equivalent else index
        groups.setdefault(key, []).append(item)

    if pending and options.enabled and not options.dry_run:
        missing = []
        if not options.model:
            missing.append("a model")
        if not options.base_url:
            missing.append("a model base URL")
        if not api_key:
            missing.append("COVERAGE_AGENT_API_KEY")
        if missing:
            raise RuntimeError("Remote wrapper adjudication requires " + ", ".join(missing))

    rate_limiter = _RequestRateLimiter(options.request_interval_ms)
    tool_budget = _ToolBudget(options.max_tool_candidates, options.max_total_tool_calls)

    def execute(
        index: int,
        bundle: dict[str, Any],
        task: TaskRecord | None,
        client: httpx.Client,
    ) -> tuple[int, dict[str, Any], dict[str, Any] | None, bool]:
        while True:
            claimed = None
            if task_store and task:
                claimed = task_store.claim(task.id, f"worker:{uuid.uuid4()}")
                if claimed is None:
                    current = task_store.get(task.id)
                    result = current.result or {
                        "status": "agent_error",
                        "behaviorEquivalent": "unknown",
                        "diagnostic": "task could not be claimed",
                    }
                    return (
                        index,
                        {
                            **result,
                            "task": {"id": task.id, "status": current.status, "reused": False},
                        },
                        None,
                        False,
                    )
            result, record = _adjudicate_bundle(
                bundle,
                options,
                prompt,
                api_key,
                rate_limiter,
                client,
                toolbox,
                tool_budget,
            )
            if not task_store or not task:
                return index, result, record, True
            if result.get("status") in {"recorded", "request_ready"}:
                task_store.complete(task.id, result, record)
            elif result.get("status") == "decision_rejected":
                task_store.reject(task.id, result)
            else:
                task_store.fail(task.id, result)
                if result.get("status") == "agent_error" and task_store.requeue_failed(task.id):
                    time.sleep(min(30, 2 ** max(0, (claimed.attempt_count if claimed else 1) - 1)))
                    continue
            result = {
                **result,
                "task": {"id": task.id, "status": task_store.get(task.id).status, "reused": False},
            }
            return index, result, record, True

    records_lock = Lock()

    def run_group(
        items: list[tuple[int, dict[str, Any], TaskRecord | None]],
        client: httpx.Client,
    ) -> list[tuple[int, dict[str, Any]]]:
        finished: list[tuple[int, dict[str, Any]]] = []
        decided_by = equivalent_by_candidate.get(str(requests[items[0][0]]["candidateApiNodeId"]))
        for index, bundle, task in items:
            if decided_by is not None:
                request = requests[index]
                skipped = {
                    "candidateApiNodeId": request["candidateApiNodeId"],
                    "comparatorApiNodeId": request["comparatorApiNodeId"],
                    "sharedTargetNodeId": request["sharedTargetNodeId"],
                    "requestHash": request["requestHash"],
                    "status": "skipped",
                    "behaviorEquivalent": "unknown",
                    "skipReason": "candidate_already_equivalent",
                    "decidedByRequestHash": decided_by,
                }
                if not task_store or not task:
                    finished.append((index, skipped))
                    continue
                if task_store.skip(task.id, skipped):
                    task_info = {"id": task.id, "status": "skipped", "reused": False}
                    finished.append((index, {**skipped, "task": task_info}))
                    continue
            index, result, record, executed = execute(index, bundle, task, client)
            finished.append((index, result))
            if executed and record:
                with records_lock:
                    append_record(records_path, record)
            if (
                stop_after_equivalent
                and decided_by is None
                and result.get("decision") == "equivalent"
            ):
                decided_by = str(result.get("requestHash"))
        return finished

    with _model_client(options) as client:
        with ThreadPoolExecutor(max_workers=options.max_concurrent_requests) as executor:
            futures = [executor.submit(run_group, items, client) for items in groups.values()]
            for future in as_completed(futures):
                for index, result in future.result():
                    results[index] = result
    return [result for result in results if result is not None]
