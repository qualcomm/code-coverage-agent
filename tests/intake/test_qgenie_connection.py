# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import io
import json
import os
import shutil
import ssl
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import certifi
import httpx
import pytest

from codecoverage_agent.cli import main
from codecoverage_agent.errors import (
    ModelConnectionError,
    ModelConversationError,
    ModelProviderError,
)
from codecoverage_agent.intake import (
    ClarificationInput,
    ConversationAgent,
    QGenieConversationModel,
    QGenieModelCatalog,
)
from codecoverage_agent.intake.conversation import (
    QGenieStructuredResponseModel,
    _ModelConnection,
    _no_cookies,
    check_qgenie_connection,
)
from codecoverage_agent.serialization import utc_now
from tests.support import MODEL_SERVICE_URL

from .test_conversation import context

SECRET = "qgenie-session-secret"


def _failing_client(error: Exception) -> httpx.Client:
    def fail(_request: httpx.Request) -> httpx.Response:
        raise error

    return httpx.Client(transport=httpx.MockTransport(fail))


def _verify_failure() -> httpx.ConnectError:
    error = httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate")
    error.__cause__ = ssl.SSLCertVerificationError("certificate verify failed")
    return error


@pytest.mark.parametrize(
    ("error", "ca_bundle", "expected"),
    [
        (_verify_failure(), None, "QGENIE_CA_BUNDLE is not set"),
        (_verify_failure(), "/certs/other.pem", "does not contain the issuing root CA"),
        (httpx.ConnectTimeout("timed out"), None, "check the network path"),
        (httpx.ReadTimeout("timed out"), None, "did not finish answering in time"),
        (
            httpx.ConnectError("Name or service not known"),
            None,
            "cannot connect to the model service",
        ),
    ],
)
def test_catalog_failure_names_the_transport_cause_without_the_key(
    error: Exception, ca_bundle: str | None, expected: str, caplog: pytest.LogCaptureFixture
) -> None:
    catalog = QGenieModelCatalog(
        base_url=MODEL_SERVICE_URL, client=_failing_client(error), ca_bundle=ca_bundle
    )

    with pytest.raises(ModelProviderError) as raised:
        catalog.list_models(SECRET)

    assert str(raised.value).startswith("The model catalog is unavailable: ")
    assert expected in str(raised.value)
    assert expected in caplog.text
    assert SECRET not in str(raised.value) + caplog.text


def test_unreadable_ca_bundle_is_reported_as_a_configuration_error(tmp_path: Path) -> None:
    invalid = tmp_path / "not-a-certificate.pem"
    invalid.write_text("not a certificate\n", encoding="utf-8")

    for path in (str(invalid), str(tmp_path / "missing.pem")):
        with pytest.raises(ModelProviderError, match="cannot be read as a PEM"):
            QGenieModelCatalog(base_url=MODEL_SERVICE_URL, ca_bundle=path).list_models(SECRET)
        assert check_qgenie_connection(base_url=MODEL_SERVICE_URL, ca_bundle=path)["ok"] is False


def test_the_shared_client_is_built_once_and_only_after_the_bundle_is_readable(
    tmp_path: Path,
) -> None:
    bundle = tmp_path / "bundle.pem"
    catalog = QGenieModelCatalog(base_url=MODEL_SERVICE_URL, ca_bundle=str(bundle))
    with pytest.raises(ModelProviderError, match="cannot be read as a PEM"):
        catalog.list_models(SECRET)

    shutil.copyfile(certifi.where(), bundle)
    client = catalog._shared.get()
    try:
        assert catalog._shared.get() is client
    finally:
        client.close()


def test_shared_clients_never_carry_cookies_between_users() -> None:
    seen: list[str | None] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, headers={"set-cookie": "session=first-user; Path=/"})

    with httpx.Client(transport=httpx.MockTransport(respond), cookies=_no_cookies()) as client:
        client.get(f"{MODEL_SERVICE_URL}/models")
        client.get(f"{MODEL_SERVICE_URL}/models")

    assert seen == [None, None]


def test_conversation_failure_names_the_transport_cause() -> None:
    model = QGenieConversationModel(client=_failing_client(_verify_failure()))
    connection = _ModelConnection(SECRET, "provider::model", MODEL_SERVICE_URL, utc_now())

    with pytest.raises(ModelConversationError, match="certificate verification failed") as raised:
        model.propose(connection, context(), ClarificationInput(text="Target"), ())
    assert SECRET not in str(raised.value)


def _structured(model: QGenieStructuredResponseModel) -> dict[str, object]:
    connection = _ModelConnection(SECRET, "provider::model", MODEL_SERVICE_URL, utc_now())
    return model.respond(
        connection, instructions="Answer.", input_value={}, schema={}, max_output_tokens=10
    )


def test_structured_failure_names_the_transport_cause(caplog: pytest.LogCaptureFixture) -> None:
    model = QGenieStructuredResponseModel(client=_failing_client(_verify_failure()))

    with pytest.raises(ModelProviderError, match="certificate verification failed") as raised:
        _structured(model)
    assert "certificate verification failed" in caplog.text
    assert SECRET not in str(raised.value) + caplog.text


@pytest.mark.parametrize(
    "text", ['```json\n{"ok": true}\n```', '"ok": true}', 'Here it is: {"ok": true}']
)
def test_structured_replies_accept_fenced_or_wrapped_json(text: str) -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"output_text": text}))
    )
    assert _structured(QGenieStructuredResponseModel(client=client)) == {"ok": True}


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"output_text": '{"ok": tr'}, "was cut off"),
        (
            {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output_text": "",
            },
            "was cut off",
        ),
        ({"output_text": "not json"}, "invalid structured response"),
    ],
)
def test_a_cut_off_answer_is_reported_apart_from_a_malformed_one(
    payload: dict[str, object], expected: str
) -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    )
    with pytest.raises(ModelProviderError, match=expected):
        _structured(QGenieStructuredResponseModel(client=client))


def test_the_structured_model_reuses_one_pooled_client() -> None:
    model = QGenieStructuredResponseModel()
    client = model._shared.get()
    try:
        assert model._shared.get() is client
    finally:
        client.close()


def test_structured_requests_wait_minutes_for_an_answer_but_connect_fast() -> None:
    client = QGenieStructuredResponseModel()._shared.get()
    try:
        assert client.timeout.read == 600
        assert client.timeout.connect == 15
    finally:
        client.close()


@pytest.mark.parametrize(("status", "ok"), [(401, True), (403, True), (200, True), (502, False)])
def test_keyless_check_accepts_only_an_authentication_refusal_or_success(
    status: int, ok: bool
) -> None:
    observed: dict[str, object] = {}

    def respond(request: httpx.Request) -> httpx.Response:
        observed["authorization"] = request.headers.get("authorization")
        return httpx.Response(status)

    client = httpx.Client(transport=httpx.MockTransport(respond))
    result = check_qgenie_connection(base_url=MODEL_SERVICE_URL, client=client)

    assert result["ok"] is ok
    assert result["status"] == status
    assert observed["authorization"] is None


def test_keyless_check_reports_a_missing_ca() -> None:
    result = check_qgenie_connection(
        base_url=MODEL_SERVICE_URL, client=_failing_client(_verify_failure())
    )

    assert result["ok"] is False
    assert "QGENIE_CA_BUNDLE is not set" in result["reason"]


def test_check_qgenie_cli_uses_the_environment_ca_and_exit_code() -> None:
    with tempfile.TemporaryDirectory() as directory:
        bundle = str(Path(directory) / "bundle.pem")
        with (
            patch.dict(
                "os.environ",
                {
                    "COVERAGE_AGENT_MODEL_SERVICE_URL": MODEL_SERVICE_URL,
                    "COVERAGE_AGENT_QGENIE_CA_BUNDLE": bundle,
                },
            ),
            patch(
                "codecoverage_agent.cli.check_qgenie_connection",
                return_value={"ok": False, "reason": "cannot connect to QGENIE"},
            ) as check,
        ):
            output = io.StringIO()
            with redirect_stdout(output):
                exit_code = main(["check-qgenie"])

    check.assert_called_once_with(ca_bundle=bundle, base_url=MODEL_SERVICE_URL)
    assert exit_code == 2
    assert json.loads(output.getvalue())["reason"] == "cannot connect to QGENIE"


def test_an_openai_shaped_catalog_offers_every_listed_model() -> None:
    payload = {"object": "list", "data": [{"id": "gpt-b"}, {"id": "gpt-a"}, {"object": "model"}]}
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    )
    with client:
        options = QGenieModelCatalog(base_url=MODEL_SERVICE_URL, client=client).list_models(SECRET)

    assert [option.model_id for option in options] == ["gpt-a", "gpt-b"]


def test_another_model_service_is_named_by_its_host() -> None:
    agent = ConversationAgent(base_url="https://models.example.com/v1/")

    assert agent.base_url == "https://models.example.com/v1"
    assert agent.status("guest").provider == "models.example.com"


def test_without_a_model_service_url_the_agent_refuses_to_connect() -> None:
    agent = ConversationAgent()

    assert agent.status("guest").base_url == ""
    with pytest.raises(ModelConnectionError, match="COVERAGE_AGENT_MODEL_SERVICE_URL"):
        agent.available_models(SECRET)
    with pytest.raises(ModelConnectionError, match="--model-service-url"):
        agent.connect("guest", SECRET, model="provider::model")


def test_check_qgenie_cli_needs_a_model_service_url() -> None:
    error = io.StringIO()
    with patch.dict("os.environ"), redirect_stderr(error), pytest.raises(SystemExit) as raised:
        os.environ.pop("COVERAGE_AGENT_MODEL_SERVICE_URL", None)
        main(["check-qgenie"])

    assert raised.value.code == 2
    assert "--model-service-url or COVERAGE_AGENT_MODEL_SERVICE_URL" in error.getvalue()


def test_check_qgenie_cli_uses_the_configured_model_service() -> None:
    with (
        patch.dict(
            "os.environ",
            {
                "COVERAGE_AGENT_MODEL_SERVICE_URL": "https://models.example.com/v1",
                "COVERAGE_AGENT_QGENIE_CA_BUNDLE": "",
            },
        ),
        patch(
            "codecoverage_agent.cli.check_qgenie_connection",
            return_value={"ok": True, "status": 401},
        ) as check,
    ):
        with redirect_stdout(io.StringIO()):
            exit_code = main(["check-qgenie"])

    check.assert_called_once_with(ca_bundle=None, base_url="https://models.example.com/v1")
    assert exit_code == 0
