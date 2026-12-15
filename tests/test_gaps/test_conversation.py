# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import unittest

from codecoverage_agent.errors import (
    ModelConnectionRequiredError,
    ModelConversationError,
)
from codecoverage_agent.intake import ConversationAgent, ModelOption
from tests.support import MODEL_SERVICE_URL


class Catalog:
    def list_models(self, api_key):
        self.api_key = api_key
        return (ModelOption(model_id="gap-model", label="Gap model"),)


class StructuredModel:
    def __init__(self):
        self.calls = []

    def respond(
        self,
        connection,
        *,
        instructions,
        input_value,
        schema,
        max_output_tokens,
    ):
        self.calls.append(
            (
                connection,
                instructions,
                input_value,
                schema,
                max_output_tokens,
            )
        )
        return {"ok": True}


class StructuredConversationTests(unittest.TestCase):
    def test_reuses_session_secret_and_model_without_exposing_them_in_result(self):
        model = StructuredModel()
        agent = ConversationAgent(
            base_url=MODEL_SERVICE_URL,
            catalog=Catalog(),
            structured_model=model,
        )
        agent.connect("owner", "private-key", model="gap-model")
        result, model_id = agent.structured_response(
            "owner",
            instructions="Return a test object",
            input_value={"source": "bounded"},
            schema={"type": "object"},
            max_output_tokens=2000,
        )
        self.assertEqual({"ok": True}, result)
        self.assertEqual("gap-model", model_id)
        connection, instructions, value, schema, tokens = model.calls[0]
        self.assertEqual("private-key", connection.api_key)
        self.assertEqual("gap-model", connection.model)
        self.assertEqual("Return a test object", instructions)
        self.assertEqual({"source": "bounded"}, value)
        self.assertEqual({"type": "object"}, schema)
        self.assertEqual(2000, tokens)

    def test_requires_connection_and_bounds_request(self):
        agent = ConversationAgent(
            base_url=MODEL_SERVICE_URL,
            catalog=Catalog(),
            structured_model=StructuredModel(),
        )
        with self.assertRaises(ModelConnectionRequiredError):
            agent.structured_response(
                "owner",
                instructions="x",
                input_value={},
                schema={},
            )
        agent.connect("owner", "private-key", model="gap-model")
        for request in (
            {"instructions": "", "input_value": {}, "schema": {}},
            {"instructions": "x", "input_value": [], "schema": {}},
            {
                "instructions": "x",
                "input_value": {},
                "schema": [],
            },
        ):
            with self.subTest(request=request), self.assertRaises(ModelConversationError):
                agent.structured_response("owner", **request)
        with self.assertRaises(ModelConversationError):
            agent.structured_response(
                "owner",
                instructions="x",
                input_value={},
                schema={},
                max_output_tokens=16001,
            )
