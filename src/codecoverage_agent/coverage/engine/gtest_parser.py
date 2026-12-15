# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

import tree_sitter_cpp
from tree_sitter import Language, Node, Parser

from ...codegraph import normalize_relative_path

LIFECYCLE_METHODS = {
    "SetUp",
    "TearDown",
    "SetUpTestCase",
    "TearDownTestCase",
    "SetUpTestSuite",
    "TearDownTestSuite",
}

# Macros that define a test body. Fixture-based ones get SetUp/TearDown phases;
# parameterized ones run only when their suite is instantiated.
TEST_MACROS = ("TYPED_TEST_P", "TYPED_TEST", "TEST_P", "TEST_F", "TEST")
FIXTURE_MACROS = frozenset({"TEST_F", "TEST_P", "TYPED_TEST", "TYPED_TEST_P"})
PARAMETERIZED_MACROS = frozenset({"TEST_P", "TYPED_TEST_P"})
_TEST_HEADER = re.compile(rf"\b({'|'.join(TEST_MACROS)})\s*\((.*)\)\s*$", re.DOTALL)
_GTEST_SOURCE = re.compile(rf"\b(?:{'|'.join(TEST_MACROS)})\s*\(|\btesting::Test\b")
_INSTANTIATIONS = (
    ("TEST_P", re.compile(r"\bINSTANTIATE_TEST_(?:SUITE|CASE)_P\s*\(\s*\w*\s*,\s*([A-Za-z_]\w*)")),
    (
        "TYPED_TEST_P",
        re.compile(r"\bINSTANTIATE_TYPED_TEST_(?:SUITE|CASE)_P\s*\(\s*\w*\s*,\s*([A-Za-z_]\w*)"),
    ),
)


@dataclass(slots=True)
class LifecycleMethod:
    class_name: str
    name: str
    qualified_name: str
    file_path: str
    start_line: int
    end_line: int
    start_column: int
    end_column: int
    node_id: str | None = None


@dataclass(slots=True)
class FixtureClass:
    name: str
    file_path: str
    start_line: int
    end_line: int
    bases: list[str] = field(default_factory=list)
    methods: list[LifecycleMethod] = field(default_factory=list)


@dataclass(slots=True)
class GTestCase:
    macro_kind: str
    fixture: str
    raw_name_expression: str
    resolved_name: str | None
    default_enabled: bool
    compiled_in_build_context: bool
    file_path: str
    start_line: int
    end_line: int
    body_start_line: int
    body_end_line: int
    start_column: int
    end_column: int
    resolution_error: str | None = None


@dataclass(slots=True)
class AstFileFacts:
    relative_path: str
    source: str
    active_source: str
    content_hash: str
    classes: list[FixtureClass]
    tests: list[GTestCase]
    diagnostics: list[dict] = field(default_factory=list)
    # (macro kind, fixture) pairs instantiated by INSTANTIATE_*_P in this file.
    instantiated_suites: set[tuple[str, str]] = field(default_factory=set)


def discover_cpp_files(project_root: Path, test_paths: tuple[str, ...]) -> list[Path]:
    extensions = {".cc", ".cpp", ".cxx"}
    result: list[Path] = []
    for relative in test_paths:
        directory = project_root / relative
        if not directory.is_dir():
            raise FileNotFoundError(f"Test path does not exist: {directory}")
        result.extend(path for path in directory.rglob("*") if path.suffix.lower() in extensions)
    return sorted(set(result))


def _walk(node: Node):
    yield node
    for child in node.named_children:
        yield from _walk(child)


def _text(source: bytes, node: Node) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _split_arguments(value: str) -> list[str]:
    arguments: list[str] = []
    depth = 0
    start = 0
    for index, character in enumerate(value):
        if character in "([{<":
            depth += 1
        elif character in ")]}>":
            depth = max(0, depth - 1)
        elif character == "," and depth == 0:
            arguments.append(value[start:index].strip())
            start = index + 1
    arguments.append(value[start:].strip())
    return arguments


def _parse_test_header(header: str) -> tuple[str, list[str]] | None:
    match = _TEST_HEADER.search(header)
    if not match:
        return None
    return match.group(1), _split_arguments(match.group(2))


def _macros(source: str) -> tuple[dict[str, str], dict[str, tuple[list[str], str]]]:
    objects: dict[str, str] = {}
    functions: dict[str, tuple[list[str], str]] = {}
    for line in source.splitlines():
        function_match = re.match(r"\s*#\s*define\s+(\w+)\(([^)]*)\)\s+(.+)$", line)
        if function_match:
            functions[function_match.group(1)] = (
                [item.strip() for item in function_match.group(2).split(",") if item.strip()],
                function_match.group(3).strip(),
            )
            continue
        object_match = re.match(r"\s*#\s*define\s+(\w+)\s+(.+)$", line)
        if object_match:
            objects[object_match.group(1)] = object_match.group(2).strip()
    return objects, functions


def _resolve_test_name(expression: str, source: str) -> str | None:
    expression = expression.strip()
    if re.fullmatch(r"[A-Za-z_]\w*", expression):
        objects, _ = _macros(source)
        expanded = objects.get(expression, expression).strip()
        return expanded if re.fullmatch(r"[A-Za-z_]\w*", expanded) else None
    invocation = re.fullmatch(r"([A-Za-z_]\w*)\s*\((.*)\)", expression, re.DOTALL)
    if not invocation:
        return None
    _, functions = _macros(source)
    definition = functions.get(invocation.group(1))
    if not definition:
        return None
    parameters, body = definition
    arguments = _split_arguments(invocation.group(2))
    if len(parameters) != len(arguments):
        return None
    for parameter, argument in zip(parameters, arguments, strict=True):
        body = re.sub(rf"\b{re.escape(parameter)}\b", argument, body)
    body = re.sub(r"\s*##\s*", "", body).strip()
    return body if re.fullmatch(r"[A-Za-z_]\w*", body) else None


def _evaluate_if_expression(expression: str, defines: dict[str, str]) -> bool | None:
    value = re.sub(
        r"defined\s*\(\s*([A-Za-z_]\w*)\s*\)",
        lambda match: "1" if match.group(1) in defines else "0",
        expression,
    )
    value = re.sub(
        r"defined\s+([A-Za-z_]\w*)",
        lambda match: "1" if match.group(1) in defines else "0",
        value,
    )

    def replace_identifier(match: re.Match[str]) -> str:
        name = match.group(0)
        raw = defines.get(name, "0")
        return raw if re.fullmatch(r"[-+]?\d+", raw.strip()) else "1" if name in defines else "0"

    value = re.sub(r"\b[A-Za-z_]\w*\b", replace_identifier, value)
    value = value.replace("&&", " and ").replace("||", " or ")
    value = re.sub(r"!\s*(?!=)", " not ", value)
    if not re.fullmatch(r"[\d\s()+\-*/%<>=!&|.a-z]+", value):
        return None
    try:
        return bool(eval(value, {"__builtins__": {}}, {}))  # noqa: S307 - expression is reduced to numbers/operators.
    except (SyntaxError, TypeError, ValueError, ZeroDivisionError):
        return None


def _blank_line(line: str) -> str:
    return "".join(
        "\r" if character == "\r" else "\n" if character == "\n" else " " for character in line
    )


def preprocess_for_ast(
    source: str,
    build_defines: dict[str, str],
    diagnostics: list[dict] | None = None,
    file_path: str | None = None,
) -> str:
    defines = dict(build_defines)
    output: list[str] = []
    stack: list[dict[str, bool]] = []
    active = True
    for line_number, original in enumerate(source.splitlines(keepends=True), start=1):
        stripped = original.strip()
        directive = re.match(r"#\s*(if|ifdef|ifndef|elif|else|endif|define|undef)\b(.*)", stripped)
        if directive:
            command = directive.group(1)
            argument = directive.group(2).strip()
            if command in {"if", "ifdef", "ifndef"}:
                if command == "ifdef":
                    condition = argument in defines
                elif command == "ifndef":
                    condition = argument not in defines
                else:
                    evaluated = _evaluate_if_expression(argument, defines)
                    if evaluated is None and diagnostics is not None:
                        diagnostics.append(
                            {
                                "code": "UNSUPPORTED_PREPROCESSOR_EXPRESSION",
                                "filePath": file_path,
                                "line": line_number,
                                "expression": argument,
                            }
                        )
                    condition = evaluated if evaluated is not None else False
                frame = {
                    "parent": active,
                    "taken": active and condition,
                    "active": active and condition,
                }
                stack.append(frame)
                active = frame["active"]
            elif command == "elif" and stack:
                frame = stack[-1]
                evaluated = _evaluate_if_expression(argument, defines)
                if evaluated is None and diagnostics is not None:
                    diagnostics.append(
                        {
                            "code": "UNSUPPORTED_PREPROCESSOR_EXPRESSION",
                            "filePath": file_path,
                            "line": line_number,
                            "expression": argument,
                        }
                    )
                condition = not frame["taken"] and bool(evaluated)
                frame["active"] = frame["parent"] and condition
                frame["taken"] = frame["taken"] or frame["active"]
                active = frame["active"]
            elif command == "else" and stack:
                frame = stack[-1]
                frame["active"] = frame["parent"] and not frame["taken"]
                frame["taken"] = True
                active = frame["active"]
            elif command == "endif" and stack:
                stack.pop()
                active = stack[-1]["active"] if stack else True
            elif command == "define" and active:
                definition = re.match(r"([A-Za-z_]\w*)(?:\s+(.*))?$", argument)
                if definition and "(" not in definition.group(1):
                    defines[definition.group(1)] = (definition.group(2) or "1").strip()
            elif command == "undef" and active:
                defines.pop(argument, None)
            output.append(_blank_line(original))
            continue
        output.append(original if active else _blank_line(original))
    return "".join(output)


def _declarator_name(source: bytes, node: Node) -> str | None:
    declarator = node.child_by_field_name("declarator")
    if not declarator:
        return None
    identifiers = [
        child for child in _walk(declarator) if child.type in {"identifier", "field_identifier"}
    ]
    return _text(source, identifiers[-1]) if identifiers else None


def _class_facts(source: bytes, node: Node, relative_path: str) -> FixtureClass | None:
    name_node = node.child_by_field_name("name")
    if not name_node:
        return None
    name = _text(source, name_node).strip()
    header = _text(source, node).split("{", 1)[0]
    bases: list[str] = []
    if ":" in header:
        base_text = header.split(":", 1)[1]
        bases = [
            re.sub(r"\b(public|protected|private|virtual)\b", "", item).strip().split("::")[-1]
            for item in base_text.split(",")
        ]
        bases = [item for item in bases if item]
    methods: list[LifecycleMethod] = []
    for child in _walk(node):
        if child.type != "function_definition":
            continue
        method_name = _declarator_name(source, child)
        if method_name not in LIFECYCLE_METHODS:
            continue
        methods.append(
            LifecycleMethod(
                class_name=name,
                name=method_name,
                qualified_name=f"{name}::{method_name}",
                file_path=relative_path,
                start_line=child.start_point[0] + 1,
                end_line=child.end_point[0] + 1,
                start_column=child.start_point[1] + 1,
                end_column=child.end_point[1] + 1,
            )
        )
    return FixtureClass(
        name=name,
        file_path=relative_path,
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        bases=bases,
        methods=methods,
    )


def _matching_brace(source: str, opening: int) -> int | None:
    depth = 0
    index = opening
    quote: str | None = None
    escaped = False
    while index < len(source):
        character = source[index]
        following = source[index + 1] if index + 1 < len(source) else ""
        if quote:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                quote = None
            index += 1
            continue
        if character in {'"', "'"}:
            quote = character
        elif character == "/" and following == "/":
            newline = source.find("\n", index + 2)
            index = len(source) if newline < 0 else newline
            continue
        elif character == "/" and following == "*":
            closing = source.find("*/", index + 2)
            index = len(source) if closing < 0 else closing + 2
            continue
        elif character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


def _line_number(source: str, offset: int) -> int:
    return source.count("\n", 0, offset) + 1


def _regex_fixture_classes(source: str, relative_path: str) -> list[FixtureClass]:
    classes: list[FixtureClass] = []
    pattern = re.compile(r"\bclass\s+([A-Za-z_]\w*)\s*(?:\:\s*([^\{]+))?\s*\{")
    for match in pattern.finditer(source):
        closing = _matching_brace(source, match.end() - 1)
        if closing is None:
            continue
        name = match.group(1)
        base_text = match.group(2) or ""
        bases = [
            re.sub(r"\b(public|protected|private|virtual)\b", "", item).strip().split("::")[-1]
            for item in base_text.split(",")
        ]
        bases = [item for item in bases if item]
        body = source[match.end() : closing]
        methods: list[LifecycleMethod] = []
        method_pattern = re.compile(
            r"(?:^|[;}]|\b(?:public|protected|private):)\s*"
            r"(?:static\s+)?(?:virtual\s+)?(?:void|auto)\s+"
            r"(SetUp|TearDown|SetUpTestCase|TearDownTestCase|SetUpTestSuite|TearDownTestSuite)\s*"
            r"\([^)]*\)[^{;]*\{",
            re.MULTILINE,
        )
        for method_match in method_pattern.finditer(body):
            absolute_open = match.end() + method_match.end() - 1
            method_close = _matching_brace(source, absolute_open)
            if method_close is None or method_close > closing:
                continue
            method_start = match.end() + method_match.start()
            method_name = method_match.group(1)
            methods.append(
                LifecycleMethod(
                    class_name=name,
                    name=method_name,
                    qualified_name=f"{name}::{method_name}",
                    file_path=relative_path,
                    start_line=_line_number(source, method_start),
                    end_line=_line_number(source, method_close),
                    start_column=1,
                    end_column=1,
                )
            )
        classes.append(
            FixtureClass(
                name=name,
                file_path=relative_path,
                start_line=_line_number(source, match.start()),
                end_line=_line_number(source, closing),
                bases=bases,
                methods=methods,
            )
        )
    return classes


def parse_gtest_file(
    path: Path,
    project_root: Path,
    build_defines: dict[str, str] | None = None,
) -> AstFileFacts:
    source_text = path.read_text(encoding="utf-8", errors="replace")
    source = source_text.encode("utf-8")
    relative_path = normalize_relative_path(str(path.relative_to(project_root)))
    diagnostics: list[dict] = []
    active_text = preprocess_for_ast(
        source_text,
        build_defines or {},
        diagnostics,
        relative_path,
    )
    active_source = active_text.encode("utf-8")
    parser = Parser(Language(tree_sitter_cpp.language()))
    active_tree = parser.parse(active_source)
    raw_tree = parser.parse(source)
    classes: list[FixtureClass] = []
    tests: list[GTestCase] = []
    compiled_test_starts: set[int] = set()
    for node in _walk(active_tree.root_node):
        if node.type == "class_specifier":
            facts = _class_facts(active_source, node, relative_path)
            if facts:
                classes.append(facts)
            continue
        if node.type != "function_definition":
            continue
        body = node.child_by_field_name("body")
        if not body:
            continue
        header = (
            active_source[node.start_byte : body.start_byte]
            .decode("utf-8", errors="replace")
            .strip()
        )
        invocation = _parse_test_header(header)
        if invocation:
            compiled_test_starts.add(node.start_point[0] + 1)

    for node in _walk(raw_tree.root_node):
        if node.type != "function_definition":
            continue
        body = node.child_by_field_name("body")
        if not body:
            continue
        header = source[node.start_byte : body.start_byte].decode("utf-8", errors="replace").strip()
        invocation = _parse_test_header(header)
        if not invocation or len(invocation[1]) != 2:
            continue
        macro_kind, arguments = invocation
        fixture = arguments[0].strip()
        raw_name = arguments[1].strip()
        resolved_name = _resolve_test_name(raw_name, source_text)
        default_enabled = bool(
            resolved_name
            and not fixture.startswith("DISABLED_")
            and not resolved_name.startswith("DISABLED_")
        )
        tests.append(
            GTestCase(
                macro_kind=macro_kind,
                fixture=fixture,
                raw_name_expression=raw_name,
                resolved_name=resolved_name,
                default_enabled=(node.start_point[0] + 1 in compiled_test_starts)
                and default_enabled,
                compiled_in_build_context=node.start_point[0] + 1 in compiled_test_starts,
                file_path=relative_path,
                start_line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
                body_start_line=body.start_point[0] + 1,
                body_end_line=body.end_point[0] + 1,
                start_column=node.start_point[1] + 1,
                end_column=node.end_point[1] + 1,
                resolution_error=None if resolved_name else "test_name_macro_unresolved",
            )
        )
    by_name = {item.name: item for item in classes}
    for fallback in _regex_fixture_classes(active_text, relative_path):
        existing = by_name.get(fallback.name)
        if not existing or len(fallback.methods) > len(existing.methods):
            by_name[fallback.name] = fallback
    return AstFileFacts(
        relative_path=relative_path,
        source=source_text,
        active_source=active_text,
        content_hash=hashlib.sha256(source).hexdigest(),
        classes=list(by_name.values()),
        tests=tests,
        diagnostics=diagnostics,
        instantiated_suites={
            (kind, match.group(1))
            for kind, pattern in _INSTANTIATIONS
            for match in pattern.finditer(active_text)
        },
    )


def parse_gtest_sources(
    project_root: Path,
    test_paths: tuple[str, ...],
    build_defines: dict[str, str] | None = None,
) -> list[AstFileFacts]:
    facts: list[AstFileFacts] = []
    for path in discover_cpp_files(project_root, test_paths):
        source = path.read_text(encoding="utf-8", errors="replace")
        if not _GTEST_SOURCE.search(source):
            continue
        facts.append(parse_gtest_file(path, project_root, build_defines))
    return facts
