# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Agent Intake end-to-end scenarios S1-S14.

Each scenario drives ``WebApplication.dispatch`` as a guest, with the
manifest-backed CodeGraph and a scripted QGENIE transport.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from datetime import timedelta
from pathlib import Path

import pytest

from tests.e2e.conftest import EXPECTATIONS, Harness, build_harness
from tests.e2e.scripted_qgenie import (
    FAKE_API_KEY,
    Step,
    decision,
    network_error,
    output,
    select,
    status,
)

NET = "header:src/net/net_socket.h"
MEDIA = "header:src/media/codec.h"
STORAGE_CODEC = "header:src/storage/codec.h"
STORAGE_API = "header:src/storage/storage_api.h"
BROKEN = "header:src/legacy/broken_api.h"
ALL_TARGETS = ["src/net/net_socket.h", "src/media/codec.h", "src/storage/storage_api.h"]


def last_input(h: Harness) -> dict:
    return h.qgenie.conversation_requests[-1].model_input


def pool(model_input: dict) -> list[str]:
    return [item["candidateId"] for item in model_input["candidates"]]


def confirm(h: Harness, headers: list[str]) -> tuple[dict, dict]:
    view = h.start_intake()
    response, planned = h.define(view, headers)
    assert response.status == 200 and planned["state"] == "PLAN_REVIEW", planned
    response, confirmed = h.request(
        "POST", f"/api/intake/{view['session_id']}/confirm", {"revision": planned["revision"]}
    )
    assert response.status == 202, confirmed
    intake, analysis = confirmed["intake"], confirmed["analysis"]
    deadline = time.monotonic() + 120
    while analysis["status"] in {"planned", "analyzing"} and time.monotonic() < deadline:
        time.sleep(0.02)
        _, analysis = h.request("GET", f"/api/runs/{intake['run_id']}/analysis")
    assert analysis["status"] == "completed", analysis.get("error")
    return intake, analysis


@pytest.fixture
def connected(harness: Harness) -> Harness:
    harness.open_guest()
    harness.connect()
    return harness


def test_s1_direct_api_name_goes_to_model(connected: Harness):
    connected.qgenie.push(
        Step(
            "S1 select net_socket.h",
            output(decision("select_headers", "Net_send is declared here.", [NET], [NET])),
            expect=lambda value: value["message"] == "Net_send" and NET in pool(value),
        )
    )
    view = connected.start_intake()
    response, proposal = connected.clarify(view, "Net_send")
    assert response.status == 200, proposal
    assert proposal["mode"] == "model"
    assert proposal["draft"]["headers"] == ["src/net/net_socket.h"]
    assert proposal["notice"] == "Net_send is declared here."


def test_s2_header_filename_is_deterministic(connected: Harness):
    view = connected.start_intake()
    response, proposal = connected.clarify(view, "net_socket.h")
    assert response.status == 200, proposal
    assert proposal["mode"] == "deterministic"
    assert proposal["draft"]["headers"] == ["src/net/net_socket.h"]
    _, both = connected.clarify(view, "net_socket.h, storage_api.h")
    assert both["draft"]["headers"] == ["src/net/net_socket.h", "src/storage/storage_api.h"]
    # Risk 1 pinned: filenames never reach the model; only the catalog was read.
    assert connected.qgenie.conversation_requests == []


def test_s3_prefix_intent_asks_between_storage_headers(connected: Harness):
    connected.qgenie.push(
        Step(
            "S3 ask storage",
            output(decision("ask", "Storage API or storage codec?", [STORAGE_API, STORAGE_CODEC])),
            expect=lambda value: {STORAGE_API, STORAGE_CODEC} <= set(pool(value)),
        )
    )
    view = connected.start_intake()
    response, proposal = connected.clarify(view, "Storage APIs")
    assert response.status == 200, proposal
    assert proposal["draft"] is None
    assert proposal["question"]["key"] == "target-headers"
    assert proposal["question"]["option_ids"] == [STORAGE_API, STORAGE_CODEC]
    assert [item["candidate_id"] for item in proposal["candidates"]] == [
        STORAGE_API,
        STORAGE_CODEC,
    ]


def test_s4_module_description_with_fenced_reply(connected: Harness):
    fenced = "```json\n" + decision("select_headers", "The encoder.", [MEDIA], [MEDIA]) + "\n```"
    connected.qgenie.push(
        Step("S4 fenced select", output(fenced), expect=lambda value: MEDIA in pool(value))
    )
    view = connected.start_intake()
    response, proposal = connected.clarify(view, "the video encoder configuration module")
    assert response.status == 200, proposal
    assert proposal["draft"]["headers"] == ["src/media/codec.h"]
    _, planned = connected.define(view, proposal["draft"]["headers"])
    apis = planned["plan_preview"]["target"]["apis"]
    configure = [item for item in apis if item["qualifiedName"] == "media::Encoder::configure"]
    assert sorted(item["nodeId"] for item in configure) == [
        "m:encoder_configure_int",
        "m:encoder_configure_profile",
    ]
    assert "m:encoder_apply_defaults" not in {item["nodeId"] for item in apis}


def test_s5_ambiguous_filename_is_resolved_by_a_question(connected: Harness):
    # Same-name headers get the repository-backed question; the model never picks one.
    view = connected.start_intake()
    response, proposal = connected.clarify(view, "codec.h")
    assert response.status == 200, proposal
    assert proposal["mode"] == "conversation"
    assert proposal["draft"] is None
    assert "src/media/codec.h" in proposal["question"]["prompt"]
    assert "src/storage/codec.h" in proposal["question"]["prompt"]
    assert set(proposal["question"]["option_ids"]) == {MEDIA, STORAGE_CODEC}
    assert connected.qgenie.conversation_requests == []
    # Picking one option is an exact path, which resolves without the model.
    response, proposal = connected.clarify(view, "src/storage/codec.h")
    assert response.status == 200, proposal
    assert proposal["draft"]["headers"] == ["src/storage/codec.h"]
    assert connected.qgenie.conversation_requests == []


def test_s5b_missing_filename_is_a_question_not_a_model_guess(connected: Harness):
    view = connected.start_intake()
    response, proposal = connected.clarify(view, "camera_api.h")
    assert response.status == 200, proposal
    assert proposal["draft"] is None
    assert proposal["question"]["key"] == "target-headers"
    assert connected.qgenie.conversation_requests == []


def test_s6_corrective_reply_replaces_draft(connected: Harness):
    connected.qgenie.push(
        select(MEDIA),
        Step(
            "S6 correction",
            output(decision("select_headers", "Switched.", [STORAGE_CODEC], [STORAGE_CODEC])),
            expect=lambda value: (
                value["currentIntent"] == {"headers": ["src/media/codec.h"]}
                and STORAGE_CODEC in pool(value)
            ),
        ),
    )
    view = connected.start_intake()
    _, first = connected.clarify(view, "the codec")
    assert first["draft"]["headers"] == ["src/media/codec.h"]
    response, second = connected.clarify(
        view,
        "No, I meant the storage codec",
        selectedHeaders=first["draft"]["headers"],
        history=[{"role": "user", "text": "the codec"}, {"role": "agent", "text": "media"}],
    )
    assert response.status == 200, second
    assert second["draft"]["headers"] == ["src/storage/codec.h"]
    _, planned = connected.define(view, second["draft"]["headers"])
    assert {item["nodeId"] for item in planned["plan_preview"]["target"]["apis"]} == {
        "fn:storage_codec_flush",
        "fn:storage_codec_reset",
    }


def test_s7_none_of_these_never_reoffers_rejected(connected: Harness):
    connected.qgenie.push(
        Step(
            "S7 ask after rejection",
            output(decision("ask", "What does the module do?", [])),
            expect=lambda value: NET not in pool(value) and value["rejectedCandidateIds"] == [NET],
        ),
        # A model that re-offers the rejected header must fail the turn: the
        # rejected ID is outside the grounded pool, so it is never shown.
        Step(
            "S7 model re-offers rejected header",
            output(decision("ask", "Maybe this one?", [NET])),
            expect=lambda value: NET not in pool(value),
        ),
    )
    view = connected.start_intake()
    response, proposal = connected.clarify(view, "None of these", rejectedCandidateIds=[NET])
    assert response.status == 200, proposal
    assert proposal["question"]["key"] == "target-headers"
    assert NET not in {item["candidate_id"] for item in proposal["candidates"]}
    response, error = connected.clarify(view, "network sockets please", rejectedCandidateIds=[NET])
    assert response.status == 502, error
    assert "not found by repository discovery" in error["detail"]
    assert NET not in json.dumps(error)
    # Explicitly naming the header again brings it back.
    _, renamed = connected.clarify(view, "net_socket.h", rejectedCandidateIds=[NET])
    assert renamed["draft"]["headers"] == ["src/net/net_socket.h"]


INVALID_REPLIES = {
    "S8a-invented-candidate": (
        decision("ask", "Pick one.", ["header:src/invented_api.h"]),
        "not found by repository discovery",
    ),
    "S8b-invented-selection": (
        decision("select_headers", "Done.", [NET], ["header:src/invented_api.h"]),
        "selected a header not found",
    ),
    "S8c-extra-symbol-field": (
        decision("select_headers", "Done.", [NET], [NET], apis=["Invented_api"]),
        "invalid conversation result",
    ),
    # A long list is checked in full: one invented ID past the fifth still fails.
    "S8d-invented-after-limit": (
        decision("ask", "Pick.", [NET, MEDIA, STORAGE_CODEC, STORAGE_API, NET, "header:src/x.h"]),
        "not found by repository discovery",
    ),
}


def test_s8e_long_grounded_id_list_is_deduplicated(connected: Harness):
    ids = [NET, MEDIA, NET, STORAGE_CODEC, STORAGE_API, MEDIA, BROKEN]
    connected.qgenie.push(
        Step(
            "S8e long list",
            output(decision("ask", "Pick.", ids)),
            expect=lambda value: set(ids) <= set(pool(value)),
        )
    )
    view = connected.start_intake()
    response, proposal = connected.clarify(view, "codec net storage legacy")
    assert response.status == 200, proposal
    expected = [NET, MEDIA, STORAGE_CODEC, STORAGE_API, BROKEN]
    assert proposal["question"]["option_ids"] == expected
    assert [item["candidate_id"] for item in proposal["candidates"]] == expected


@pytest.mark.parametrize("case", sorted(INVALID_REPLIES))
def test_s8_invalid_model_output_is_rejected(connected: Harness, case: str):
    text, detail = INVALID_REPLIES[case]
    connected.qgenie.push(Step(case, output(text)))
    view = connected.start_intake()
    response, error = connected.clarify(view, "Net_send")
    assert response.status == 502
    assert error["error"] == "ModelConversationError"
    assert detail in error["detail"]
    after = connected.view(view["session_id"])
    assert (after["state"], after["revision"]) == (view["state"], view["revision"])
    assert after["session_intent"] == view["session_intent"]
    assert "invented" not in json.dumps(after).casefold()


def test_s9_provider_failures_do_not_leak_or_reindex(connected: Harness):
    connected.qgenie.push(
        Step("S9 network error", network_error),
        Step("S9 500 echoing key", status(500, {"error": {"message": f"bad key {FAKE_API_KEY}"}})),
        select(NET),
    )
    view = connected.start_intake()
    response, error = connected.clarify(view, "net send")
    assert response.status == 502
    assert "The model service is unavailable" in error["detail"]
    response, error = connected.clarify(view, "net send")
    assert response.status == 502
    assert "(500)" in error["detail"] and "[REDACTED]" in error["detail"]
    assert FAKE_API_KEY not in error["detail"]
    response, proposal = connected.clarify(view, "net send")
    assert response.status == 200, proposal
    assert proposal["draft"]["headers"] == ["src/net/net_socket.h"]
    assert connected.indexer.calls == 1
    assert connected.view(view["session_id"])["state"] == "CLARIFYING"


def test_s9b_expired_connection_asks_to_reconnect(tmp_path: Path):
    h = build_harness(tmp_path, connection_ttl=timedelta(0))
    try:
        h.open_guest()
        assert h.connect()["connected"] is False
        view = h.start_intake()
        response, error = h.clarify(view, "net_socket.h")
        # 428: the Account/Guest session is fine; only the Agent connection is missing.
        assert response.status == 428
        assert error["error"] == "ModelConnectionRequiredError"
        assert "Reconnect" in error["detail"]
        assert h.qgenie.conversation_requests == []
        # Reconnect with a live lifetime: the same Intake and request now succeed.
        h.application.conversation.connection_ttl = timedelta(hours=1)
        assert h.connect()["connected"] is True
        h.qgenie.push(select(NET))
        response, proposal = h.clarify(view, "net sockets")
        assert response.status == 200, proposal
        assert proposal["draft"]["headers"] == ["src/net/net_socket.h"]
        assert h.indexer.calls == 1
        h.qgenie.assert_clean()
        h.assert_no_key_leak()
    finally:
        h.application.close()


def test_s10_broken_header_blocks_the_plan(connected: Harness):
    view = connected.start_intake()
    response, blocked = connected.define(view, ["src/legacy/broken_api.h", "src/net/net_socket.h"])
    assert response.status == 200, blocked
    assert blocked["state"] == "CLARIFYING"
    health = blocked["plan_preview"]["healthCheck"]
    assert health["status"] == "block"
    expected = EXPECTATIONS["blockedHeaders"]["src/legacy/broken_api.h"]
    assert health["blockers"] == [
        {"code": "INCOMPLETE_HEADER", "detail": f"src/legacy/broken_api.h: {detail}"}
        for detail in expected["diagnostics"]
    ]
    assert health["warnings"] == [
        {"code": "UNRESOLVED_DECLARATION", "detail": f"src/legacy/broken_api.h: {detail}"}
        for detail in expected["unresolvedDeclarations"]
    ]
    response, refused = connected.request(
        "POST", f"/api/intake/{view['session_id']}/confirm", {"revision": blocked["revision"]}
    )
    assert response.status == 409
    assert refused["error"] == "InvalidStateTransitionError"


def test_s11_frozen_plan_apis_exist_in_frozen_graph(connected: Harness):
    intake, _ = confirm(connected, ALL_TARGETS)
    plan = intake["frozen_plan"]
    apis = plan["target"]["apis"]
    expected_ids = {
        node for path in ALL_TARGETS for node in EXPECTATIONS["headers"][path]["apiNodeIds"]
    }
    assert {item["nodeId"] for item in apis} == expected_ids
    assert len(apis) == len(expected_ids)
    connection = sqlite3.connect(plan["graph"]["dbPath"])
    try:
        rows = {
            row[0]: row[1:]
            for row in connection.execute(
                "SELECT id, name, qualified_name, file_path, signature FROM nodes"
            )
        }
    finally:
        connection.close()
    for item in apis:
        name, qualified_name, file_path, signature = rows[item["nodeId"]]
        assert (name, qualified_name, file_path) == (
            item["name"],
            item["qualifiedName"],
            item["filePath"],
        ), item
        if signature is not None:
            assert item["signature"] == signature, item
    # The graph omits Net_send's signature; the Plan carries the one recovered
    # from its exact source definition.
    net_send = next(item for item in apis if item["nodeId"] == "fn:net_send")
    assert rows["fn:net_send"][3] is None
    assert "Net_send(int handle, const void *data, size_t length)" in net_send["signature"]


def test_s12_guest_analysis_matches_expectations(connected: Harness):
    intake, analysis = confirm(connected, ALL_TARGETS)
    results = {item["api_node_id"]: item for item in analysis["report"]["classifications"]}
    expected = [item for path in ALL_TARGETS for item in EXPECTATIONS["analysis"][path]]
    assert set(results) == {item["manifestNodeId"] for item in expected}
    for item in expected:
        result = results[item["manifestNodeId"]]
        assert result["coverage"] == item["coverage"], item
        assert result["relation"] == item.get("relation"), item
        # Net_send's label uses the source-recovered signature from the Plan.
        assert f"({item['parameters']})" in result["api_name"], item
    downloaded = connected.raw("GET", f"/api/runs/{intake['run_id']}/coverage")
    assert downloaded.status == 200
    assert hashlib.sha256(downloaded.body).hexdigest() == analysis["report_hash"]


def test_s13_register_and_save_keeps_guest_context(connected: Harness):
    intake, _ = confirm(connected, ["src/net/net_socket.h"])
    # The server publishes the report when the run completes; no browser request is needed.
    deadline = time.monotonic() + 30
    while True:
        response, report = connected.request("GET", f"/api/runs/{intake['run_id']}/report")
        if response.status == 200 and report["status"] == "completed":
            break
        assert time.monotonic() < deadline, report
        time.sleep(0.05)
    content = connected.raw("GET", f"/api/reports/{report['report_id']}/content")
    assert content.status == 200 and b"# API Coverage Report" in content.body
    response, _ = connected.request("POST", f"/api/reports/{report['report_id']}/save", {})
    assert response.status == 401

    guest_cookie = connected.cookie
    response, account = connected.request(
        "POST",
        "/api/auth/register",
        {"username": "e2e-owner", "password": "a secure password 1", "displayName": "E2E"},
    )
    assert response.status == 201, account
    account_cookie = response.headers["Set-Cookie"].split(";", 1)[0]
    connected.cookie = f"{guest_cookie}; {account_cookie}"
    _, session = connected.request("GET", "/api/session")
    assert session["authenticated"] is True
    connected.csrf = str(session["csrfToken"])
    resumed = connected.view(intake["session_id"])
    assert resumed["state"] == "CONFIRMED"
    response, saved = connected.request("POST", f"/api/reports/{report['report_id']}/save", {})
    assert response.status == 200, saved
    assert saved["saved_to_profile"] is True


def test_s14_chinese_input_requests_chinese_reply(connected: Harness):
    connected.qgenie.push(
        Step(
            "S14 Chinese select",
            output(decision("select_headers", "已选择网络接口头文件。", [NET], [NET])),
            expect=lambda value: value["responseLanguage"] == "Chinese",
        )
    )
    view = connected.start_intake()
    response, proposal = connected.clarify(view, "我要测试网络发送接口")
    assert response.status == 200, proposal
    assert proposal["notice"] == "已选择网络接口头文件。"
    assert (
        "Required reply language: Chinese"
        in (connected.qgenie.conversation_requests[-1].payload["instructions"])
    )


def test_risk8_clarify_rejects_a_second_target_field(connected: Harness):
    """``text`` and ``draft`` are the only target inputs; ``targetApi`` cannot disagree."""
    view = connected.start_intake()
    response, error = connected.clarify(
        view, "codec.h", draft={"headers": ["net_socket.h"]}, targetApi="codec.h"
    )
    assert response.status == 400
    response, proposal = connected.clarify(view, "codec.h", draft={"headers": ["net_socket.h"]})
    assert response.status == 200, proposal
    assert proposal["mode"] == "deterministic"
    assert proposal["draft"]["headers"] == ["src/net/net_socket.h"]
    assert connected.qgenie.conversation_requests == []
