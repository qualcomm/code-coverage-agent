# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from dataclasses import replace
from pathlib import Path

from codecoverage_agent.codegraph import (
    CodeGraphSnapshot,
    GraphEdge,
    GraphNode,
)
from codecoverage_agent.coverage.engine import bfs as bfs_module
from codecoverage_agent.coverage.engine import overlay as overlay_module
from codecoverage_agent.coverage.engine.bfs import forward_bfs
from codecoverage_agent.coverage.engine.gtest_parser import parse_gtest_sources
from codecoverage_agent.coverage.engine.overlay import OverlayGraph, build_overlay
from codecoverage_agent.coverage.engine.overlay import TestInstance as GTestInstance
from codecoverage_agent.plan import ApiTargetSelector


def node(node_id: str, name: str, file_path: str, kind: str = "function") -> GraphNode:
    return GraphNode(
        id=node_id,
        kind=kind,
        name=name,
        qualified_name=name,
        file_path=file_path,
        language="cpp",
        start_line=1,
        end_line=2,
        start_column=1,
        end_column=1,
        signature=None,
    )


def test_forward_bfs_classifies_direct_and_indirect_paths() -> None:
    nodes = {
        "test-a": node("test-a", "Suite.Direct", "tests/direct.cpp", "gtest_instance"),
        "body-a": node("body-a", "DirectBody", "tests/direct.cpp"),
        "api-a": node("api-a", "ApiA", "src/api.cpp"),
        "test-b": node("test-b", "Suite.Indirect", "tests/indirect.cpp", "gtest_instance"),
        "body-b": node("body-b", "IndirectBody", "tests/indirect.cpp"),
        "helper": node("helper", "helper", "src/helper.cpp"),
        "api-b": node("api-b", "ApiB", "src/api.cpp"),
    }
    edges = [
        GraphEdge("e1", "test-a", "body-a", "framework_invokes"),
        GraphEdge("e2", "body-a", "api-a", "calls", line=2),
        GraphEdge("e3", "test-b", "body-b", "framework_invokes"),
        GraphEdge("e4", "body-b", "helper", "calls", line=2),
        GraphEdge("e5", "helper", "api-b", "calls", line=3),
    ]
    instances = [
        GTestInstance(
            "test-a",
            "Suite",
            "Direct",
            "Direct",
            "TEST",
            "tests/direct.cpp",
            1,
            3,
            True,
            True,
            True,
            "body-a",
        ),
        GTestInstance(
            "test-b",
            "Suite",
            "Indirect",
            "Indirect",
            "TEST",
            "tests/indirect.cpp",
            1,
            3,
            True,
            True,
            True,
            "body-b",
        ),
    ]
    overlay = OverlayGraph(
        nodes=nodes,
        edges=edges,
        test_instances=instances,
        fixture_classes=[],
        api_nodes=[nodes["api-a"], nodes["api-b"]],
        diagnostics=[],
    )
    result = forward_bfs(overlay, 10, ("tests",))
    relations = {item.api_name: item.relation for item in result.results}
    assert relations == {"ApiA": "direct", "ApiB": "indirect"}


def test_overlay_resolves_overload_by_qualified_name_and_signature() -> None:
    first = node("connect-int", "connect", "src/client.cpp")
    first = replace(
        first,
        qualified_name="Client::connect",
        signature="int Client::connect(int)",
    )
    second = node("connect-string", "connect", "src/client.cpp")
    second = replace(
        second,
        qualified_name="Client::connect",
        signature="int Client::connect(const char*)",
    )
    snapshot = CodeGraphSnapshot(nodes=[first, second], edges=[])

    overlay = build_overlay(
        snapshot,
        [],
        (
            ApiTargetSelector(
                nodeId="connect-string",
                qualifiedName="Client::connect",
                signature="int Client::connect(const char*)",
            ),
        ),
    )

    assert [item.id for item in overlay.api_nodes] == ["connect-string"]
    assert overlay.api_labels_by_node_id == {"connect-string": "int Client::connect(const char*)"}


def test_overlay_treats_all_supplied_selector_fields_as_constraints() -> None:
    target = node("connect-int", "connect", "src/client.cpp")
    target = replace(target, qualified_name="Client::connect")

    overlay = build_overlay(
        CodeGraphSnapshot(nodes=[target], edges=[]),
        [],
        (
            ApiTargetSelector(
                nodeId="connect-int",
                qualifiedName="Other::connect",
            ),
        ),
    )

    assert overlay.api_nodes == []
    assert overlay.diagnostics[0]["code"] == "TARGET_API_NOT_FOUND"
    assert overlay.diagnostics[0]["matchKind"] == "nodeId+qualifiedName"


class _CountingNodes(list):
    """A node list that counts the passes made over it."""

    passes = 0

    def __iter__(self):
        self.passes += 1
        return super().__iter__()


def test_overlay_work_grows_with_the_graph_not_tests_times_nodes(
    tmp_path: Path, monkeypatch
) -> None:
    tests, apis = 60, 200
    lines = [
        "#include <gtest/gtest.h>",
        "class Fixture : public ::testing::Test {",
        " protected:",
        "  void SetUp() override {}",
        "};",
    ]
    call_lines = []
    for index in range(tests):
        lines.append(f"TEST_F(Fixture, Case{index}) {{")
        call_lines.append(len(lines) + 1)
        lines += [f"  api_{index}();", "}"]
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "cases.cpp").write_text("\n".join(lines) + "\n")
    graph_nodes = _CountingNodes(
        [
            node("file:cases", "tests/cases.cpp", "tests/cases.cpp", "file"),
            *(
                node(f"api-{index}", f"api_{index}", f"src/m{index % 50}.cpp")
                for index in range(2000)
            ),
        ]
    )
    edges = [
        GraphEdge(f"e{index}", "file:cases", f"api-{index}", "calls", line=line)
        for index, line in enumerate(call_lines)
    ]
    file_keys = 0
    original_file_key = overlay_module._file_key

    def counting_file_key(value):
        nonlocal file_keys
        file_keys += 1
        return original_file_key(value)

    monkeypatch.setattr(overlay_module, "_file_key", counting_file_key)
    overlay = build_overlay(
        CodeGraphSnapshot(nodes=graph_nodes, edges=edges),
        parse_gtest_sources(tmp_path, ("tests",), {}),
        tuple(
            ApiTargetSelector(nodeId=f"api-{index}", name=f"api_{index}") for index in range(apis)
        ),
        test_paths=("tests",),
    )

    assert len(overlay.test_instances) == tests
    assert len(overlay.api_nodes) == apis
    # Matching each test, method and API used to rescan every graph node.
    assert graph_nodes.passes < 10
    assert file_keys <= 3 * (len(graph_nodes) + len(edges) + tests)


def entry_overlay() -> OverlayGraph:
    nodes = {
        key: node(
            key,
            "SameSuite.SameTest" if key.startswith("test-") else key,
            "tests/shared.cpp" if key.startswith(("test-", "body-")) else "src/api.cpp",
            "gtest_instance" if key.startswith("test-") else "function",
        )
        for key in [
            "test-a",
            "test-b",
            "test-c",
            "test-disabled",
            "test-unregistered",
            "body-a",
            "body-b",
            "body-c",
            "middle",
            "helper",
            "api-int",
            "api-string",
        ]
    }
    edges = [
        GraphEdge("a-body", "test-a", "body-a", "framework_invokes", phase="test_body"),
        GraphEdge("a-api", "body-a", "api-int", "calls", line=17),
        GraphEdge("a-helper", "body-a", "helper", "calls", line=18),
        GraphEdge("b-body", "test-b", "body-b", "framework_invokes", phase="test_body"),
        GraphEdge("b-helper", "body-b", "helper", "calls", line=27),
        GraphEdge("b-helper-duplicate", "body-b", "helper", "calls", line=28),
        GraphEdge("c-body", "test-c", "body-c", "framework_invokes", phase="test_body"),
        GraphEdge("c-middle", "body-c", "middle", "calls"),
        GraphEdge("middle-helper", "middle", "helper", "calls"),
        GraphEdge("helper-api", "helper", "api-int", "calls", line=70),
        GraphEdge("recursive", "helper", "body-b", "calls"),
        GraphEdge("disabled-api", "test-disabled", "api-string", "calls"),
        GraphEdge("unregistered-api", "test-unregistered", "api-string", "calls"),
    ]
    instances = [
        GTestInstance(
            key,
            "SameSuite",
            "SameTest",
            "SameTest",
            "TEST",
            "tests/shared.cpp",
            1,
            3,
            key != "test-disabled",
            key != "test-unregistered",
            key not in {"test-disabled", "test-unregistered"},
            None,
        )
        for key in ["test-a", "test-b", "test-c", "test-disabled", "test-unregistered"]
    ]
    return OverlayGraph(
        nodes=nodes,
        edges=edges,
        test_instances=instances,
        fixture_classes=[],
        api_nodes=[nodes["api-int"], nodes["api-string"]],
        diagnostics=[],
    )


def test_all_entries_survive_shared_helpers_and_keep_shortest_paths() -> None:
    result = forward_bfs(entry_overlay(), 12, ("tests",))
    entries = {item.test_node_id: item for item in result.test_entry_paths_by_api["api-int"]}
    assert set(entries) == {"test-a", "test-b", "test-c"}
    assert [step.node_id for step in entries["test-a"].call_chain] == [
        "test-a",
        "body-a",
        "api-int",
    ]
    assert [step.node_id for step in entries["test-b"].call_chain] == [
        "test-b",
        "body-b",
        "helper",
        "api-int",
    ]
    assert entries["test-a"].relation == "direct"
    assert entries["test-b"].relation == "indirect"
    assert entries["test-b"].call_chain[2].incoming_edge["line"] == 27
    assert entries["test-b"].call_chain[1].incoming_edge["phase"] == "test_body"
    assert result.test_entry_paths_by_api["api-string"] == []
    representative = next(item for item in result.results if item.api_node_id == "api-int")
    assert representative.test_instance_id == "test-a"
    assert representative.relation == "direct"
    for entry in entries.values():
        ids = [step.node_id for step in entry.call_chain]
        assert len(ids) == len(set(ids))


def test_entry_search_respects_each_roots_depth_budget() -> None:
    result = forward_bfs(entry_overlay(), 3, ("tests",))
    assert {entry.test_node_id for entry in result.test_entry_paths_by_api["api-int"]} == {
        "test-a",
        "test-b",
    }
    assert "test-c" in result.roots
    assert forward_bfs(entry_overlay(), 1, ("tests",)).test_entry_paths_by_api["api-int"] == []


def test_entry_paths_are_deterministic_under_input_reordering() -> None:
    overlay = entry_overlay()
    before = forward_bfs(overlay, 12, ("tests",))
    overlay.edges.reverse()
    overlay.test_instances.reverse()
    overlay.api_nodes.reverse()
    after = forward_bfs(overlay, 12, ("tests",))
    assert {
        key: [entry.model_dump() for entry in entries]
        for key, entries in before.test_entry_paths_by_api.items()
    } == {
        key: [entry.model_dump() for entry in entries]
        for key, entries in after.test_entry_paths_by_api.items()
    }


def test_generic_root_can_itself_be_a_selected_api() -> None:
    target = node("entry-api", "entry_api", "tests/entry.c")
    overlay = build_overlay(
        CodeGraphSnapshot(nodes=[target], edges=[]),
        [],
        (ApiTargetSelector(nodeId=target.id, name=target.name),),
        test_paths=("tests",),
    )
    result = forward_bfs(overlay, 12, ("tests",))
    entries = result.test_entry_paths_by_api[target.id]
    assert len(entries) == 1
    assert entries[0].test_node_id == target.id
    assert [step.node_id for step in entries[0].call_chain] == [target.id]
    assert entries[0].relation == result.results[0].relation


def test_entry_paths_keep_the_shortest_entries_and_count_all(monkeypatch) -> None:
    monkeypatch.setattr(bfs_module, "MAX_ENTRY_PATHS_PER_API", 3)
    nodes = {"api": node("api", "api", "src/api.cpp"), "helper": node("helper", "h", "src/h.cpp")}
    edges = [GraphEdge("helper-api", "helper", "api", "calls")]
    instances = []
    for index in range(8):
        key = f"test-{index}"
        nodes[key] = node(key, key, f"tests/t{index}.cpp", "gtest_instance")
        # Even tests call the API directly, odd tests through the helper.
        target = "api" if index % 2 == 0 else "helper"
        edges.append(GraphEdge(f"{key}-call", key, target, "calls"))
        instances.append(
            GTestInstance(
                key, "Suite", key, key, "TEST", f"tests/t{index}.cpp", 1, 3, True, True, True, None
            )
        )
    overlay = OverlayGraph(
        nodes=nodes,
        edges=edges,
        test_instances=instances,
        fixture_classes=[],
        api_nodes=[nodes["api"]],
        diagnostics=[],
    )
    result = forward_bfs(overlay, 12, ("tests",))
    assert result.test_entry_counts_by_api["api"] == 8
    assert [entry.test_node_id for entry in result.test_entry_paths_by_api["api"]] == [
        "test-0",
        "test-2",
        "test-4",
    ]


def test_entry_pruning_matches_an_unpruned_search() -> None:
    overlay = entry_overlay()
    for depth in range(1, 6):
        result = forward_bfs(overlay, depth, ("tests",))
        for api in overlay.api_nodes:
            expected = set()
            for root in result.roots:
                seen, frontier = {root}, [root]
                for _ in range(depth):
                    frontier = [
                        edge.target
                        for current in frontier
                        for edge in overlay.edges
                        if edge.source == current and edge.target not in seen
                    ]
                    seen.update(frontier)
                if api.id in seen:
                    expected.add(root)
            found = {entry.test_node_id for entry in result.test_entry_paths_by_api[api.id]}
            assert found == expected
            assert result.test_entry_counts_by_api[api.id] == len(expected)
