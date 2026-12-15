# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, replace

from codecoverage_agent.plan import ApiTargetSelector

from ...codegraph import (
    CodeGraphSnapshot,
    GraphEdge,
    GraphNode,
    is_probable_bridge,
    is_under_paths,
    normalize_relative_path,
)
from .gtest_parser import (
    FIXTURE_MACROS,
    PARAMETERIZED_MACROS,
    AstFileFacts,
    FixtureClass,
    LifecycleMethod,
)


def _stable_id(prefix: str, *parts: object) -> str:
    payload = "\0".join(str(part) for part in parts).encode("utf-8")
    return f"{prefix}:{hashlib.sha256(payload).hexdigest()[:32]}"


def _file_key(value: str | None) -> str:
    return normalize_relative_path(value).lower()


@dataclass(slots=True)
class TestInstance:
    test_instance_id: str
    fixture: str
    name: str
    raw_name_expression: str
    macro_kind: str
    file_path: str
    start_line: int
    end_line: int
    registered: bool
    default_enabled: bool
    selected_as_bfs_root: bool
    test_body_node_id: str
    lifecycle: dict[str, str | None] = field(default_factory=dict)


@dataclass(slots=True)
class OverlayGraph:
    nodes: dict[str, GraphNode]
    edges: list[GraphEdge]
    test_instances: list[TestInstance]
    fixture_classes: list[FixtureClass]
    api_nodes: list[GraphNode]
    diagnostics: list[dict]
    api_labels_by_node_id: dict[str, str] = field(default_factory=dict)
    excluded_heuristic_edges: int = 0
    excluded_inactive_build_edges: int = 0
    included_inactive_build_edges: int = 0
    # Name-guess cross-language links: kept apart, never walked for coverage.
    probable_bridge_edges: list[GraphEdge] = field(default_factory=list)


def _nodes_by_location(nodes: list[GraphNode]) -> dict[tuple[str, int | None], list[GraphNode]]:
    """Group graph nodes by file and start line, in graph order."""
    index: dict[tuple[str, int | None], list[GraphNode]] = {}
    for node in nodes:
        index.setdefault((_file_key(node.file_path), node.start_line), []).append(node)
    return index


def _choose_node(
    nodes_at: dict[tuple[str, int | None], list[GraphNode]],
    *,
    name: str,
    file_path: str,
    start_line: int,
    end_line: int,
) -> GraphNode | None:
    candidates = nodes_at.get((_file_key(file_path), start_line), [])
    exact = [node for node in candidates if node.name == name]
    if len(exact) == 1:
        return exact[0]
    ranged = [node for node in candidates if node.end_line == end_line]
    return ranged[0] if len(ranged) == 1 else None


def _effective_method(
    class_name: str,
    names: tuple[str, ...],
    classes: dict[str, FixtureClass],
    seen: set[str] | None = None,
) -> LifecycleMethod | None:
    seen = seen or set()
    if not class_name or class_name in seen:
        return None
    seen.add(class_name)
    record = classes.get(class_name)
    if not record:
        return None
    for name in names:
        match = next((method for method in record.methods if method.name == name), None)
        if match:
            return match
    for base in record.bases:
        match = _effective_method(base, names, classes, seen)
        if match:
            return match
    return None


def _smallest_enclosing_method(
    methods_by_file: dict[str, list[LifecycleMethod]], file_path: str, line: int
) -> LifecycleMethod | None:
    matches = [
        method
        for method in methods_by_file.get(_file_key(file_path), [])
        if method.start_line <= line <= method.end_line
    ]
    return min(matches, key=lambda item: item.end_line - item.start_line, default=None)


def _generic_entry_points(
    snapshot: CodeGraphSnapshot,
    ast_files: list[AstFileFacts],
    gtest_instances: list[TestInstance],
    lifecycle_methods: list[LifecycleMethod],
    test_paths: tuple[str, ...],
    overlay_edges: list[GraphEdge],
) -> list[TestInstance]:
    """Root framework-free tests: Test Path code that no other Test Path code calls.

    This covers plain C test functions, ``main()`` programs and other frameworks.
    Code the GoogleTest adapter already accounts for is skipped, so a disabled or
    compiled-out GoogleTest case does not come back as a generic root.
    """
    if not test_paths:
        return []
    by_id = {node.id: node for node in snapshot.nodes}
    in_tests = {node.id for node in snapshot.nodes if is_under_paths(node.file_path, test_paths)}
    called: set[str] = set()
    for edge in snapshot.edges:
        if (
            edge.provenance != "heuristic"
            and not is_probable_bridge(edge.provenance)
            and edge.source in in_tests
            and edge.source != edge.target
        ):
            called.add(edge.target)
    has_calls = {edge.source for edge in overlay_edges}
    claimed = {item.test_body_node_id for item in gtest_instances}
    claimed.update(method.node_id for method in lifecycle_methods if method.node_id)
    gtest_spans: dict[str, list[tuple[int, int]]] = {}
    for facts in ast_files:
        for test in facts.tests:
            gtest_spans.setdefault(_file_key(test.file_path), []).append(
                (test.start_line, test.end_line)
            )
    gtest_files = {_file_key(facts.relative_path) for facts in ast_files}

    def inside_gtest_case(node: GraphNode) -> bool:
        return node.start_line is not None and any(
            start <= node.start_line <= end
            for start, end in gtest_spans.get(_file_key(node.file_path), [])
        )

    result: list[TestInstance] = []
    for node_id in sorted(in_tests):
        node = by_id[node_id]
        if node_id in called or node_id in claimed:
            continue
        if node.kind in {"function", "method"}:
            if inside_gtest_case(node):
                continue
        elif node.kind == "file":
            # Calls CodeGraph could only attribute to file scope. GoogleTest files
            # are left to the adapter, which reparents them to their real scope.
            if _file_key(node.file_path) in gtest_files or node_id not in has_calls:
                continue
        else:
            continue
        result.append(
            TestInstance(
                test_instance_id=node.id,
                fixture="",
                name=node.label,
                raw_name_expression=node.name,
                macro_kind=node.kind if node.kind == "file" else "function",
                file_path=node.file_path,
                start_line=node.start_line or 0,
                end_line=node.end_line or 0,
                registered=True,
                default_enabled=True,
                selected_as_bfs_root=True,
                test_body_node_id=node.id,
                lifecycle={"testBody": node.id},
            )
        )
    return result


def build_overlay(
    snapshot: CodeGraphSnapshot,
    ast_files: list[AstFileFacts],
    api_targets: tuple[ApiTargetSelector, ...],
    *,
    include_disabled: bool = False,
    current_build_only: bool = False,
    test_paths: tuple[str, ...] = (),
) -> OverlayGraph:
    diagnostics: list[dict] = []
    nodes = {node.id: node for node in snapshot.nodes}
    # Built once: matching a test or method by scanning every node scales with tests x nodes.
    nodes_at = _nodes_by_location(snapshot.nodes)
    classes: dict[str, FixtureClass] = {}
    methods: list[LifecycleMethod] = []
    ast_file_by_path = {_file_key(item.relative_path): item for item in ast_files}
    for file_facts in ast_files:
        for fixture in file_facts.classes:
            existing = classes.get(fixture.name)
            if not existing or len(fixture.methods) > len(existing.methods):
                classes[fixture.name] = fixture
    for fixture in classes.values():
        for method in fixture.methods:
            mapped = _choose_node(
                nodes_at,
                name=method.name,
                file_path=method.file_path,
                start_line=method.start_line,
                end_line=method.end_line,
            )
            if mapped:
                method.node_id = mapped.id
            else:
                method.node_id = _stable_id(
                    "ast-method",
                    method.file_path,
                    method.qualified_name,
                    method.start_line,
                    method.end_line,
                )
                nodes[method.node_id] = GraphNode(
                    id=method.node_id,
                    kind="ast_method",
                    name=method.name,
                    qualified_name=method.qualified_name,
                    file_path=method.file_path,
                    language="cpp",
                    start_line=method.start_line,
                    end_line=method.end_line,
                    start_column=method.start_column,
                    end_column=method.end_column,
                    signature=None,
                    origin="gtest-adapter",
                )
            methods.append(method)
    methods_by_file: dict[str, list[LifecycleMethod]] = {}
    for method in methods:
        methods_by_file.setdefault(_file_key(method.file_path), []).append(method)
    lines_by_file: dict[str, tuple[list[str], list[str]]] = {}

    edges: list[GraphEdge] = []
    edge_keys: set[tuple] = set()

    def add_edge(edge: GraphEdge) -> None:
        key = (edge.source, edge.target, edge.kind, edge.line, edge.column, edge.phase)
        if key not in edge_keys:
            edge_keys.add(key)
            edges.append(edge)

    excluded_heuristic = 0
    excluded_inactive_build = 0
    included_inactive_build = 0
    probable_bridges: list[GraphEdge] = []
    for edge in snapshot.edges:
        if edge.provenance == "heuristic":
            excluded_heuristic += 1
            continue
        if is_probable_bridge(edge.provenance):
            probable_bridges.append(edge)
            continue
        source = nodes.get(edge.source)
        source_key = _file_key(source.file_path) if source else ""
        ast_file = ast_file_by_path.get(source_key) if source else None
        inactive_in_selected_build = False
        if ast_file and edge.line is not None:
            if source_key not in lines_by_file:
                lines_by_file[source_key] = (
                    ast_file.source.splitlines(),
                    ast_file.active_source.splitlines(),
                )
            original_lines, active_lines = lines_by_file[source_key]
            original_line = (
                original_lines[edge.line - 1] if 0 < edge.line <= len(original_lines) else ""
            )
            active_line = active_lines[edge.line - 1] if 0 < edge.line <= len(active_lines) else ""
            if original_line.strip() and not active_line.strip():
                inactive_in_selected_build = True
                if current_build_only:
                    excluded_inactive_build += 1
                    continue
                included_inactive_build += 1
        candidate_edge = replace(
            edge,
            build_activity=(
                "inactive_in_selected_build_but_included_as_candidate"
                if inactive_in_selected_build
                else "active_or_not_build_conditioned"
            ),
        )
        add_edge(candidate_edge)
        if not source or source.kind != "file" or edge.line is None:
            continue
        enclosing = _smallest_enclosing_method(methods_by_file, source.file_path, edge.line)
        if enclosing and enclosing.node_id:
            add_edge(
                GraphEdge(
                    id=_stable_id(
                        "overlay-edge", enclosing.node_id, edge.target, edge.line, edge.column
                    ),
                    source=enclosing.node_id,
                    target=edge.target,
                    kind="ast_reparented_call",
                    line=edge.line,
                    column=edge.column,
                    provenance="gtest-adapter/tree-sitter",
                    metadata=edge.metadata,
                    origin="gtest-adapter",
                    build_activity=candidate_edge.build_activity,
                )
            )

    method_by_qualified_name = {method.qualified_name: method for method in methods}
    source_by_path = {facts.relative_path: facts.active_source for facts in ast_files}
    lifecycle_call_pattern = re.compile(
        r"\b([A-Za-z_]\w*)::"
        r"(SetUp|TearDown|SetUpTestCase|TearDownTestCase|SetUpTestSuite|TearDownTestSuite)\s*\("
    )
    for method in methods:
        if not method.node_id:
            continue
        source = source_by_path.get(method.file_path)
        if not source:
            continue
        lines = source.splitlines()
        method_source = "\n".join(lines[method.start_line - 1 : method.end_line])
        for match in lifecycle_call_pattern.finditer(method_source):
            target = method_by_qualified_name.get(f"{match.group(1)}::{match.group(2)}")
            if not target or not target.node_id:
                diagnostics.append(
                    {
                        "code": "LIFECYCLE_BASE_METHOD_NOT_FOUND",
                        "source": method.qualified_name,
                        "target": f"{match.group(1)}::{match.group(2)}",
                    }
                )
                continue
            relative_line = method_source.count("\n", 0, match.start())
            call_line = method.start_line + relative_line
            add_edge(
                GraphEdge(
                    id=_stable_id("ast-call", method.node_id, target.node_id, call_line),
                    source=method.node_id,
                    target=target.node_id,
                    kind="ast_resolved_call",
                    line=call_line,
                    column=1,
                    provenance="gtest-adapter/tree-sitter",
                    origin="gtest-adapter",
                )
            )

    test_instances: list[TestInstance] = []
    instantiated_suites = {item for facts in ast_files for item in facts.instantiated_suites}
    for file_facts in ast_files:
        for test in file_facts.tests:
            body = _choose_node(
                nodes_at,
                name=test.macro_kind,
                file_path=test.file_path,
                start_line=test.start_line,
                end_line=test.end_line,
            )
            if not body:
                body_id = _stable_id(
                    "ast-test-body",
                    test.file_path,
                    test.start_line,
                    test.end_line,
                    file_facts.content_hash,
                )
                body = GraphNode(
                    id=body_id,
                    kind="ast_test_body",
                    name=test.macro_kind,
                    qualified_name=f"{test.fixture}.{test.resolved_name or test.raw_name_expression}",
                    file_path=test.file_path,
                    language="cpp",
                    start_line=test.start_line,
                    end_line=test.end_line,
                    start_column=test.start_column,
                    end_column=test.end_column,
                    signature=None,
                    origin="gtest-adapter",
                )
                nodes[body.id] = body
            instance_id = _stable_id(
                "gtest-instance",
                test.file_path,
                test.start_line,
                test.fixture,
                test.resolved_name or test.raw_name_expression,
            )
            instance_node = GraphNode(
                id=instance_id,
                kind="gtest_instance",
                name=test.resolved_name or test.raw_name_expression,
                qualified_name=f"{test.fixture}.{test.resolved_name or test.raw_name_expression}",
                file_path=test.file_path,
                language="cpp",
                start_line=test.start_line,
                end_line=test.end_line,
                start_column=test.start_column,
                end_column=test.end_column,
                signature=None,
                origin="gtest-adapter",
            )
            nodes[instance_id] = instance_node
            uses_fixture = test.macro_kind in FIXTURE_MACROS
            setup = _effective_method(test.fixture, ("SetUp",), classes) if uses_fixture else None
            teardown = (
                _effective_method(test.fixture, ("TearDown",), classes) if uses_fixture else None
            )
            suite_setup = (
                _effective_method(test.fixture, ("SetUpTestSuite", "SetUpTestCase"), classes)
                if uses_fixture
                else None
            )
            suite_teardown = (
                _effective_method(test.fixture, ("TearDownTestSuite", "TearDownTestCase"), classes)
                if uses_fixture
                else None
            )
            phases = [
                (suite_setup.node_id if suite_setup else None, "before_suite"),
                (setup.node_id if setup else None, "before_test"),
                (body.id, "test_body"),
                (teardown.node_id if teardown else None, "after_test"),
                (suite_teardown.node_id if suite_teardown else None, "after_suite"),
            ]
            for target, phase in phases:
                if target:
                    add_edge(
                        GraphEdge(
                            id=_stable_id("framework-edge", instance_id, target, phase),
                            source=instance_id,
                            target=target,
                            kind="framework_invokes",
                            provenance="gtest-adapter/1.0",
                            origin="gtest-adapter",
                            phase=phase,
                        )
                    )
            instantiated = (
                test.macro_kind not in PARAMETERIZED_MACROS
                or (test.macro_kind, test.fixture) in instantiated_suites
            )
            if not instantiated:
                diagnostics.append(
                    {
                        "code": "GTEST_SUITE_NOT_INSTANTIATED",
                        "filePath": test.file_path,
                        "line": test.start_line,
                        "fixture": test.fixture,
                        "macro": test.macro_kind,
                    }
                )
            registered = bool(
                test.resolved_name and test.compiled_in_build_context and instantiated
            )
            test_instances.append(
                TestInstance(
                    test_instance_id=instance_id,
                    fixture=test.fixture,
                    name=test.resolved_name or test.raw_name_expression,
                    raw_name_expression=test.raw_name_expression,
                    macro_kind=test.macro_kind,
                    file_path=test.file_path,
                    start_line=test.start_line,
                    end_line=test.end_line,
                    registered=registered,
                    default_enabled=test.default_enabled,
                    selected_as_bfs_root=registered and (test.default_enabled or include_disabled),
                    test_body_node_id=body.id,
                    lifecycle={
                        "suiteSetup": suite_setup.node_id if suite_setup else None,
                        "setup": setup.node_id if setup else None,
                        "testBody": body.id,
                        "teardown": teardown.node_id if teardown else None,
                        "suiteTeardown": suite_teardown.node_id if suite_teardown else None,
                    },
                )
            )

    test_instances.extend(
        _generic_entry_points(snapshot, ast_files, test_instances, methods, test_paths, edges)
    )

    api_nodes: list[GraphNode] = []
    api_labels_by_node_id: dict[str, str] = {}
    functions_by_id: dict[str, list[GraphNode]] = {}
    for node in snapshot.nodes:
        if node.kind in {"function", "method"}:
            functions_by_id.setdefault(node.id, []).append(node)
    for selector in api_targets:
        # Every selector carries the node ID Intake froze, so it narrows the search first.
        matches = list(functions_by_id.get(selector.node_id, []))
        match_fields: list[str] = ["nodeId"]
        if selector.qualified_name:
            matches = [node for node in matches if node.qualified_name == selector.qualified_name]
            match_fields.append("qualifiedName")
        if selector.name:
            matches = [node for node in matches if node.name == selector.name]
            match_fields.append("name")
        if selector.signature:
            # Intake may recover a signature the graph omitted; the node ID is then the anchor.
            matches = [
                node
                for node in matches
                if node.signature == selector.signature or (selector.node_id and not node.signature)
            ]
            match_fields.append("signature")
        if selector.file_path:
            matches = [
                node
                for node in matches
                if _file_key(node.file_path) == _file_key(selector.file_path)
            ]
            match_fields.append("filePath")
        match_kind = "+".join(match_fields)
        if len(matches) == 1:
            node = matches[0]
            if node.id not in api_labels_by_node_id:
                api_nodes.append(node)
                api_labels_by_node_id[node.id] = selector.label
            else:
                diagnostics.append(
                    {
                        "code": "TARGET_API_DUPLICATE",
                        "apiName": selector.label,
                        "nodeId": node.id,
                    }
                )
        else:
            diagnostics.append(
                {
                    "code": "TARGET_API_NOT_FOUND" if not matches else "TARGET_API_AMBIGUOUS",
                    "apiName": selector.label,
                    "selector": selector.model_dump(by_alias=True, exclude_none=True),
                    "matchKind": match_kind,
                    "matchCount": len(matches),
                }
            )
    return OverlayGraph(
        nodes=nodes,
        edges=edges,
        test_instances=test_instances,
        fixture_classes=list(classes.values()),
        api_nodes=api_nodes,
        diagnostics=diagnostics,
        api_labels_by_node_id=api_labels_by_node_id,
        excluded_heuristic_edges=excluded_heuristic,
        excluded_inactive_build_edges=excluded_inactive_build,
        included_inactive_build_edges=included_inactive_build,
        probable_bridge_edges=probable_bridges,
    )
