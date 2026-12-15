# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from codecoverage_agent.errors import ModelConversationError, ModelProviderError
from codecoverage_agent.errors import TestGapAnalysisError as GapError
from codecoverage_agent.test_gaps.analyzer import (
    API_OUTPUT_TOKENS,
    PROMPT_VERSION,
    analyze_test_gaps,
    render_markdown,
)
from codecoverage_agent.test_gaps.evidence import build_evidence_bundle, supplement_evidence_bundle
from codecoverage_agent.test_gaps.source_context import SourceContext
from tests.test_gaps.test_service import GapResponder


def make_plan(tmp_path, files, nodes, edges=()):
    manifest = {}
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        manifest[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    db = tmp_path / "graph.db"
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "CREATE TABLE nodes (id, kind, name, qualified_name, file_path, start_line, end_line)"
        )
        connection.execute("CREATE TABLE edges (source, target, kind)")
        connection.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?)", nodes)
        connection.executemany("INSERT INTO edges VALUES (?,?,'calls')", edges)
    targets = [
        SimpleNamespace(node_id=n[0], name=n[2], label=n[2], file_path=n[4])
        for n in nodes
        if n[0].startswith("api-")
    ]
    plan = SimpleNamespace(
        project_root=tmp_path,
        source=SimpleNamespace(files=manifest),
        project=SimpleNamespace(product_paths=("src",)),
        test_paths=("tests",),
        defines={},
        api_targets=targets,
        codegraph_db=db,
        graph_db_hash=hashlib.sha256(db.read_bytes()).hexdigest(),
        verify_integrity=Mock(),
        plan_id="plan",
        confirmation=SimpleNamespace(plan_hash="a" * 64),
        graph=SimpleNamespace(snapshot_id="snapshot"),
    )
    report = {
        "plan_id": "plan",
        "plan_hash": "a" * 64,
        "snapshot_id": "snapshot",
        "classifications": [{"api_node_id": t.node_id, "coverage": "not_covered"} for t in targets],
    }
    return plan, report


@pytest.fixture
def repository(tmp_path):
    source = "int Api_connect() { return connect_common(); }\n" + "\n" * 49
    source += "int connect_common() { return connect_impl(); }\n" + "\n" * 49
    source += "int connect_impl() {\n" + "  // implementation context\n" * 280
    source += "  return 42;\n}\n" + "\n" * 49
    source += "void Api_release() { stop_connection(); }\n" + "\n" * 49
    source += "void stop_connection() { /* RELEASE_IMPLEMENTATION */ }\n"
    source += "// hidden_setup is an optional helper available for a follow-up.\n" + "\n" * 49
    hidden_line = len(source.splitlines()) + 1
    source += "int hidden_setup() { return 17; }\n"
    header = (
        "#pragma once\n// PUBLIC_CONTRACT: success produces a connection.\nint Api_connect();\n"
    )
    test = '#include "fixture.h"\n' + "// unrelated preamble\n" * 2100
    test += "class SocketTest : public SocketBase {};\n"
    test += "TEST_F(SocketTest, Existing) { EXPECT_TRUE(ready); }\n"
    files = {
        "src/api.c": source,
        "src/api.h": header,
        "tests/socket.cpp": test,
        "tests/fixture.h": "class SocketBase : public testing::Test {\n"
        " protected:\n bool ready;\n"
        " void SetUp() override { ready = connect_common(); }\n"
        " void TearDown() override;\n};\n",
        "tests/fixture.cpp": "void SocketBase::TearDown() { Api_release(); }\n",
        "tests/unrelated.cpp": "TEST(Unrelated, One) {}\n" * 300,
    }
    nodes = [
        ("api-connect", "function", "Api_connect", "Api_connect", "src/api.c", 1, 1),
        ("common", "function", "connect_common", "connect_common", "src/api.c", 51, 51),
        ("impl", "function", "connect_impl", "connect_impl", "src/api.c", 101, 383),
        ("release", "function", "Api_release", "Api_release", "src/api.c", 433, 433),
        ("stop", "function", "stop_connection", "stop_connection", "src/api.c", 483, 483),
        (
            "hidden",
            "function",
            "hidden_setup",
            "hidden_setup",
            "src/api.c",
            hidden_line,
            hidden_line,
        ),
        ("teardown", "method", "TearDown", "SocketBase::TearDown", "tests/fixture.cpp", 1, 1),
    ]
    return make_plan(
        tmp_path, files, nodes, [("api-connect", "common"), ("common", "impl"), ("release", "stop")]
    )


def bundle(repository):
    return build_evidence_bundle(*repository, ("api-connect",))


def test_includes_full_callee_contract_and_late_inherited_fixture(repository):
    evidence = bundle(repository)["evidence"]
    text = "\n".join(item["content"] for item in evidence)
    for expected in (
        "return 42;",
        "PUBLIC_CONTRACT",
        "class SocketTest",
        "class SocketBase",
        "ready = connect_common()",
        "SocketBase::TearDown()",
        "RELEASE_IMPLEMENTATION",
    ):
        assert expected in text
    implementation = next(item for item in evidence if "return 42;" in item["content"])
    assert implementation["endLine"] == 383
    assert implementation["content"].endswith("}")
    candidates = [item for item in evidence if item["role"] == "test_candidate"]
    assert candidates[0]["filePath"] == "tests/socket.cpp"
    assert candidates[0]["startLine"] > 2000


def test_verbatim_ranges_hashes_determinism_and_budgets(repository):
    first = bundle(repository)
    assert first == bundle(repository)
    assert len(first["evidence"]) <= 50
    assert sum(len(item["content"]) for item in first["evidence"]) <= 36_000
    for item in first["evidence"]:
        lines = (repository[0].project_root / item["filePath"]).read_text().splitlines()
        assert item["content"] == "\n".join(lines[item["startLine"] - 1 : item["endLine"]])
        assert hashlib.sha256(item["content"].encode()).hexdigest() == item["contentHash"]


@pytest.mark.parametrize("path", ["src/api.h", "tests/fixture.h", "tests/fixture.cpp"])
def test_rejects_drift_in_newly_collected_context(repository, path):
    target = repository[0].project_root / path
    target.write_text(target.read_text() + "// changed\n")
    with pytest.raises(GapError, match="Frozen source changed"):
        bundle(repository)


def test_graph_drift_is_rejected(repository):
    with repository[0].codegraph_db.open("ab") as stream:
        stream.write(b"changed")
    with pytest.raises(GapError, match="CodeGraph"):
        bundle(repository)


def test_budget_omits_whole_unit_and_never_cuts_a_function(repository):
    context = SourceContext(repository[0], character_limit=20)
    assert context.add("src/api.c", 101, 383, "callee_implementation") is None
    assert not context.items
    assert context.omissions[0]["reason"] == "total_source_character_limit"
    context = SourceContext(repository[0])
    assert context.add("tests/socket.cpp", 1, 2100, "test_candidate") is None
    assert context.omissions[0]["reason"] == "complete_source_unit_exceeds_snippet_limit"


def test_supplement_only_retrieves_known_symbols_and_preserves_existing_refs(repository):
    original = bundle(repository)
    # The model may request only a symbol it has seen in verified source/graph facts.
    original["apis"][0]["graphNeighbors"].append({"label": "hidden_setup"})
    updated = supplement_evidence_bundle(
        repository[0], original, ("Missing hidden_setup behavior",)
    )
    assert updated["evidence"][: len(original["evidence"])] == original["evidence"]
    assert any("return 17;" in item["content"] for item in updated["evidence"])
    assert supplement_evidence_bundle(repository[0], updated, ("hidden_setup",)) is updated
    assert (
        supplement_evidence_bundle(repository[0], original, ("/etc/passwd InventedFixture",))
        is original
    )


def test_selected_apis_on_both_ends_of_an_edge_get_their_own_sources(tmp_path):
    plan, report = make_plan(
        tmp_path,
        {
            "src/a.c": "int first() { return second(); }\n"
            + "\n" * 20
            + "int second() { return 0; }\n"
        },
        [
            ("api-first", "function", "first", "first", "src/a.c", 1, 1),
            ("api-second", "function", "second", "second", "src/a.c", 22, 22),
        ],
        [("api-first", "api-second")],
    )
    result = build_evidence_bundle(plan, report, ("api-first", "api-second"))
    assert all(api["sourceEvidenceRefs"] for api in result["apis"])
    assert result["apis"][1]["graphNeighbors"][0]["nodeId"] == "api-first"


def test_analyzer_retries_once_only_when_new_evidence_is_added(repository):
    def mutate(payload, request):
        suggestion = payload["suggestions"][0]
        suggestion["missingEvidence"] = ["Missing hidden_setup implementation"]
        if "followUp" in request:
            suggestion["candidateGtest"] = (
                "TEST(SocketTest, Added) { EXPECT_EQ(17, hidden_setup()); }"
            )

    original = bundle(repository)
    original["apis"][0]["graphNeighbors"].append({"label": "hidden_setup"})
    responder = GapResponder(mutate)
    with patch(
        "codecoverage_agent.test_gaps.analyzer.build_evidence_bundle", return_value=original
    ):
        artifact = analyze_test_gaps(
            responder=responder,
            owner_id="owner",
            run_id="run",
            plan=repository[0],
            coverage_bytes=json.dumps(repository[1]).encode(),
            selected_api_node_ids=("api-connect",),
        )
    assert len(responder.requests) == 2
    assert artifact.suggestions[0].candidate_gtest
    assert artifact.prompt_version == PROMPT_VERSION


def test_analyzer_does_not_retry_missing_runtime_information(repository):
    responder = GapResponder()
    analyze_test_gaps(
        responder=responder,
        owner_id="owner",
        run_id="run",
        plan=repository[0],
        coverage_bytes=json.dumps(repository[1]).encode(),
        selected_api_node_ids=("api-connect",),
    )
    assert len(responder.requests) == 1


def test_nested_relative_fixture_include_is_resolved(repository):
    plan, _ = repository
    source = plan.project_root / "tests/socket.cpp"
    source.write_text(source.read_text().replace('"fixture.h"', '"bridge.h"'))
    bridge = plan.project_root / "tests/bridge.h"
    bridge.write_text('#include "../tests/fixture.h"\n')
    for path in (source, bridge):
        plan.source.files[path.relative_to(plan.project_root).as_posix()] = hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
    result = bundle(repository)
    assert any("class SocketBase" in item["content"] for item in result["evidence"])


def with_common_api(repository):
    plan, report = repository
    plan.api_targets.append(
        SimpleNamespace(
            node_id="common", name="connect_common", label="connect_common", file_path="src/api.c"
        )
    )
    report["classifications"].append({"api_node_id": "common", "coverage": "not_covered"})
    return plan, report


def analyze_two(plan, report, responder, **options):
    return analyze_test_gaps(
        responder=responder,
        owner_id="owner",
        run_id="run",
        plan=plan,
        coverage_bytes=json.dumps(report).encode(),
        selected_api_node_ids=("api-connect", "common"),
        **options,
    )


def test_each_api_is_asked_separately_with_its_own_evidence(repository):
    plan, report = with_common_api(repository)
    responder = GapResponder()
    artifact = analyze_two(plan, report, responder)
    assert sorted(item["input"]["apis"][0]["apiNodeId"] for item in responder.requests) == [
        "api-connect",
        "common",
    ]
    assert all(len(item["input"]["apis"]) == 1 for item in responder.requests)
    assert {item["max_output_tokens"] for item in responder.requests} == {API_OUTPUT_TOKENS}
    assert [item.api_node_id for item in artifact.suggestions] == ["api-connect", "common"]
    refs = [item["refId"] for item in artifact.evidence_manifest]
    assert len(refs) == len(set(refs))
    cited = {
        citation.ref_id
        for suggestion in artifact.suggestions
        for claim in suggestion.uncovered_reason
        for citation in claim.citations
    }
    assert cited <= set(refs)


def test_an_answer_is_reported_before_slower_apis_finish(repository):
    plan, report = with_common_api(repository)
    release = threading.Event()
    reported = []

    class SlowCommon(GapResponder):
        def structured_response(self, owner_id, **kwargs):
            if kwargs["input_value"]["apis"][0]["apiNodeId"] == "common":
                assert release.wait(10)
            return super().structured_response(owner_id, **kwargs)

    def progress(item, evidence):
        assert evidence
        reported.append(item.api_node_id)
        if item.api_node_id == "api-connect":
            release.set()

    analyze_two(plan, report, SlowCommon(), on_progress=progress)
    assert reported == ["api-connect", "common"]


def test_a_failed_api_is_listed_and_the_others_are_kept(repository):
    plan, report = with_common_api(repository)

    class FailingCommon(GapResponder):
        def structured_response(self, owner_id, **kwargs):
            if kwargs["input_value"]["apis"][0]["apiNodeId"] == "common":
                raise ModelProviderError("QGENIE is unavailable (the model did not finish).")
            return super().structured_response(owner_id, **kwargs)

    artifact = analyze_two(plan, report, FailingCommon())
    assert [item.api_node_id for item in artifact.suggestions] == ["api-connect"]
    assert [(item.api_node_id, item.api_label) for item in artifact.failures] == [
        ("common", "connect_common")
    ]
    assert "did not finish" in artifact.failures[0].error
    assert artifact.selected_api_node_ids == ("api-connect", "common")
    markdown = render_markdown(artifact)
    assert "## Not analyzed" in markdown
    assert "connect_common (`common`): QGENIE is unavailable" in markdown


def test_markdown_leads_with_the_essentials_and_omits_empty_details(repository):
    artifact = analyze_test_gaps(
        responder=GapResponder(),
        owner_id="owner",
        run_id="run",
        plan=repository[0],
        coverage_bytes=json.dumps(repository[1]).encode(),
        selected_api_node_ids=("api-connect",),
    )
    markdown = render_markdown(artifact)
    # Citations name the file and lines; an undetermined test file is left out.
    files = {item["refId"]: item["filePath"] for item in artifact.evidence_manifest}
    citation = artifact.suggestions[0].uncovered_reason[0].citations[0]
    assert f"`{files[citation.ref_id]}:{citation.start_line}" in markdown
    assert "source:" not in markdown
    assert "Not determined" not in markdown
    headings = [line for line in markdown.splitlines() if line.startswith("###")]
    assert headings == [
        "### Why the API is currently not covered",
        "### Assertions",
        "### Candidate GoogleTest",
        "### Details",
        "#### Change strategy",
        "#### Risks",
        "#### Missing evidence",
    ]


def test_the_model_is_asked_for_a_skeleton_with_todos_when_evidence_is_weak(repository):
    responder = GapResponder()
    analyze_test_gaps(
        responder=responder,
        owner_id="owner",
        run_id="run",
        plan=repository[0],
        coverage_bytes=json.dumps(repository[1]).encode(),
        selected_api_node_ids=("api-connect",),
    )
    instructions = " ".join(responder.requests[0]["instructions"].split())
    assert "Always write one" in instructions
    assert "`// TODO:`" in instructions


def test_the_first_error_is_raised_when_every_api_fails(repository):
    plan, report = with_common_api(repository)

    class Failing(GapResponder):
        def structured_response(self, owner_id, **kwargs):
            raise ModelProviderError("QGENIE rejected the API key")

    with pytest.raises(ModelProviderError, match="rejected the API key"):
        analyze_two(plan, report, Failing())


def test_retry_preserves_existing_candidates_and_stops_after_one_follow_up(repository):
    plan, report = with_common_api(repository)
    bundles = {
        node_id: build_evidence_bundle(plan, report, (node_id,))
        for node_id in ("api-connect", "common")
    }
    bundles["common"]["apis"][0]["graphNeighbors"].append({"label": "hidden_setup"})

    def mutate(payload, request):
        for suggestion in payload["suggestions"]:
            if suggestion["apiNodeId"] == "api-connect":
                suggestion["candidateGtest"] = "TEST(SocketTest, KeepThisCandidate) {}"
            else:
                suggestion["missingEvidence"] = ["Missing hidden_setup implementation"]

    responder = GapResponder(mutate)
    with patch(
        "codecoverage_agent.test_gaps.analyzer.build_evidence_bundle",
        side_effect=lambda _plan, _report, ids, **_: bundles[ids[0]],
    ):
        artifact = analyze_two(plan, report, responder)
    follow_ups = [item for item in responder.requests if "followUp" in item["input"]]
    assert len(responder.requests) == 3
    assert [api["apiNodeId"] for api in follow_ups[0]["input"]["apis"]] == ["common"]
    assert artifact.suggestions[0].candidate_gtest == "TEST(SocketTest, KeepThisCandidate) {}"
    assert not artifact.suggestions[1].candidate_gtest


def analyze_with_follow_up(repository, mutate, responder=None):
    original = bundle(repository)
    original["apis"][0]["graphNeighbors"].append({"label": "hidden_setup"})

    def missing(payload, request):
        payload["suggestions"][0]["missingEvidence"] = ["Missing hidden_setup implementation"]
        mutate(payload, request)

    responder = responder or GapResponder(missing)
    with patch(
        "codecoverage_agent.test_gaps.analyzer.build_evidence_bundle", return_value=original
    ):
        artifact = analyze_test_gaps(
            responder=responder,
            owner_id="owner",
            run_id="run",
            plan=repository[0],
            coverage_bytes=json.dumps(repository[1]).encode(),
            selected_api_node_ids=("api-connect",),
        )
    return artifact, original


def test_retry_cannot_introduce_fabricated_citations(repository):
    def mutate(payload, request):
        if "followUp" in request:
            payload["suggestions"][0]["uncoveredReason"][0]["citations"][0]["refId"] = "invented"
            payload["suggestions"][0]["candidateGtest"] = "TEST(SocketTest, Invented) {}"

    artifact, original = analyze_with_follow_up(repository, mutate)
    # The grounded first pass is kept; nothing from the rejected follow-up is.
    assert not artifact.suggestions[0].candidate_gtest
    assert artifact.suggestions[0].uncovered_reason[0].citations[0].ref_id != "invented"
    assert list(artifact.evidence_manifest) == original["evidenceManifest"]


@pytest.mark.parametrize(
    "error",
    [ModelProviderError("QGENIE is unavailable"), ModelConversationError("bad response")],
)
def test_failed_follow_up_keeps_the_first_suggestions(repository, error):
    class FailingRetry(GapResponder):
        def structured_response(self, owner_id, **kwargs):
            if "followUp" in kwargs["input_value"]:
                self.requests.append(kwargs)
                raise error
            return super().structured_response(owner_id, **kwargs)

    def missing(payload, request):
        payload["suggestions"][0]["missingEvidence"] = ["Missing hidden_setup implementation"]

    responder = FailingRetry(missing)
    artifact, _ = analyze_with_follow_up(repository, lambda *_: None, responder)
    assert len(responder.requests) == 2
    assert artifact.suggestions[0].missing_evidence == ("Missing hidden_setup implementation",)


def test_an_edited_unrelated_test_does_not_abort_the_request(repository):
    target = repository[0].project_root / "tests/unrelated.cpp"
    target.write_text(target.read_text() + "TEST(Unrelated, New) {}\n")
    result = bundle(repository)
    assert all(item["filePath"] != "tests/unrelated.cpp" for item in result["evidence"])
    assert any(item["filePath"] == "tests/socket.cpp" for item in result["evidence"])


def test_the_graph_is_verified_and_loaded_once_per_request(repository):
    from codecoverage_agent.test_gaps import evidence

    with patch.object(evidence, "load_codegraph", wraps=evidence.load_codegraph) as load:
        analyze_with_follow_up(
            repository,
            lambda payload, request: payload["suggestions"][0].update(
                candidateGtest="TEST(SocketTest, Added) {}" if "followUp" in request else ""
            ),
        )
    # One load prepares the patched bundle; the analysis and its follow-up share one more.
    assert load.call_count == 2


def test_test_path_containment_ignores_case_and_separators():
    from codecoverage_agent.codegraph import is_under_paths

    assert is_under_paths("tests/a.cpp", (".",))
    assert is_under_paths(r"Tests\A.cpp", ("tests/",))
    assert not is_under_paths("tests2/a.cpp", ("tests",))
