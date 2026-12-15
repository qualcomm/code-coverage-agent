# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Session-scoped, evidence-grounded Intake conversation."""

from __future__ import annotations

import json
import logging
import re
import ssl
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..errors import (
    ModelConnectionError,
    ModelConnectionRequiredError,
    ModelConversationError,
    ModelProviderError,
)
from ..serialization import isoformat, utc_now
from .clarifier import IntakeClarifier
from .models import (
    ClarificationCandidate,
    ClarificationContext,
    ClarificationInput,
    ClarificationProposal,
    ClarificationQuestion,
)

LOGGER = logging.getLogger("codecoverage_agent.intake.conversation")

QGENIE_PROVIDER = "QGENIE"
# There is no default service: the deployment names it.
MODEL_SERVICE_URL_MISSING = (
    "No model service URL is configured; set --model-service-url or "
    "COVERAGE_AGENT_MODEL_SERVICE_URL (MODEL_SERVICE_URL in .env)"
)

_INSTRUCTIONS = """You are the Intake conversation agent for a static API coverage product.
Your job is to understand the user's intended target API surface before a Frozen Plan is created.

Rules:
- Ask one concise question at a time when the target is still ambiguous.
- Use responseLanguage for the reply. Code identifiers and paths do not indicate a language.
- Candidate headers are evidence-backed optional shortcuts, never mandatory choices.
- currentIntent.headers are already selected. Suggest additional headers when asked for more;
  do not repeat the selected set or assume earlier selections should be removed.
- Never repeat rejected candidates unless the new user message explicitly names that header.
- Never invent symbols, paths, headers, modules, or repository facts.
- The Test Path is evidence about test intent, but APIs already called by tests cannot by themselves
  define the coverage denominator because that would hide missing coverage.
- Use supplied testCalls as primary evidence of the API area exercised by the selected tests.
  Explain the relevant test-to-API path and suggest the owning product header(s). Literal includes
  and name matches are supplementary clues. These static paths do not establish B coverage.
- Header size is not relevance. Do not suggest test-framework/dependency headers merely because
  tests use them. On rejection, use the new user description and remaining repository evidence.
- The final user-confirmed unit is one or more supplied product headers. Exact APIs are derived from
  those headers by deterministic code and must never be authored by the model.
  Describe that scope as all declared APIs in the selected headers, including untested APIs;
  never offer a scope containing only APIs reached by tests.
- If the user names one or more supplied headers unambiguously, select all of them.
- When scope is ambiguous, propose the likely product area using the supplied call evidence and
  ask one focused question. Do not require the user to already know the header filename. For a
  rejection-only turn, acknowledge it and ask what area to find; search again on the next input.
"""


@dataclass(frozen=True)
class ModelConnectionStatus:
    connected: bool
    model: str
    base_url: str
    expires_at: str | None
    provider: str = QGENIE_PROVIDER


@dataclass(frozen=True)
class ModelOption:
    model_id: str
    label: str


@dataclass(frozen=True)
class _ModelConnection:
    api_key: str
    model: str
    base_url: str
    expires_at: datetime


class _ConversationOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["ask", "select_headers"]
    message: str = Field(min_length=1, max_length=4000)
    # The model is asked for at most five; extra grounded options are trimmed, not fatal.
    candidate_ids: list[str] = Field(
        alias="candidateIds",
        max_length=50,
        json_schema_extra={"maxItems": IntakeClarifier.MAX_CANDIDATES},
    )
    selected_candidate_ids: list[str] = Field(alias="selectedCandidateIds")


class _SuggestionOutput(_ConversationOutput):
    action: Literal["ask"]
    selected_candidate_ids: list[str] = Field(alias="selectedCandidateIds", max_length=0)


def _output_failure_summary(error: Exception, text: object) -> str:
    """Describe why model output failed validation without echoing its content."""

    shape = (
        f"text length {len(text)}, starts with {text[:1]!r}, ends with {text[-1:]!r}"
        if isinstance(text, str)
        else "no output text"
    )
    if isinstance(error, ValidationError):
        problems = "; ".join(
            f"{'.'.join(str(part) for part in item['loc']) or '<root>'}: {item['type']}"
            for item in error.errors(include_input=False)[:5]
        )
        return f"{problems} ({shape})"
    return f"{type(error).__name__} ({shape})"


def _cut_off(payload: object, text: str | None) -> bool:
    """Whether the answer stopped at the output limit rather than being malformed."""

    if isinstance(payload, dict) and (
        payload.get("status") == "incomplete" or payload.get("incomplete_details")
    ):
        return True
    # Gateways do not always report it; an object that never closes was cut off.
    return isinstance(text, str) and text.startswith("{") and not text.endswith("}")


class StructuredResponseModel(Protocol):
    def respond(
        self,
        connection: "_ModelConnection",
        *,
        instructions: str,
        input_value: dict[str, Any],
        schema: dict[str, Any],
        max_output_tokens: int,
    ) -> dict[str, Any]: ...


class ConversationModel(Protocol):
    def propose(
        self,
        connection: _ModelConnection,
        context: ClarificationContext,
        input_value: ClarificationInput,
        candidates: tuple[ClarificationCandidate, ...],
    ) -> ClarificationProposal: ...


class ModelCatalog(Protocol):
    def list_models(self, api_key: str) -> tuple[ModelOption, ...]: ...


def _http_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict) and error.get("message"):
                return str(error["message"])[:500]
    except (ValueError, json.JSONDecodeError):
        pass
    return response.text.strip()[:500] or "request failed"


def _json_text(text: str) -> str:
    """Strip the wrappers models put around a requested JSON object."""
    text = text.strip()
    lines = text.splitlines()
    if len(lines) >= 3 and lines[0].lower() in {"```", "```json"} and lines[-1] == "```":
        text = "\n".join(lines[1:-1])
    if text.startswith('"') and text.endswith("}"):
        # JSON-prefilling gateways can drop the opening brace they supplied.
        return "{" + text
    if not text.startswith("{") and "{" in text and text.endswith("}"):
        # Some models put a sentence of prose before the JSON object.
        return text[text.index("{") :]
    return text


def _no_cookies() -> CookieJar:
    # Clients are shared by every browser user; a server cookie must never carry
    # one user's QGENIE session into another user's request.
    return CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))


def _qgenie_client(timeout_seconds: float, ca_bundle: str | None) -> httpx.Client:
    # A long answer may take minutes, but an unreachable host should fail fast.
    timeout = httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, 15))
    if not ca_bundle:
        return httpx.Client(timeout=timeout, cookies=_no_cookies())
    context = ssl.create_default_context()
    try:
        context.load_verify_locations(cafile=ca_bundle)
    except (OSError, ssl.SSLError) as error:
        raise _CABundleError(ca_bundle) from error
    return httpx.Client(timeout=timeout, verify=context, cookies=_no_cookies())


class _SharedClient:
    """One pooled QGENIE client per caller, so turns reuse the TLS connection.

    Built on first use; a failed build (for example an unreadable CA bundle) is not
    cached, so fixing the file takes effect on the next request. Each request sends
    its own Authorization header; the client holds no credentials or cookies.
    """

    def __init__(self, timeout_seconds: float, ca_bundle: str | None):
        self.timeout_seconds = timeout_seconds
        self.ca_bundle = ca_bundle
        self._client: httpx.Client | None = None
        self._lock = threading.Lock()

    def get(self) -> httpx.Client:
        with self._lock:
            if self._client is None:
                self._client = _qgenie_client(self.timeout_seconds, self.ca_bundle)
            return self._client


class _CABundleError(OSError):
    """The configured QGENIE CA bundle is missing or is not a PEM certificate."""


def _connection_failure(error: BaseException, ca_bundle: str | None) -> str:
    """Name the transport failure without echoing request headers or the API key."""

    chain: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in chain:
        chain.append(current)
        current = current.__cause__ or current.__context__
    if any(isinstance(item, _CABundleError) for item in chain):
        return (
            f"the configured QGENIE_CA_BUNDLE ({ca_bundle}) cannot be read as a PEM "
            "certificate file"
        )
    if any(
        isinstance(item, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(item)
        for item in chain
    ):
        hint = (
            "the configured QGENIE_CA_BUNDLE does not contain the issuing root CA"
            if ca_bundle
            else "QGENIE_CA_BUNDLE is not set; install the corporate root CA"
        )
        return f"TLS certificate verification failed ({hint}; see docs/deployment.md)"
    if isinstance(error, httpx.ReadTimeout):
        return "the model did not finish answering in time"
    if isinstance(error, httpx.TimeoutException):
        return "the request timed out; check the network path or proxy to the model service"
    if isinstance(error, httpx.ConnectError):
        return "cannot connect to the model service; check DNS, proxy, and firewall access"
    return f"{type(error).__name__} while contacting the model service"


def check_qgenie_connection(
    *,
    base_url: str,
    ca_bundle: str | None = None,
    timeout_seconds: float = 20,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Probe the model service's TLS and reachability without an API key.

    An unauthenticated catalog request must be refused with 401/403; any other
    outcome means the browser's Load models step will fail as well.
    """

    endpoint = f"{base_url.rstrip('/')}/models"
    result: dict[str, Any] = {"endpoint": endpoint, "caBundle": ca_bundle}
    try:
        if client is None:
            with _qgenie_client(timeout_seconds, ca_bundle) as owned:
                response = owned.get(endpoint)
        else:
            response = client.get(endpoint)
    except (httpx.HTTPError, OSError) as error:
        return {**result, "ok": False, "reason": _connection_failure(error, ca_bundle)}
    if response.status_code in {200, 401, 403}:
        return {**result, "ok": True, "status": response.status_code}
    return {
        **result,
        "ok": False,
        "status": response.status_code,
        "reason": f"The model service answered with unexpected HTTP status {response.status_code}",
    }


class QGenieModelCatalog:
    """Fetch and normalize the live chat-model catalog exposed by QGENIE."""

    def __init__(
        self,
        *,
        base_url: str,
        timeout_seconds: float = 20,
        ca_bundle: str | None = None,
        client: httpx.Client | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.ca_bundle = ca_bundle
        self.client = client
        self._shared = _SharedClient(timeout_seconds, ca_bundle)

    def list_models(self, api_key: str) -> tuple[ModelOption, ...]:
        endpoint = f"{self.base_url}/models"
        try:
            client = self.client or self._shared.get()
            response = client.get(endpoint, headers={"Authorization": f"Bearer {api_key}"})
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as error:
            if error.response.status_code in {401, 403}:
                raise ModelConnectionError("The model service rejected the API key") from error
            raise ModelProviderError(
                f"The model catalog request failed ({error.response.status_code})"
            ) from error
        except (httpx.HTTPError, OSError) as error:
            reason = _connection_failure(error, self.ca_bundle)
            LOGGER.warning("Model catalog request failed: %s", reason)
            raise ModelProviderError(f"The model catalog is unavailable: {reason}") from error
        except (json.JSONDecodeError, ValueError) as error:
            raise ModelProviderError(
                "The model service returned an invalid model catalog"
            ) from error

        if isinstance(payload, dict) and isinstance(payload.get("data"), list):
            return self._openai_models(payload["data"])
        if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
            raise ModelProviderError("The model service returned an invalid model catalog")

        models: dict[str, ModelOption] = {}
        for item in payload["models"]:
            if not isinstance(item, dict) or not self._is_chat_model(item):
                continue
            names = item.get("name")
            if isinstance(names, str):
                names = [names]
            if not isinstance(names, list):
                continue
            display_name = item.get("model_name")
            for name in names:
                if not isinstance(name, str):
                    continue
                model_id = name.strip()
                if not model_id or len(model_id) > 200:
                    continue
                label = model_id
                if isinstance(display_name, str) and display_name.strip() and "::" in model_id:
                    label = f"{display_name.strip()} ({model_id.split('::', 1)[0]})"
                models.setdefault(model_id, ModelOption(model_id=model_id, label=label))
        if not models:
            raise ModelProviderError("The model service returned no chat-capable models")
        return tuple(
            sorted(models.values(), key=lambda option: (option.label.casefold(), option.model_id))
        )

    @staticmethod
    def _openai_models(items: list[Any]) -> tuple[ModelOption, ...]:
        # The OpenAI catalog shape, {"data": [{"id": ...}]}, does not say which
        # models can chat, so every listed model is offered.
        models: dict[str, ModelOption] = {}
        for item in items:
            model_id = item.get("id") if isinstance(item, dict) else None
            if isinstance(model_id, str) and model_id.strip() and len(model_id.strip()) <= 200:
                models.setdefault(
                    model_id.strip(), ModelOption(model_id=model_id.strip(), label=model_id.strip())
                )
        if not models:
            raise ModelProviderError("The model service returned no chat-capable models")
        return tuple(sorted(models.values(), key=lambda option: option.model_id.casefold()))

    @staticmethod
    def _is_chat_model(item: dict[str, Any]) -> bool:
        model_type = item.get("model_type")
        if isinstance(model_type, dict) and model_type.get("is_chat") is True:
            return True
        capabilities = item.get("capabilities")
        if isinstance(capabilities, str):
            return capabilities.casefold() == "chat"
        if isinstance(capabilities, list):
            return any(str(value).casefold() == "chat" for value in capabilities)
        return False


class QGenieStructuredResponseModel:
    """Make one schema-in-instructions QGENIE request and return a JSON object."""

    # These requests run in the background, and a long answer can take a model
    # several minutes to write.
    def __init__(
        self,
        *,
        timeout_seconds: float = 600,
        ca_bundle: str | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.ca_bundle = ca_bundle
        self.client = client
        self._shared = _SharedClient(timeout_seconds, ca_bundle)

    def respond(
        self,
        connection: _ModelConnection,
        *,
        instructions: str,
        input_value: dict[str, Any],
        schema: dict[str, Any],
        max_output_tokens: int,
    ) -> dict[str, Any]:
        body = {
            "model": connection.model,
            "instructions": (
                instructions.strip()
                + "\nReturn exactly one JSON object matching this schema, with no Markdown "
                "or surrounding prose. Use empty arrays when no item applies.\n"
                + json.dumps(schema, ensure_ascii=False)
            ),
            "input": json.dumps(input_value, ensure_ascii=False),
            "store": False,
            "max_output_tokens": max_output_tokens,
        }
        endpoint = f"{connection.base_url.rstrip('/')}/responses"
        payload: Any = None
        text: str | None = None
        try:
            client = self.client or self._shared.get()
            response = client.post(
                endpoint,
                headers={"Authorization": f"Bearer {connection.api_key}"},
                json=body,
            )
            response.raise_for_status()
            payload = response.json()
            text = _json_text(QGenieConversationModel._output_text(payload))
            output = json.loads(text)
            if not isinstance(output, dict):
                raise ValueError("structured response must be a JSON object")
            return output
        except httpx.HTTPStatusError as error:
            detail = _http_error_detail(error.response).replace(connection.api_key, "[REDACTED]")
            raise ModelProviderError(
                f"The model rejected the structured request ({error.response.status_code}): {detail}"
            ) from error
        except (httpx.HTTPError, OSError) as error:
            reason = _connection_failure(error, self.ca_bundle)
            LOGGER.warning("Structured model request failed: %s", reason)
            raise ModelProviderError(
                f"The model service is unavailable ({reason}). Retry the request."
            ) from error
        except (ValueError, TypeError, KeyError) as error:
            LOGGER.warning(
                "Invalid structured response from %s: %s",
                connection.model,
                _output_failure_summary(error, text),
            )
            if _cut_off(payload, text):
                raise ModelProviderError(
                    "The model's answer was cut off before it finished. "
                    "Retry or choose another model."
                ) from error
            raise ModelProviderError(
                "The model returned an invalid structured response. Retry or choose another model."
            ) from error


class QGenieConversationModel:
    """Call the QGENIE Responses endpoint and validate the bounded result."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 60,
        ca_bundle: str | None = None,
        client: httpx.Client | None = None,
    ):
        self.timeout_seconds = timeout_seconds
        self.ca_bundle = ca_bundle
        self.client = client
        self._shared = _SharedClient(timeout_seconds, ca_bundle)

    def propose(
        self,
        connection: _ModelConnection,
        context: ClarificationContext,
        input_value: ClarificationInput,
        candidates: tuple[ClarificationCandidate, ...],
    ) -> ClarificationProposal:
        allowed = {candidate.candidate_id: candidate for candidate in candidates}
        request = {
            "message": input_value.text,
            "suggestionsOnly": input_value.suggestions_only,
            "responseLanguage": self._response_language(input_value),
            "conversation": list(input_value.history[-12:]),
            "project": dict(context.path_config or {}),
            "currentIntent": dict(context.current_intent or {}),
            "repository": {
                "symbolCount": context.repository_catalog.get("symbol_count", 0),
                "exportedSymbolCount": context.repository_catalog.get("exported_symbol_count", 0),
                "languages": context.repository_catalog.get("languages", []),
            },
            "candidates": [
                {
                    "candidateId": candidate.candidate_id,
                    "label": candidate.label,
                    "reason": candidate.reason,
                    "testCalls": list(candidate.test_call_evidence[:1]),
                }
                for candidate in candidates
            ],
            # Retrieval re-admits a rejected header only when explicitly named
            # again. Do not also tell the model that this renewed target is banned.
            "rejectedCandidateIds": [
                candidate_id
                for candidate_id in input_value.rejected_candidate_ids
                if candidate_id not in allowed
            ],
        }
        # QGENIE backends ignore or reject Responses text.format inconsistently.
        # Keep the contract in instructions and validate locally for every model.
        body = {
            "model": connection.model,
            "instructions": (
                _INSTRUCTIONS
                + (
                    "\nThis turn is only for finding more suggestions. Return action=ask and "
                    "selectedCandidateIds=[]; do not select or add any headers.\n"
                    if input_value.suggestions_only
                    else ""
                )
                + f"\nRequired reply language: {self._response_language(input_value)}.\n"
                + f"Return at most {IntakeClarifier.MAX_CANDIDATES} candidateIds as clickable "
                "suggestions. The larger input candidate pool is evidence for your reasoning; "
                "do not copy the whole pool into the response.\n"
                + "\nReturn exactly one JSON object matching this schema, with no Markdown or "
                "surrounding prose. Put the user-facing reply in message. Use empty arrays when "
                "there are no candidate suggestions or selections.\n"
                + json.dumps(self._schema(input_value.suggestions_only), ensure_ascii=False)
            ),
            "input": json.dumps(request, ensure_ascii=False),
            "store": False,
            "max_output_tokens": 4096,  # Includes reasoning tokens on reasoning models.
        }
        endpoint = f"{connection.base_url.rstrip('/')}/responses"
        text: str | None = None
        try:
            client = self.client or self._shared.get()
            response = client.post(
                endpoint,
                headers={"Authorization": f"Bearer {connection.api_key}"},
                json=body,
            )
            response.raise_for_status()
            text = _json_text(self._output_text(response.json()))
            output_type = _SuggestionOutput if input_value.suggestions_only else _ConversationOutput
            output = output_type.model_validate_json(text)
        except httpx.HTTPStatusError as error:
            detail = _http_error_detail(error.response).replace(connection.api_key, "[REDACTED]")
            raise ModelConversationError(
                f"The model rejected the conversation request ({error.response.status_code}): "
                f"{detail}"
            ) from error
        except (httpx.HTTPError, OSError) as error:
            reason = _connection_failure(error, self.ca_bundle)
            LOGGER.warning("Conversation request failed: %s", reason)
            raise ModelConversationError(
                f"The model service is unavailable ({reason}). Retry the conversation."
            ) from error
        except (ValueError, TypeError, KeyError) as error:
            # Record only the failure shape: model text can quote repository content.
            LOGGER.warning(
                "Invalid conversation result from %s: %s",
                connection.model,
                _output_failure_summary(error, text),
            )
            raise ModelConversationError(
                "The model returned an invalid conversation result. Retry or choose another model."
            ) from error

        action = output.action
        message = output.message.strip()
        candidate_ids = tuple(dict.fromkeys(output.candidate_ids))
        if not message:
            raise ModelConversationError("The model returned an empty conversation message")
        if any(candidate_id not in allowed for candidate_id in candidate_ids):
            raise ModelConversationError(
                "The model referenced a header not found by repository discovery"
            )
        candidate_ids = candidate_ids[: IntakeClarifier.MAX_CANDIDATES]
        canonical = tuple(allowed[candidate_id] for candidate_id in candidate_ids)

        if action == "select_headers":
            selected_ids = tuple(dict.fromkeys(output.selected_candidate_ids))
            selected = tuple(allowed.get(candidate_id) for candidate_id in selected_ids)
            if not selected or any(candidate is None for candidate in selected):
                raise ModelConversationError(
                    "The model selected a header not found by repository discovery"
                )
            selected_candidates = tuple(
                candidate for candidate in selected if candidate is not None
            )
            header_paths = tuple(
                dict.fromkeys(
                    path for candidate in selected_candidates for path in candidate.draft.headers
                )
            )
            return ClarificationProposal(
                mode="model",
                candidates=selected_candidates,
                question=None,
                draft=replace(
                    selected_candidates[0].draft,
                    headers=header_paths,
                ),
                notice=message,
            )
        if action != "ask":
            raise ModelConversationError("The model returned an unsupported conversation action")
        return ClarificationProposal(
            mode="model",
            candidates=canonical,
            question=ClarificationQuestion(
                key=IntakeClarifier.QUESTION_KEY,
                prompt=message,
                option_ids=candidate_ids,
            ),
            draft=None,
        )

    @staticmethod
    def _response_language(input_value: ClarificationInput) -> str:
        user_text = [
            input_value.text,
            *(
                str(turn.get("text", ""))
                for turn in reversed(input_value.history)
                if turn.get("role") == "user"
            ),
        ]
        return (
            "Chinese"
            if any(re.search(r"[\u3400-\u9fff]", text) for text in user_text)
            else "English"
        )

    @staticmethod
    def _schema(suggestions_only: bool = False) -> dict[str, Any]:
        output_type = _SuggestionOutput if suggestions_only else _ConversationOutput
        return output_type.model_json_schema()

    @staticmethod
    def _output_text(payload: dict[str, Any]) -> str:
        if not isinstance(payload, dict):
            raise ModelConversationError("The model returned an invalid response")
        if isinstance(payload.get("output_text"), str):
            return str(payload["output_text"])
        # Some gateways split one message into several text parts; join them in order.
        parts = [
            str(content["text"])
            for item in payload.get("output") or []
            if isinstance(item, dict) and item.get("type") != "reasoning"
            for content in item.get("content") or []
            if isinstance(content, dict) and isinstance(content.get("text"), str)
        ]
        if parts:
            return "".join(parts)
        raise ModelConversationError("The model returned no output text")


class ConversationAgent:
    """Own per-session model credentials and one grounded Intake conversation interface."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        connection_ttl: timedelta = timedelta(hours=12),
        ca_bundle: str | None = None,
        catalog: ModelCatalog | None = None,
        model: ConversationModel | None = None,
        structured_model: StructuredResponseModel | None = None,
        clarifier: IntakeClarifier | None = None,
    ):
        # Without a URL the Intake still runs on repository evidence alone; only
        # connecting a model is refused.
        self.base_url = (base_url or "").strip().rstrip("/")
        self.provider = urlsplit(self.base_url).hostname or self.base_url
        self.connection_ttl = connection_ttl
        self.catalog = catalog or QGenieModelCatalog(
            base_url=self.base_url,
            ca_bundle=ca_bundle,
        )
        self.model = model or QGenieConversationModel(ca_bundle=ca_bundle)
        self.structured_model = structured_model or QGenieStructuredResponseModel(
            ca_bundle=ca_bundle
        )
        self.clarifier = clarifier or IntakeClarifier()
        self._connections: dict[str, _ModelConnection] = {}
        self._lock = threading.Lock()

    def available_models(self, api_key: str) -> tuple[ModelOption, ...]:
        self._require_base_url()
        secret = self._validate_api_key(api_key)
        return self.catalog.list_models(secret)

    def connect(
        self,
        owner_id: str,
        api_key: str,
        *,
        model: str,
    ) -> ModelConnectionStatus:
        self._require_base_url()
        secret = self._validate_api_key(api_key)
        selected_model = model.strip()
        if not selected_model or len(selected_model) > 200:
            raise ModelConnectionError("Select a model")
        available = {option.model_id for option in self.catalog.list_models(secret)}
        if selected_model not in available:
            raise ModelConnectionError("Select a model currently available from the model service")
        connection = _ModelConnection(
            api_key=secret,
            model=selected_model,
            base_url=self.base_url,
            expires_at=utc_now() + self.connection_ttl,
        )
        with self._lock:
            self._connections[owner_id] = connection
        return self.status(owner_id)

    def status(self, owner_id: str) -> ModelConnectionStatus:
        connection = self._get(owner_id)
        return ModelConnectionStatus(
            connected=connection is not None,
            model=connection.model if connection else "",
            base_url=connection.base_url if connection else self.base_url,
            expires_at=isoformat(connection.expires_at) if connection else None,
            provider=self.provider,
        )

    def disconnect(self, owner_id: str) -> ModelConnectionStatus:
        with self._lock:
            self._connections.pop(owner_id, None)
        return self.status(owner_id)

    def turn(
        self,
        owner_id: str,
        context: ClarificationContext,
        input_value: ClarificationInput,
    ) -> ClarificationProposal:
        deterministic = self.clarifier.propose(context, input_value)
        if deterministic.draft is not None:
            if input_value.suggestions_only:
                offered = deterministic.candidates[: self.clarifier.MAX_CANDIDATES]
                return replace(
                    deterministic,
                    draft=None,
                    candidates=offered,
                    question=ClarificationQuestion(
                        key=self.clarifier.QUESTION_KEY,
                        prompt="Select any of these headers to add to your scope.",
                        option_ids=tuple(item.candidate_id for item in offered),
                    ),
                )
            return deterministic
        if self._is_header_reference_question(deterministic):
            # An explicit header name that is ambiguous or missing has a repository-backed
            # answer; the model must not pick one of the same-name paths for the user.
            return deterministic
        connection = self._get(owner_id)
        if connection is None:
            return deterministic
        bounded_input = replace(input_value, history=input_value.history[-12:])
        return self.model.propose(
            connection,
            context,
            bounded_input,
            self.clarifier.model_candidates(context, bounded_input),
        )

    def structured_response(
        self,
        owner_id: str,
        *,
        instructions: str,
        input_value: dict[str, Any],
        schema: dict[str, Any],
        max_output_tokens: int = 8000,
    ) -> tuple[dict[str, Any], str]:
        connection = self._get(owner_id)
        if connection is None:
            raise ModelConnectionRequiredError(
                "Connect a model before requesting AI test suggestions"
            )
        if (
            not instructions.strip()
            or not isinstance(input_value, dict)
            or not isinstance(schema, dict)
            or max_output_tokens < 1
            or max_output_tokens > 16000
        ):
            raise ModelConversationError("Invalid structured model request")
        result = self.structured_model.respond(
            connection,
            instructions=instructions,
            input_value=input_value,
            schema=schema,
            max_output_tokens=max_output_tokens,
        )
        return result, connection.model

    def close(self) -> None:
        with self._lock:
            self._connections.clear()

    @staticmethod
    def _is_header_reference_question(proposal: ClarificationProposal) -> bool:
        return (
            proposal.mode == "conversation"
            and proposal.question is not None
            and proposal.question.key == IntakeClarifier.QUESTION_KEY
        )

    def _get(self, owner_id: str) -> _ModelConnection | None:
        with self._lock:
            connection = self._connections.get(owner_id)
            if connection and connection.expires_at <= utc_now():
                del self._connections[owner_id]
                return None
            return connection

    def _require_base_url(self) -> None:
        if not self.base_url:
            raise ModelConnectionError(MODEL_SERVICE_URL_MISSING)

    @staticmethod
    def _validate_api_key(value: str) -> str:
        secret = value.strip()
        if (
            len(secret) < 8
            or len(secret) > 4096
            or any(character.isspace() for character in secret)
        ):
            raise ModelConnectionError("Enter a valid API key")
        return secret
