# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

import sqlite3

from codecoverage_agent.intake import ClarificationContext, ClarificationInput, IntakeClarifier
from codecoverage_agent.intake.header_catalog import HeaderCatalogBuilder
from codecoverage_agent.intake.test_evidence import attach_test_calls
from codecoverage_agent.memory import MemoryContext
from codecoverage_agent.serialization import jsonable
from tests.support import FakeCodeGraphIndexer


def header(path, count=1, **extra):
    return dict(
        candidate_id=f"header:{path}",
        source="header",
        path=path,
        label=path,
        api_node_ids=[f"{path}:{i}" for i in range(count)],
        **extra,
    )


def context():
    return ClarificationContext(
        repository_catalog={
            "header_candidates": [
                header("NetSDK/vendor/gtest/include/gmock-matchers.h", 200),
                header("NetSDK/identity/cppbor.h", 180),
                header("NetSDK/net/Transport/NetSocket/netsocket.h", 2),
            ]
        },
        path_config={"product_paths": ["NetSDK"], "test_paths": ["NetSDK/tests"]},
        memory_context=MemoryContext(reducer_version="test"),
    )


def test_project_prefix_does_not_make_every_header_relevant():
    proposal = IntakeClarifier().propose(context(), ClarificationInput(text="Net"))
    assert [c.label for c in proposal.candidates] == ["NetSDK/net/Transport/NetSocket/netsocket.h"]


def test_rejection_does_not_disable_search_for_new_target():
    proposal = IntakeClarifier().propose(
        context(),
        ClarificationInput(
            text="netsocket",
            rejected_candidate_ids=("header:NetSDK/vendor/gtest/include/gmock-matchers.h",),
        ),
    )
    assert proposal.candidates
    assert proposal.candidates[0].label.endswith("/netsocket.h")
    assert proposal.draft is None


def test_new_explicit_header_name_can_override_an_earlier_general_rejection():
    target = "NetSDK/net/Transport/NetSocket/netsocket.h"
    proposal = IntakeClarifier().propose(
        context(),
        ClarificationInput(text="netsocket", rejected_candidate_ids=(f"header:{target}",)),
    )
    assert proposal.candidates[0].label == target


def test_unrelated_query_does_not_suggest_the_largest_headers():
    proposal = IntakeClarifier().propose(context(), ClarificationInput(text="video decoder"))
    assert not proposal.candidates


def test_test_calls_lead_to_full_header_even_through_a_helper(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/api.h").write_text("int Product_open(void);\nint Product_untested(void);\n")
    result = FakeCodeGraphIndexer(
        symbols=(
            ("test_case", "tests/test.cpp", False),
            ("helper", "support/helper.cpp", False),
            ("Product_open", "src/api.cpp", False),
            ("Product_untested", "src/api.cpp", False),
        )
    ).index(tmp_path)
    with sqlite3.connect(result.db_path) as database:
        database.executemany(
            "INSERT INTO edges(source,target,kind) VALUES(?,?,?)",
            [
                ("node-0", "node-1", "calls"),
                ("node-1", "node-2", "calls"),
                ("node-2", "node-1", "calls"),  # A cycle must terminate.
                ("node-0", "node-3", "references"),  # Not a call.
            ],
        )
    from codecoverage_agent.intake.codegraph import RepositoryCatalogBuilder

    catalog = RepositoryCatalogBuilder().build(
        result.db_path, project_root=tmp_path, product_paths=("src",), excluded_paths=("tests",)
    )
    target = catalog.header_candidates[0]
    assert target.api_node_ids == ("node-2", "node-3")
    assert target.test_reached_api_count == 1
    assert target.test_call_evidence[0]["distance"] == 2
    assert [step["node_id"] for step in target.test_call_evidence[0]["path"]] == [
        "node-0",
        "node-1",
        "node-2",
    ]
    proposal = IntakeClarifier().propose(
        ClarificationContext(
            repository_catalog=jsonable(catalog),
            memory_context=MemoryContext(reducer_version="test"),
            path_config={"product_paths": ["src"]},
        ),
        ClarificationInput(text="Product"),
    )
    assert proposal.candidates[0].test_call_evidence == target.test_call_evidence
    assert "tests/test.cpp" in proposal.candidates[0].reason
    assert proposal.draft is None
    unrelated = attach_test_calls(result.db_path, catalog.header_candidates, ("other-tests",))
    assert unrelated[0].test_reached_api_count == 0


def test_include_clues_do_not_resolve_ambiguous_names_or_shrink_headers(tmp_path):
    for folder in ("one", "two", "tests"):
        (tmp_path / folder).mkdir()
    (tmp_path / "one/api.h").write_text("int a(void);\nint never_called(void);\n")
    (tmp_path / "two/api.h").write_text("int b(void);\n")
    (tmp_path / "tests/test.c").write_text('#include "api.h"\n#include "../one/api.h"\n')
    headers = HeaderCatalogBuilder().build(tmp_path, (), excluded_paths=("tests",))
    assert next(h for h in headers if h.path == "one/api.h").test_references == ("tests/test.c",)
    assert next(h for h in headers if h.path == "one/api.h").declaration_count == 2
    assert not next(h for h in headers if h.path == "two/api.h").test_references


def test_c_linkage_guards_and_body_macros_do_not_hide_a_valid_signature(tmp_path):
    (tmp_path / "api.h").write_text("""#ifndef API_H
#define API_H
#if defined (__cplusplus)
extern "C" {
#endif
void Api_notify(int event);
#ifdef __cplusplus
}
#endif
#endif
""")
    (tmp_path / "api.c").write_text("""void Api_notify(int event) {
    QLIST_FOR_ALL_SAFE(&head, item, next) {
        do_something(item);
    }
}
""")
    headers = HeaderCatalogBuilder().build(
        tmp_path,
        (
            {
                "id": "notify",
                "kind": "function",
                "name": "Api_notify",
                "qualified_name": "Api_notify",
                "file_path": "api.c",
                "start_line": 1,
                "end_line": 5,
                "signature": None,
            },
        ),
    )
    assert headers[0].api_node_ids == ("notify",)
    assert not headers[0].unresolved_declarations
    assert not headers[0].diagnostics

    # Recovering another definition must expose ambiguity, never pick the first.
    (tmp_path / "duplicate.c").write_bytes((tmp_path / "api.c").read_bytes())
    ambiguous = HeaderCatalogBuilder().build(
        tmp_path,
        tuple(
            {
                "id": filename,
                "kind": "function",
                "name": "Api_notify",
                "qualified_name": "Api_notify",
                "file_path": filename,
                "start_line": 1,
                "end_line": 5,
                "signature": None,
            }
            for filename in ("api.c", "duplicate.c")
        ),
    )
    assert not ambiguous[0].api_node_ids
    assert ambiguous[0].unresolved_declarations


def test_linkage_normalization_preserves_offsets_and_unrelated_errors(tmp_path):
    wrapper = b'#ifdef __cplusplus\nextern "C" {\n#endif\n'
    closing = b"#ifdef __cplusplus\n}\n#endif\n"
    for newline in (b"\n", b"\r\n"):
        source = (wrapper + b"void valid(void);\n" + closing).replace(b"\n", newline)
        normalized = HeaderCatalogBuilder._parser_source(source)
        assert len(source) == len(normalized)
        assert normalized.index(b"void valid") == source.index(b"void valid")
        assert [i for i, byte in enumerate(source) if byte in (10, 13)] == [
            i for i, byte in enumerate(normalized) if byte in (10, 13)
        ]
    for unpaired in (wrapper, closing + wrapper):
        assert HeaderCatalogBuilder._parser_source(unpaired) == unpaired
    malformed = wrapper + b"void broken(int;\n" + closing
    path = tmp_path / "malformed.h"
    path.write_bytes(malformed)
    assert HeaderCatalogBuilder()._parse(path)[1]
    conditional = b"#ifdef __cplusplus\nvoid conditional(void);\n#endif\n"
    assert HeaderCatalogBuilder._parser_source(conditional) == conditional
