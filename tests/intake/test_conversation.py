# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import json
import unittest
from unittest.mock import ANY, Mock, patch

import httpx

from codecoverage_agent.errors import (
    ModelConnectionError,
    ModelConversationError,
    ModelProviderError,
)
from codecoverage_agent.intake import (
    ClarificationContext,
    ClarificationInput,
    ClarificationProposal,
    ClarificationQuestion,
    ConversationAgent,
    ModelOption,
    QGenieConversationModel,
    QGenieModelCatalog,
)
from codecoverage_agent.memory import MemoryContext
from tests.support import MODEL_SERVICE_URL


def context() -> ClarificationContext:
    return ClarificationContext(
        repository_catalog={
            "symbol_count": 24,
            "exported_symbol_count": 12,
            "languages": ["C"],
            "header_candidates": [
                {
                    "candidate_id": "header:include/example_api.h",
                    "label": "include/example_api.h",
                    "path": "include/example_api.h",
                    "source": "header",
                    "evidence_count": 2,
                    "api_node_ids": ["node-open", "node-close"],
                },
                {
                    "candidate_id": "header:include/other_api.h",
                    "label": "include/other_api.h",
                    "path": "include/other_api.h",
                    "source": "header",
                    "evidence_count": 1,
                    "api_node_ids": ["node-other"],
                },
            ],
        },
        memory_context=MemoryContext(reducer_version="test"),
        path_config={"product_paths": ["src"], "test_paths": ["tests"]},
    )


class FakeConversationModel:
    def __init__(self) -> None:
        self.calls = []

    def propose(self, connection, clarification_context, input_value, candidates):
        self.calls.append((connection, clarification_context, input_value, candidates))
        return ClarificationProposal(
            mode="model",
            candidates=(),
            question=ClarificationQuestion(
                key="agent-follow-up",
                prompt="Which product header defines the API surface for these tests?",
            ),
            draft=None,
        )


class FakeModelCatalog:
    def __init__(self, *model_ids: str) -> None:
        self.options = tuple(ModelOption(model_id=value, label=value) for value in model_ids)
        self.calls: list[str] = []

    def list_models(self, api_key: str) -> tuple[ModelOption, ...]:
        self.calls.append(api_key)
        return self.options


class ConversationAgentTests(unittest.TestCase):
    def test_model_receives_call_evidence_beyond_the_five_display_shortcuts(self) -> None:
        from tests.intake.test_header_relevance import header

        evidence = {
            "api": "Target_open",
            "api_node_id": "node-open",
            "distance": 1,
            "test_file": "tests/target.cpp",
            "path": [],
            "omitted_nodes": 0,
        }
        value = ClarificationContext(
            repository_catalog={
                "header_candidates": [
                    header(f"include/target{i}.h", test_call_evidence=[evidence]) for i in range(8)
                ]
            },
            memory_context=MemoryContext(reducer_version="test"),
        )
        suggested_ids = ["header:include/target7.h"]

        def respond(request):
            body = json.loads(request.content)
            payload = json.loads(body["input"])
            self.assertEqual(8, len(payload["candidates"]))
            self.assertEqual([evidence], payload["candidates"][0]["testCalls"])
            self.assertEqual("English", payload["responseLanguage"])
            self.assertIn("Required reply language: English", body["instructions"])
            self.assertIn('"maxItems": 5', body["instructions"])
            self.assertEqual([], payload["rejectedCandidateIds"])
            return httpx.Response(
                200,
                json={
                    "output_text": json.dumps(
                        {
                            "action": "ask",
                            "message": "Do you mean Target?",
                            "candidateIds": suggested_ids,
                            "selectedCandidateIds": [],
                        }
                    )
                },
            )

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            agent = ConversationAgent(
                base_url=MODEL_SERVICE_URL,
                catalog=FakeModelCatalog("test-model"),
                model=QGenieConversationModel(client=client),
            )
            agent.connect("guest", "test-secret", model="test-model")
            result = agent.turn(
                "guest",
                value,
                ClarificationInput(
                    text="target7", rejected_candidate_ids=("header:include/target7.h",)
                ),
            )
            self.assertEqual("include/target7.h", result.candidates[0].label)
            suggested_ids[:] = [f"header:include/target{i}.h" for i in range(6)]
            trimmed = agent.turn("guest", value, ClarificationInput(text="Target"))
            self.assertEqual(tuple(suggested_ids[:5]), trimmed.question.option_ids)
            suggested_ids[:] = [*suggested_ids, "header:include/invented.h"]
            with self.assertRaises(ModelConversationError):
                agent.turn("guest", value, ClarificationInput(text="Target"))
            agent.close()

    def test_code_identifier_after_chinese_message_keeps_chinese_language(self) -> None:
        self.assertEqual(
            "Chinese",
            QGenieConversationModel._response_language(
                ClarificationInput(
                    text="netsocket",
                    history=(
                        {"role": "user", "text": "我想找通信接口"},
                        {"role": "agent", "text": "Which header?"},
                    ),
                )
            ),
        )

    def test_suggestion_request_cannot_select_a_scope(self) -> None:
        action = "select_headers"

        def respond(request):
            body = json.loads(request.content)
            self.assertTrue(json.loads(body["input"])["suggestionsOnly"])
            self.assertIn('"maxItems": 0', body["instructions"])
            return httpx.Response(
                200,
                json={
                    "output_text": json.dumps(
                        {
                            "action": action,
                            "message": "Another header to consider.",
                            "candidateIds": ["header:include/example_api.h"],
                            "selectedCandidateIds": ["header:include/example_api.h"]
                            if action == "select_headers"
                            else [],
                        }
                    )
                },
            )

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            agent = ConversationAgent(
                base_url=MODEL_SERVICE_URL,
                catalog=FakeModelCatalog("test-model"),
                model=QGenieConversationModel(client=client),
            )
            agent.connect("guest", "test-key", model="test-model")
            with self.assertRaises(ModelConversationError):
                agent.turn(
                    "guest", context(), ClarificationInput(text="Example", suggestions_only=True)
                )
            action = "ask"
            proposal = agent.turn(
                "guest", context(), ClarificationInput(text="Example", suggestions_only=True)
            )
            self.assertIsNone(proposal.draft)
            self.assertEqual("target-headers", proposal.question.key)
            direct = agent.turn(
                "guest", context(), ClarificationInput(text="example_api.h", suggestions_only=True)
            )
            self.assertIsNone(direct.draft)
            self.assertEqual(1, len(direct.candidates))
            agent.close()

    def test_connection_is_session_scoped_and_status_never_exposes_the_key(self) -> None:
        catalog = FakeModelCatalog("test-model")
        agent = ConversationAgent(base_url=MODEL_SERVICE_URL, catalog=catalog)

        disconnected = agent.status("guest-a")
        connected = agent.connect(
            "guest-a",
            "sk-session-secret",
            model="test-model",
        )

        self.assertFalse(disconnected.connected)
        self.assertTrue(connected.connected)
        self.assertEqual(MODEL_SERVICE_URL, connected.base_url)
        self.assertFalse(agent.status("guest-b").connected)
        self.assertNotIn("sk-session-secret", repr(connected))
        self.assertEqual(["sk-session-secret"], catalog.calls)
        self.assertFalse(agent.disconnect("guest-a").connected)

    def test_connection_rejects_a_model_absent_from_the_live_catalog(self) -> None:
        agent = ConversationAgent(
            base_url=MODEL_SERVICE_URL, catalog=FakeModelCatalog("available-model")
        )

        with self.assertRaisesRegex(ModelConnectionError, "currently available"):
            agent.connect("guest-a", "sk-session-secret", model="stale-model")

        self.assertFalse(agent.status("guest-a").connected)

    def test_qgenie_catalog_preserves_callable_names_and_filters_non_chat_models(self) -> None:
        observed = {}

        def respond(request: httpx.Request) -> httpx.Response:
            observed["url"] = str(request.url)
            observed["authorization"] = request.headers["Authorization"]
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": ["azure::zeta", "other::zeta"],
                            "model_name": "zeta",
                            "capabilities": "chat",
                            "model_type": {"is_chat": True},
                        },
                        {
                            "name": "embedding",
                            "model_name": "embedding-model",
                            "capabilities": "embedding",
                            "model_type": {"is_chat": False},
                        },
                        {
                            "name": "provider::Alpha",
                            "model_name": "Alpha",
                            "capabilities": ["completion", "chat"],
                            "model_type": {},
                        },
                        {
                            "name": ["azure::zeta"],
                            "model_name": "zeta",
                            "capabilities": "chat",
                            "model_type": {"is_chat": True},
                        },
                    ]
                },
            )

        client = httpx.Client(transport=httpx.MockTransport(respond))
        self.addCleanup(client.close)
        catalog = QGenieModelCatalog(base_url=MODEL_SERVICE_URL, client=client)

        options = catalog.list_models("qgenie-session-secret")

        self.assertEqual(
            ["provider::Alpha", "azure::zeta", "other::zeta"],
            [option.model_id for option in options],
        )
        self.assertEqual(f"{MODEL_SERVICE_URL}/models", observed["url"])
        self.assertEqual("Bearer qgenie-session-secret", observed["authorization"])

    def test_qgenie_catalog_reports_authentication_and_malformed_payloads_safely(self) -> None:
        secret = "qgenie-session-secret"

        def reject(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": {"message": secret}})

        rejected_client = httpx.Client(transport=httpx.MockTransport(reject))
        self.addCleanup(rejected_client.close)
        with self.assertRaises(ModelConnectionError) as rejected:
            QGenieModelCatalog(base_url=MODEL_SERVICE_URL, client=rejected_client).list_models(
                secret
            )
        self.assertNotIn(secret, str(rejected.exception))

        malformed_client = httpx.Client(
            transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={"items": []}))
        )
        self.addCleanup(malformed_client.close)
        with self.assertRaisesRegex(ModelProviderError, "invalid model catalog"):
            QGenieModelCatalog(base_url=MODEL_SERVICE_URL, client=malformed_client).list_models(
                secret
            )

    @patch("codecoverage_agent.intake.conversation.httpx.Client")
    @patch("codecoverage_agent.intake.conversation.ssl.create_default_context")
    def test_qgenie_catalog_adds_a_private_ca_to_default_tls_trust(
        self,
        create_default_context: Mock,
        client_class: Mock,
    ) -> None:
        ssl_context = create_default_context.return_value
        client = client_class.return_value
        client.get.return_value.json.return_value = {
            "models": [
                {
                    "name": ["test-model"],
                    "model_name": "test-model",
                    "capabilities": "chat",
                    "model_type": {"is_chat": True},
                }
            ]
        }

        catalog = QGenieModelCatalog(
            base_url=MODEL_SERVICE_URL,
            ca_bundle="/etc/codecoverage-agent/certs/qgenie-ca-bundle.pem",
        )
        options = catalog.list_models("qgenie-session-secret")
        catalog.list_models("another-session-secret")

        self.assertEqual(["test-model"], [option.model_id for option in options])
        create_default_context.assert_called_once_with()
        ssl_context.load_verify_locations.assert_called_once_with(
            cafile="/etc/codecoverage-agent/certs/qgenie-ca-bundle.pem"
        )
        # One pooled client serves both requests; each carries its own key.
        client_class.assert_called_once_with(
            timeout=httpx.Timeout(20, connect=15), verify=ssl_context, cookies=ANY
        )
        self.assertEqual(
            ["Bearer qgenie-session-secret", "Bearer another-session-secret"],
            [call.kwargs["headers"]["Authorization"] for call in client.get.call_args_list],
        )

    def test_catalog_selection_reaches_responses_with_the_full_callable_model_name(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/models"):
                return httpx.Response(
                    200,
                    json={
                        "models": [
                            {
                                "name": ["anthropic::claude-4-5-sonnet"],
                                "model_name": "claude-4-5-sonnet",
                                "capabilities": ["chat"],
                            }
                        ]
                    },
                )
            body = json.loads(request.content)
            if body["model"] != "anthropic::claude-4-5-sonnet":
                return httpx.Response(404, json={"error": {"message": "Invalid Model name"}})
            return httpx.Response(
                200,
                json={
                    "output_text": json.dumps(
                        {
                            "action": "ask",
                            "message": "Which public header?",
                            "candidateIds": [],
                            "selectedCandidateIds": [],
                        }
                    )
                },
            )

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            agent = ConversationAgent(
                base_url=MODEL_SERVICE_URL,
                catalog=QGenieModelCatalog(base_url=MODEL_SERVICE_URL, client=client),
                model=QGenieConversationModel(client=client),
            )
            self.addCleanup(agent.close)
            option = agent.available_models("qgenie-session-secret")[0]
            agent.connect("guest-a", "qgenie-session-secret", model=option.model_id)
            proposal = agent.turn(
                "guest-a", context(), ClarificationInput(text="Clarify API scope")
            )
            self.assertEqual("model", proposal.mode)
            self.assertEqual("Which public header?", proposal.question.prompt)

    def test_response_contract_is_in_instructions_when_provider_ignores_text_format(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            self.assertNotIn("text", body)
            instructions = body["instructions"]
            self.assertIn("JSON object", instructions)
            for field in ("action", "message", "candidateIds", "selectedCandidateIds"):
                self.assertIn(field, instructions)
            return httpx.Response(
                200,
                json={
                    "output_text": json.dumps(
                        {
                            "action": "ask",
                            "message": "Which public header?",
                            "candidateIds": [],
                            "selectedCandidateIds": [],
                        }
                    )
                },
            )

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            agent = ConversationAgent(
                base_url=MODEL_SERVICE_URL,
                catalog=FakeModelCatalog("test-model"),
                model=QGenieConversationModel(client=client),
            )
            self.addCleanup(agent.close)
            agent.connect("guest-a", "qgenie-session-secret", model="test-model")
            self.assertEqual(
                "model",
                agent.turn("guest-a", context(), ClarificationInput(text="Clarify API scope")).mode,
            )

    def test_catalog_does_not_invent_callable_names_from_display_metadata(self) -> None:
        for name in (None, [], [None, 12, " "], {"route": "model"}):
            with self.subTest(name=name):
                with httpx.Client(
                    transport=httpx.MockTransport(
                        lambda request: httpx.Response(
                            200,
                            json={
                                "models": [
                                    {
                                        "name": name,
                                        "model_name": "display-only",
                                        "capabilities": ["chat"],
                                    }
                                ]
                            },
                        )
                    )
                ) as client:
                    with self.assertRaises(ModelProviderError):
                        QGenieModelCatalog(base_url=MODEL_SERVICE_URL, client=client).list_models(
                            "qgenie-session-secret"
                        )

    def test_malformed_structured_model_output_is_rejected(self) -> None:
        for result in (
            {"action": "ask", "message": "Which header?"},
            {"action": "ask", "message": 42, "candidateIds": [], "selectedCandidateIds": []},
            {
                "action": "ask",
                "message": "Which header?",
                "candidateIds": [],
                "selectedCandidateIds": [],
                "extra": True,
            },
        ):
            with self.subTest(result=result):
                with httpx.Client(
                    transport=httpx.MockTransport(
                        lambda request: httpx.Response(
                            200,
                            json={"output_text": json.dumps(result)},
                        )
                    )
                ) as client:
                    agent = ConversationAgent(
                        base_url=MODEL_SERVICE_URL,
                        catalog=FakeModelCatalog("test-model"),
                        model=QGenieConversationModel(client=client),
                    )
                    self.addCleanup(agent.close)
                    agent.connect("guest-a", "qgenie-session-secret", model="test-model")
                    with self.assertRaises(ModelConversationError):
                        agent.turn(
                            "guest-a", context(), ClarificationInput(text="Clarify API scope")
                        )

    def test_invalid_output_log_names_the_field_without_echoing_model_text(self) -> None:
        text = json.dumps({"action": "ask", "message": "SECRET_SOURCE_LINE", "candidateIds": []})
        with httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"output_text": text})
            )
        ) as client:
            agent = ConversationAgent(
                base_url=MODEL_SERVICE_URL,
                catalog=FakeModelCatalog("test-model"),
                model=QGenieConversationModel(client=client),
            )
            self.addCleanup(agent.close)
            agent.connect("guest-a", "qgenie-session-secret", model="test-model")
            with self.assertLogs("codecoverage_agent.intake.conversation", "WARNING") as logs:
                with self.assertRaises(ModelConversationError):
                    agent.turn("guest-a", context(), ClarificationInput(text="Clarify API scope"))
        output = "\n".join(logs.output)
        self.assertIn("selectedCandidateIds: missing", output)
        self.assertNotIn("SECRET_SOURCE_LINE", output)
        self.assertNotIn("qgenie-session-secret", output)

    def test_split_or_brace_dropped_output_is_reassembled(self) -> None:
        result = json.dumps(
            {
                "action": "ask",
                "message": "Which header?",
                "candidateIds": [],
                "selectedCandidateIds": [],
            }
        )
        split = {
            "output": [
                {"type": "reasoning", "content": [{"type": "reasoning_text", "text": "think"}]},
                {
                    "type": "message",
                    "content": [
                        {"type": "output_text", "text": result[:1]},
                        {"type": "output_text", "text": result[1:]},
                    ],
                },
            ]
        }
        for payload in (split, {"output_text": result[1:]}):
            with self.subTest(payload=payload):
                with httpx.Client(
                    transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
                ) as client:
                    agent = ConversationAgent(
                        base_url=MODEL_SERVICE_URL,
                        catalog=FakeModelCatalog("test-model"),
                        model=QGenieConversationModel(client=client),
                    )
                    self.addCleanup(agent.close)
                    agent.connect("guest-a", "qgenie-session-secret", model="test-model")
                    proposal = agent.turn(
                        "guest-a", context(), ClarificationInput(text="Clarify API scope")
                    )
                    self.assertEqual("Which header?", proposal.question.prompt)

    def test_one_json_object_is_validated_after_a_fence_or_leading_prose(self) -> None:
        result = json.dumps(
            {
                "action": "ask",
                "message": "Which header?",
                "candidateIds": [],
                "selectedCandidateIds": [],
            }
        )
        for text, valid in (
            (f"```json\n{result}\n```", True),
            (f"Here is the result:\n{result}", True),
            (f"Here is the result:\n{result}\nThanks.", False),
            (f"Two objects: {result}\n{result}", False),
        ):
            with self.subTest(text=text):
                with httpx.Client(
                    transport=httpx.MockTransport(
                        lambda request: httpx.Response(200, json={"output_text": text})
                    )
                ) as client:
                    agent = ConversationAgent(
                        base_url=MODEL_SERVICE_URL,
                        catalog=FakeModelCatalog("test-model"),
                        model=QGenieConversationModel(client=client),
                    )
                    self.addCleanup(agent.close)
                    agent.connect("guest-a", "qgenie-session-secret", model="test-model")
                    if valid:
                        self.assertEqual(
                            "Which header?",
                            agent.turn(
                                "guest-a", context(), ClarificationInput(text="Clarify API scope")
                            ).question.prompt,
                        )
                    else:
                        with self.assertRaises(ModelConversationError):
                            agent.turn(
                                "guest-a", context(), ClarificationInput(text="Clarify API scope")
                            )

    def test_conversation_agent_applies_the_same_private_ca_to_every_qgenie_client(self) -> None:
        agent = ConversationAgent(
            base_url=MODEL_SERVICE_URL,
            ca_bundle="/etc/codecoverage-agent/certs/qgenie-ca-bundle.pem",
        )

        self.assertEqual(
            "/etc/codecoverage-agent/certs/qgenie-ca-bundle.pem",
            agent.catalog.ca_bundle,
        )
        self.assertEqual(
            "/etc/codecoverage-agent/certs/qgenie-ca-bundle.pem",
            agent.model.ca_bundle,
        )
        self.assertEqual(
            "/etc/codecoverage-agent/certs/qgenie-ca-bundle.pem",
            agent.structured_model.ca_bundle,
        )

    def test_connected_conversation_uses_the_model_with_bounded_history(self) -> None:
        model = FakeConversationModel()
        agent = ConversationAgent(
            base_url=MODEL_SERVICE_URL, catalog=FakeModelCatalog("test-model"), model=model
        )
        agent.connect("guest-a", "sk-session-secret", model="test-model")
        history = tuple(
            {"role": "user" if index % 2 else "agent", "text": f"turn {index}"}
            for index in range(20)
        )

        proposal = agent.turn(
            "guest-a",
            context(),
            ClarificationInput(
                text="这些候选都不对，测试目录对应哪些产品 API？",
                history=history,
            ),
        )

        self.assertEqual("model", proposal.mode)
        self.assertEqual("agent-follow-up", proposal.question.key)
        self.assertEqual(1, len(model.calls))
        self.assertEqual("sk-session-secret", model.calls[0][0].api_key)
        self.assertEqual(history[-12:], model.calls[0][2].history)

    def test_without_connection_the_grounded_deterministic_flow_remains_available(self) -> None:
        model = FakeConversationModel()
        agent = ConversationAgent(base_url=MODEL_SERVICE_URL, model=model)

        proposal = agent.turn(
            "guest-a",
            context(),
            ClarificationInput(text="Analyze Example"),
        )

        self.assertEqual("deterministic", proposal.mode)
        self.assertEqual("target-headers", proposal.question.key)
        self.assertEqual([], model.calls)

    def test_qgenie_conversation_model_only_returns_grounded_candidates(self) -> None:
        observed = {}

        def respond(request: httpx.Request) -> httpx.Response:
            observed["authorization"] = request.headers["Authorization"]
            observed["body"] = request.read().decode("utf-8")
            return httpx.Response(
                200,
                json={
                    "output_text": (
                        '{"action":"ask","message":"Which API surface do you mean?",'
                        '"candidateIds":["header:include/example_api.h"],'
                        '"selectedCandidateIds":[]}'
                    )
                },
            )

        client = httpx.Client(transport=httpx.MockTransport(respond))
        self.addCleanup(client.close)
        agent = ConversationAgent(
            base_url=MODEL_SERVICE_URL,
            catalog=FakeModelCatalog("test-model"),
            model=QGenieConversationModel(client=client),
        )
        agent.connect("guest-a", "sk-session-secret", model="test-model")

        proposal = agent.turn(
            "guest-a",
            context(),
            ClarificationInput(text="Clarify Example"),
        )

        self.assertEqual("model", proposal.mode)
        self.assertEqual(
            ["include/example_api.h"],
            [item.label for item in proposal.candidates],
        )
        self.assertEqual("Bearer sk-session-secret", observed["authorization"])
        self.assertIn('"store":false', observed["body"].replace(" ", ""))

    def test_qgenie_conversation_model_can_select_multiple_grounded_headers(self) -> None:
        def respond(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "output_text": (
                        '{"action":"select_headers","message":"Use both public headers.",'
                        '"candidateIds":[],"selectedCandidateIds":['
                        '"header:include/example_api.h","header:include/other_api.h"]}'
                    )
                },
            )

        client = httpx.Client(transport=httpx.MockTransport(respond))
        self.addCleanup(client.close)
        agent = ConversationAgent(
            base_url=MODEL_SERVICE_URL,
            catalog=FakeModelCatalog("test-model"),
            model=QGenieConversationModel(client=client),
        )
        agent.connect("guest-a", "sk-session-secret", model="test-model")

        proposal = agent.turn(
            "guest-a",
            context(),
            ClarificationInput(text="Use Example and Other headers"),
        )

        self.assertIsNone(proposal.question)
        self.assertEqual(
            ("include/example_api.h", "include/other_api.h"),
            proposal.draft.headers,
        )


if __name__ == "__main__":
    unittest.main()
