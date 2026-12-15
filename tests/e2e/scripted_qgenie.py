# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Scripted QGENIE HTTP endpoint for Intake end-to-end scenarios.

The script sits at the httpx transport boundary, so the product's real request
building, fence stripping, strict output validation and grounding checks run.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

FAKE_API_KEY = "fake-qgenie-key-0123456789"
MODEL_ID = "scripted-model"


@dataclass(frozen=True)
class Step:
    """One expected ``POST /responses`` call and the reply to return."""

    description: str
    reply: Callable[[httpx.Request], httpx.Response]
    expect: Callable[[dict], bool] | None = None


@dataclass
class RecordedRequest:
    method: str
    path: str
    authorization: str
    body: bytes
    payload: dict | None = None

    @property
    def model_input(self) -> dict:
        """The decoded ``input`` request that the product sent to the model."""
        return json.loads(self.payload["input"]) if self.payload else {}


@dataclass
class ScriptedQGenie:
    api_key: str = FAKE_API_KEY
    steps: deque[Step] = field(default_factory=deque)
    requests: list[RecordedRequest] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def push(self, *steps: Step) -> None:
        self.steps.extend(steps)

    @property
    def conversation_requests(self) -> list[RecordedRequest]:
        return [item for item in self.requests if item.path.endswith("/responses")]

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = request.content
        payload = json.loads(body) if body else None
        recorded = RecordedRequest(
            request.method,
            request.url.path,
            request.headers.get("Authorization", ""),
            body,
            payload,
        )
        self.requests.append(recorded)
        if self.api_key.encode() in body:
            self.failures.append(f"API key leaked into {request.method} {request.url.path} body")
        if self.api_key in str(request.url):
            self.failures.append(f"API key leaked into {request.method} URL")
        if request.method == "GET" and request.url.path.endswith("/models"):
            if recorded.authorization != f"Bearer {self.api_key}":
                return httpx.Response(401, json={"error": {"message": "bad key"}})
            return httpx.Response(
                200,
                json={"models": [{"name": MODEL_ID, "model_type": {"is_chat": True}}]},
            )
        if request.method == "POST" and request.url.path.endswith("/responses"):
            if not self.steps:
                self.failures.append("Unexpected model call: script queue is empty")
                return httpx.Response(500, json={"error": {"message": "unscripted call"}})
            step = self.steps.popleft()
            if recorded.authorization != f"Bearer {self.api_key}":
                self.failures.append(f"Wrong Authorization for step: {step.description}")
            try:
                matched = step.expect is None or step.expect(recorded.model_input)
            except (KeyError, TypeError, ValueError) as error:
                matched = False
                self.failures.append(f"Step predicate raised {error!r}: {step.description}")
            if not matched:
                self.failures.append(f"Request did not match step: {step.description}")
            return step.reply(request)
        self.failures.append(f"Unexpected QGENIE route {request.method} {request.url.path}")
        return httpx.Response(404)

    def assert_clean(self) -> None:
        remaining = [step.description for step in self.steps]
        assert not remaining, f"Scripted model steps were never used: {remaining}"
        assert not self.failures, self.failures


def output(text: str) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(200, json={"output_text": text})


def nested_output(text: str) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(
        200, json={"output": [{"content": [{"type": "output_text", "text": text}]}]}
    )


def decision(
    action: str,
    message: str,
    candidate_ids: list[str] | tuple[str, ...] = (),
    selected_ids: list[str] | tuple[str, ...] = (),
    **extra: object,
) -> str:
    return json.dumps(
        {
            "action": action,
            "message": message,
            "candidateIds": list(candidate_ids),
            "selectedCandidateIds": list(selected_ids),
            **extra,
        }
    )


def select(*ids: str, message: str = "Selected the matching header.") -> Step:
    return Step(f"select {ids}", output(decision("select_headers", message, ids, ids)))


def ask(*ids: str, message: str = "Which header do you mean?") -> Step:
    return Step(f"ask {ids}", output(decision("ask", message, ids)))


def status(code: int, payload: dict) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(code, json=payload)


def network_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("synthetic network failure", request=request)
