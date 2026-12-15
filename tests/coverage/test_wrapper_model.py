# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import json
import ssl
import threading
import time
from pathlib import Path

import certifi
import httpx
import pytest

from codecoverage_agent.coverage.adjudication import wrapper_model
from codecoverage_agent.coverage.adjudication.task_store import AdjudicationTaskStore
from codecoverage_agent.coverage.adjudication.wrapper_model import (
    _http_error_detail,
    _prepare_responses_schema,
    _semantic_schema,
)
from codecoverage_agent.plan import AgentOptions


def test_responses_schema_removes_unsupported_keywords() -> None:
    original = _semantic_schema()
    prepared = _prepare_responses_schema(original)

    assert original["properties"]["evidenceRefs"]["uniqueItems"] is True
    assert "uniqueItems" not in prepared["properties"]["evidenceRefs"]
    citation = prepared["properties"]["witness"]["items"]["properties"]["citations"]["items"]
    assert "minimum" not in citation["properties"]["startLine"]
    assert "minimum" not in citation["properties"]["endLine"]


def test_http_error_detail_preserves_api_message() -> None:
    request = httpx.Request("POST", "https://example.test/v1/responses")
    response = httpx.Response(
        400,
        request=request,
        json={"error": {"message": "Unsupported schema keyword: uniqueItems"}},
    )

    with pytest.raises(httpx.HTTPStatusError) as raised:
        response.raise_for_status()
    assert _http_error_detail(raised.value) == "Unsupported schema keyword: uniqueItems"


def test_tool_research_executes_function_call_and_returns_output(monkeypatch) -> None:
    responses = iter(
        [
            {
                "id": "resp-tool-1",
                "output": [
                    {
                        "type": "function_call",
                        "call_id": "call-1",
                        "name": "get_function_source",
                        "arguments": '{"node_id":"shared"}',
                    }
                ],
            },
            {"id": "resp-tool-2", "output": [{"type": "message", "content": []}]},
        ]
    )
    observed_bodies = []

    def fake_post(body, options, api_key, **kwargs):
        observed_bodies.append(body)
        return next(responses)

    class FakeToolbox:
        definitions = [{"type": "function", "name": "get_function_source"}]

        def execute(self, name, arguments):
            return {"ok": True, "facts": [{"nodeId": arguments["node_id"]}]}

    monkeypatch.setattr(wrapper_model, "_post_responses", fake_post)
    records, metadata = wrapper_model._research_with_tools(
        {"sharedTargetNodeId": "shared"},
        [{"category": "transitive_callee", "reason": "body missing"}],
        AgentOptions(max_tool_rounds=2, max_tool_calls=2),
        "test-key",
        FakeToolbox(),
    )

    assert records[0]["result"]["facts"] == [{"nodeId": "shared"}]
    assert metadata == {"responseIds": ["resp-tool-1", "resp-tool-2"], "toolCallCount": 1}
    assert observed_bodies[0]["tool_choice"] == "auto"
    assert observed_bodies[1]["input"][-1]["type"] == "function_call_output"


def test_unified_adjudicator_uses_tools_and_returns_final_decision(monkeypatch) -> None:
    responses = iter(
        [
            {
                "id": "resp-tool-1",
                "output": [
                    {
                        "type": "function_call",
                        "call_id": "call-1",
                        "name": "get_function_source",
                        "arguments": '{"node_id":"shared"}',
                    }
                ],
            },
            {
                "id": "resp-final",
                "output_text": '{"decision":"not_equivalent","witness":[],"evidenceRefs":[],"missingEvidence":[]}',
                "output": [],
            },
        ]
    )
    observed_bodies = []

    def fake_post(body, options, api_key, **kwargs):
        observed_bodies.append(body)
        return next(responses)

    class FakeToolbox:
        definitions = [{"type": "function", "name": "get_function_source"}]

        def execute(self, name, arguments):
            return {"ok": True, "facts": [{"nodeId": arguments["node_id"]}]}

    monkeypatch.setattr(wrapper_model, "_post_responses", fake_post)
    monkeypatch.setattr(
        wrapper_model,
        "expand_evidence_bundle",
        lambda bundle, calls: {**bundle, "expanded": calls},
    )
    raw, metadata, resolved = wrapper_model._call_model_with_tools(
        {"evidenceBundleHash": "base"},
        {
            "candidateApiNodeId": "candidate",
            "comparatorApiNodeId": "comparator",
            "sharedTargetNodeId": "shared",
        },
        AgentOptions(max_tool_rounds=2, max_tool_calls=2),
        "test prompt",
        "test-key",
        FakeToolbox(),
        wrapper_model._ToolBudget(2, 3),
        None,
        client=object(),
    )

    assert raw["decision"] == "not_equivalent"
    assert metadata["toolCallCount"] == 1
    assert resolved["expanded"][0]["result"]["facts"] == [{"nodeId": "shared"}]
    assert observed_bodies[0]["tool_choice"] == "auto"
    assert observed_bodies[1]["input"][-1]["type"] == "function_call_output"


def test_tool_research_obeys_global_candidate_budget(monkeypatch) -> None:
    bundles = [
        {
            "candidateApiNodeId": f"candidate-{index}",
            "comparatorApiNodeId": f"comparator-{index}",
            "sharedTargetNodeId": "shared",
        }
        for index in range(3)
    ]
    results = [
        {
            **bundle,
            "decision": "insufficient_evidence",
            "evidence": {"missingEvidence": []},
        }
        for bundle in bundles
    ]
    observed_limits = []

    monkeypatch.setenv("COVERAGE_AGENT_API_KEY", "test-key")
    monkeypatch.setattr(wrapper_model, "build_agent_request", lambda bundle: bundle)

    def fake_research(request, missing, options, api_key, toolbox, *, max_calls=None, **kwargs):
        observed_limits.append(max_calls)
        return [], {"responseIds": [], "toolCallCount": 0}

    monkeypatch.setattr(wrapper_model, "_research_with_tools", fake_research)
    expanded, diagnostics = wrapper_model.enrich_insufficient_bundles(
        bundles,
        results,
        AgentOptions(
            enabled=True,
            model="test-model",
            base_url="https://example.test/v1",
            max_tool_candidates=2,
            max_total_tool_calls=3,
        ),
        object(),
    )

    assert expanded == []
    assert observed_limits == [3, 3]
    assert diagnostics[-1] == {
        "code": "TOOL_RESEARCH_GLOBAL_BUDGET_EXHAUSTED",
        "researchedCandidates": 2,
        "toolCallCount": 0,
        "skippedCandidates": 1,
        "maxToolCandidates": 2,
        "maxTotalToolCalls": 3,
    }


def test_adjudication_uses_bounded_concurrency_and_preserves_order(
    tmp_path: Path, monkeypatch
) -> None:
    bundles = [{"index": index} for index in range(4)]
    active_requests = 0
    peak_requests = 0
    clients_created = []
    active_lock = threading.Lock()

    class FakeClient:
        def __init__(self, **kwargs):
            clients_created.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

    def request_for(bundle):
        index = bundle["index"]
        return {
            "candidateApiNodeId": f"candidate-{index}",
            "comparatorApiNodeId": f"comparator-{index}",
            "sharedTargetNodeId": "shared",
            "requestHash": f"request-{index}",
            "evidenceBundleHash": f"bundle-{index}",
            "agentContextHash": f"context-{index}",
        }

    def fake_call(request, options, instructions, api_key, **kwargs):
        nonlocal active_requests, peak_requests
        with active_lock:
            active_requests += 1
            peak_requests = max(peak_requests, active_requests)
        time.sleep(0.04)
        with active_lock:
            active_requests -= 1
        return {}, {"responseId": request["requestHash"]}

    monkeypatch.setenv("COVERAGE_AGENT_API_KEY", "test-key")
    monkeypatch.setattr(wrapper_model.httpx, "Client", FakeClient)
    monkeypatch.setattr(wrapper_model, "load_prompt", lambda path: "test prompt")
    monkeypatch.setattr(wrapper_model, "build_agent_request", request_for)
    monkeypatch.setattr(wrapper_model, "_call_model", fake_call)
    monkeypatch.setattr(wrapper_model, "bind_decision", lambda raw, request: raw)
    monkeypatch.setattr(
        wrapper_model,
        "validate_decision",
        lambda request, decision: {
            "valid": True,
            "normalizedDecision": {"decision": "not_equivalent"},
        },
    )

    results = wrapper_model.adjudicate_bundles(
        bundles,
        AgentOptions(
            enabled=True,
            model="test-model",
            base_url="https://example.test/v1",
            max_concurrent_requests=2,
            request_interval_ms=0,
            max_decision_repair_retries=0,
        ),
        prompt_path=tmp_path / "unused.md",
        records_path=tmp_path / "records.jsonl",
    )

    assert peak_requests == 2
    assert clients_created == [{"timeout": 90}]
    assert [result["candidateApiNodeId"] for result in results] == [
        "candidate-0",
        "candidate-1",
        "candidate-2",
        "candidate-3",
    ]
    assert len((tmp_path / "records.jsonl").read_text(encoding="utf-8").splitlines()) == 4


def test_adjudication_reuses_completed_database_task_without_api_key(
    tmp_path: Path, monkeypatch
) -> None:
    calls = 0

    def request_for(bundle):
        return {
            "candidateApiNodeId": "candidate",
            "comparatorApiNodeId": "comparator",
            "sharedTargetNodeId": "shared",
            "requestHash": "request-1",
            "evidenceBundleHash": "bundle-1",
            "agentContextHash": "context-1",
        }

    def fake_call(request, options, instructions, api_key, **kwargs):
        nonlocal calls
        calls += 1
        return {}, {"responseId": "response-1"}

    monkeypatch.setattr(wrapper_model, "load_prompt", lambda path: "test prompt")
    monkeypatch.setattr(wrapper_model, "build_agent_request", request_for)
    monkeypatch.setattr(wrapper_model, "_call_model", fake_call)
    monkeypatch.setattr(wrapper_model, "bind_decision", lambda raw, request: raw)
    monkeypatch.setattr(
        wrapper_model,
        "validate_decision",
        lambda request, decision: {
            "valid": True,
            "normalizedDecision": {"decision": "equivalent"},
        },
    )
    monkeypatch.setenv("COVERAGE_AGENT_API_KEY", "test-key")
    database = tmp_path / "tasks.sqlite3"
    store = AdjudicationTaskStore(database)
    first_run = store.start_or_resume_run("first-run", {})
    first = wrapper_model.adjudicate_bundles(
        [{}],
        AgentOptions(
            enabled=True,
            model="test-model",
            base_url="https://example.test/v1",
            request_interval_ms=0,
        ),
        prompt_path=tmp_path / "unused.md",
        records_path=tmp_path / "records.jsonl",
        task_store_path=database,
        task_run_id=first_run,
    )
    store.complete_run(first_run)

    monkeypatch.delenv("COVERAGE_AGENT_API_KEY")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    second_run = store.start_or_resume_run("second-run", {})
    second = wrapper_model.adjudicate_bundles(
        [{}],
        AgentOptions(
            enabled=True,
            model="test-model",
            base_url="https://example.test/v1",
            request_interval_ms=0,
        ),
        prompt_path=tmp_path / "unused.md",
        records_path=tmp_path / "records.jsonl",
        task_store_path=database,
        task_run_id=second_run,
    )

    assert calls == 1
    assert first[0]["decision"] == "equivalent"
    assert second[0]["decision"] == "equivalent"
    assert second[0]["task"]["reused"] is True


def test_persisted_task_retries_a_transient_agent_failure(tmp_path: Path, monkeypatch) -> None:
    calls = 0

    monkeypatch.setenv("COVERAGE_AGENT_API_KEY", "test-key")
    monkeypatch.setattr(wrapper_model, "load_prompt", lambda path: "test prompt")
    monkeypatch.setattr(
        wrapper_model,
        "build_agent_request",
        lambda bundle: {
            "candidateApiNodeId": "candidate",
            "comparatorApiNodeId": "comparator",
            "sharedTargetNodeId": "shared",
            "requestHash": "retry-request",
            "evidenceBundleHash": "retry-bundle",
            "agentContextHash": "retry-context",
        },
    )

    def flaky_call(request, options, instructions, api_key, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("temporary timeout")
        return {}, {"responseId": "response-after-retry"}

    monkeypatch.setattr(wrapper_model, "_call_model", flaky_call)
    monkeypatch.setattr(wrapper_model, "bind_decision", lambda raw, request: raw)
    monkeypatch.setattr(
        wrapper_model,
        "validate_decision",
        lambda request, decision: {
            "valid": True,
            "normalizedDecision": {"decision": "not_equivalent"},
        },
    )
    database = tmp_path / "tasks.sqlite3"
    store = AdjudicationTaskStore(database)
    run_id = store.start_or_resume_run("retry-run", {})

    results = wrapper_model.adjudicate_bundles(
        [{}],
        AgentOptions(
            enabled=True,
            model="test-model",
            base_url="https://example.test/v1",
            request_interval_ms=0,
            max_task_attempts=2,
        ),
        prompt_path=tmp_path / "unused.md",
        records_path=tmp_path / "records.jsonl",
        task_store_path=database,
        task_run_id=run_id,
    )

    assert calls == 2
    assert results[0]["decision"] == "not_equivalent"
    assert results[0]["task"]["status"] == "completed"


def _request_for_candidate(bundle):
    index = bundle["index"]
    return {
        "candidateApiNodeId": bundle["candidate"],
        "comparatorApiNodeId": f"comparator-{index}",
        "sharedTargetNodeId": "shared",
        "requestHash": f"request-{index}",
        "evidenceBundleHash": f"bundle-{index}",
        "agentContextHash": f"context-{index}",
    }


def _judge_by_request(monkeypatch, decisions):
    """Answer each request with decisions[requestHash]; return the hashes sent."""
    calls = []
    calls_lock = threading.Lock()

    def fake_call(request, options, instructions, api_key, **kwargs):
        with calls_lock:
            calls.append(request["requestHash"])
        return {"decision": decisions[request["requestHash"]]}, {"responseId": "response"}

    monkeypatch.setenv("COVERAGE_AGENT_API_KEY", "test-key")
    monkeypatch.setattr(wrapper_model, "load_prompt", lambda path: "test prompt")
    monkeypatch.setattr(wrapper_model, "build_agent_request", _request_for_candidate)
    monkeypatch.setattr(wrapper_model, "_call_model", fake_call)
    monkeypatch.setattr(wrapper_model, "bind_decision", lambda raw, request: raw)
    monkeypatch.setattr(
        wrapper_model,
        "validate_decision",
        lambda request, decision: {"valid": True, "normalizedDecision": decision},
    )
    return calls


def test_adjudication_skips_a_candidates_other_comparators_once_equivalent(
    tmp_path: Path, monkeypatch
) -> None:
    bundles = [
        {"index": 0, "candidate": "A"},
        {"index": 1, "candidate": "A"},
        {"index": 2, "candidate": "A"},
        {"index": 3, "candidate": "B"},
    ]
    calls = _judge_by_request(
        monkeypatch,
        {
            "request-0": "not_equivalent",
            "request-1": "equivalent",
            "request-2": "equivalent",
            "request-3": "not_equivalent",
        },
    )
    options = AgentOptions(
        enabled=True,
        model="test-model",
        base_url="https://example.test/v1",
        request_interval_ms=0,
    )
    database = tmp_path / "tasks.sqlite3"
    store = AdjudicationTaskStore(database)

    def adjudicate(run_id):
        return wrapper_model.adjudicate_bundles(
            bundles,
            options,
            prompt_path=tmp_path / "unused.md",
            records_path=tmp_path / "records.jsonl",
            task_store_path=database,
            task_run_id=run_id,
        )

    run_id = store.start_or_resume_run("first-run", {})
    results = adjudicate(run_id)

    assert sorted(calls) == ["request-0", "request-1", "request-3"]
    assert [item["requestHash"] for item in results] == [f"request-{i}" for i in range(4)]
    assert [item["status"] for item in results] == ["recorded", "recorded", "skipped", "recorded"]
    assert results[2]["skipReason"] == "candidate_already_equivalent"
    assert results[2]["decidedByRequestHash"] == "request-1"
    assert results[2]["task"]["status"] == "skipped"
    assert store.get(results[2]["task"]["id"]).status == "skipped"
    assert store.complete_run(run_id) is True
    assert len((tmp_path / "records.jsonl").read_text(encoding="utf-8").splitlines()) == 3

    # Resuming the run, or reusing its answers in a new one, asks the model nothing.
    assert adjudicate(run_id)[2]["status"] == "skipped"
    reused = adjudicate(store.start_or_resume_run("second-run", {}))
    assert len(calls) == 3
    assert [item["status"] for item in reused] == ["recorded", "recorded", "skipped", "recorded"]
    assert reused[1]["task"]["reused"] is True


def test_adjudication_can_judge_every_comparator(tmp_path: Path, monkeypatch) -> None:
    calls = _judge_by_request(
        monkeypatch, {"request-0": "equivalent", "request-1": "not_equivalent"}
    )

    results = wrapper_model.adjudicate_bundles(
        [{"index": 0, "candidate": "A"}, {"index": 1, "candidate": "A"}],
        AgentOptions(
            enabled=True,
            model="test-model",
            base_url="https://example.test/v1",
            request_interval_ms=0,
            stop_after_equivalent=False,
        ),
        prompt_path=tmp_path / "unused.md",
        records_path=tmp_path / "records.jsonl",
    )

    assert sorted(calls) == ["request-0", "request-1"]
    assert [item["decision"] for item in results] == ["equivalent", "not_equivalent"]


def test_repair_keeps_instructions_and_replays_the_rejected_answer(monkeypatch) -> None:
    answers = iter(
        [
            '{"decision":"equivalent","witness":[]}',
            '{"decision":"not_equivalent","witness":[]}',
        ]
    )
    bodies = []

    def fake_post(body, options, api_key, **kwargs):
        bodies.append(json.loads(json.dumps(body)))
        return {"id": f"response-{len(bodies)}", "output_text": next(answers)}

    def validate(request, decision):
        if decision["decision"] == "equivalent":
            return {"valid": False, "errors": ["witness is empty"]}
        return {"valid": True, "normalizedDecision": decision}

    monkeypatch.setattr(wrapper_model, "_post_responses", fake_post)
    monkeypatch.setattr(wrapper_model, "build_agent_request", _request_for_candidate)
    monkeypatch.setattr(wrapper_model, "bind_decision", lambda raw, request: raw)
    monkeypatch.setattr(wrapper_model, "validate_decision", validate)

    result, _record = wrapper_model._adjudicate_bundle(
        {"index": 0, "candidate": "A"},
        AgentOptions(
            enabled=True,
            model="test-model",
            base_url="https://example.test/v1",
            prompt_cache_key="wrapper-judge",
        ),
        "test prompt",
        "test-key",
        None,
        object(),
    )

    assert result["decision"] == "not_equivalent"
    assert [body["instructions"] for body in bodies] == ["test prompt", "test prompt"]
    assert bodies[1]["input"][0] == bodies[0]["input"][0]
    assert bodies[1]["input"][1] == {
        "role": "assistant",
        "content": '{"decision": "equivalent", "witness": []}',
    }
    assert bodies[1]["input"][2]["role"] == "user"
    assert "witness is empty" in bodies[1]["input"][2]["content"]
    assert [body["prompt_cache_key"] for body in bodies] == ["wrapper-judge"] * 2


def test_prompt_cache_key_is_sent_only_when_configured(monkeypatch) -> None:
    bodies = []

    def fake_post(body, options, api_key, **kwargs):
        bodies.append(body)
        return {"output_text": "{}"}

    monkeypatch.setattr(wrapper_model, "_post_responses", fake_post)
    wrapper_model._call_model({}, AgentOptions(), "test prompt", "test-key", client=object())

    assert "prompt_cache_key" not in bodies[0]


def test_model_client_trusts_the_deployment_ca_bundle(tmp_path: Path, monkeypatch) -> None:
    options = AgentOptions(enabled=True, model="test-model", base_url="https://example.test/v1")
    monkeypatch.delenv("COVERAGE_AGENT_QGENIE_CA_BUNDLE", raising=False)
    with wrapper_model._model_client(options) as client:
        assert isinstance(client, httpx.Client)

    created = []
    monkeypatch.setattr(wrapper_model.httpx, "Client", lambda **kwargs: created.append(kwargs))
    monkeypatch.setenv("COVERAGE_AGENT_QGENIE_CA_BUNDLE", certifi.where())
    wrapper_model._model_client(options)
    assert isinstance(created[0]["verify"], ssl.SSLContext)

    monkeypatch.setenv("COVERAGE_AGENT_QGENIE_CA_BUNDLE", str(tmp_path / "missing.pem"))
    with pytest.raises(ValueError, match="cannot be read as a PEM"):
        wrapper_model._model_client(options)
