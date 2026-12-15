# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import tree_sitter_cpp
from tree_sitter import Language, Node, Parser

from ...codegraph import GraphEdge, GraphNode, is_c_family
from .overlay import OverlayGraph
from .wrapper_candidates import WrapperCandidate


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(value: str) -> str:
    return f"sha256:{hashlib.sha256(value.encode('utf-8')).hexdigest()}"


def hash_object(value: dict[str, Any], self_key: str | None = None) -> str:
    document = dict(value)
    if self_key:
        document.pop(self_key, None)
    return sha256_text(canonical_json(document))


@dataclass(slots=True)
class SourceSlice:
    refId: str
    role: str
    nodeId: str
    filePath: str
    startLine: int
    endLine: int
    sourceCommit: str | None
    signature: str | None
    contentHash: str
    content: str
    ast: dict[str, Any] | None
    issues: list[dict[str, Any]]


def _node_text(source: bytes, node: Node) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _walk(node: Node):
    yield node
    for child in node.named_children:
        yield from _walk(child)


def _identifier_names(node: Node, source: bytes) -> list[str]:
    return [
        _node_text(source, item)
        for item in _walk(node)
        if item.type in {"identifier", "field_identifier"}
    ]


def _source_ref(
    role: str,
    node_id: str,
    file_path: str,
    start_line: int,
    end_line: int,
    content_hash: str,
) -> str:
    identity = "\0".join((node_id, file_path, str(start_line), str(end_line), content_hash))
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    return f"src:{role}:{digest}"


def _extract_function_evidence(
    parser: Parser,
    project_root: Path,
    node: GraphNode,
    role: str,
    source_commit: str | None,
) -> SourceSlice:
    if not node.file_path or node.start_line is None or node.end_line is None:
        raise ValueError("CodeGraph node is missing a source file range")
    source_path = project_root / node.file_path
    source_text = source_path.read_text(encoding="utf-8", errors="replace")
    content = "\n".join(source_text.splitlines()[node.start_line - 1 : node.end_line])
    content_hash = sha256_text(content)
    ref_id = _source_ref(
        role, node.id, node.file_path, node.start_line, node.end_line, content_hash
    )
    # Code reached across a language link is shown as text; the C/C++
    # parser would misread it.
    if not is_c_family(node.language):
        return SourceSlice(
            refId=ref_id,
            role=role,
            nodeId=node.id,
            filePath=node.file_path,
            startLine=node.start_line,
            endLine=node.end_line,
            sourceCommit=source_commit,
            signature=node.signature,
            contentHash=content_hash,
            content=content,
            ast=None,
            issues=[
                {
                    "code": "wrapper_evidence_text_only",
                    "reason": f"{node.language} source is shown as text; only C/C++ is parsed.",
                }
            ],
        )
    source = source_text.encode("utf-8")
    tree = parser.parse(source)
    function_node = next(
        (
            item
            for item in _walk(tree.root_node)
            if item.type == "function_definition"
            and item.start_point.row + 1 == node.start_line
            and item.end_point.row + 1 == node.end_line
        ),
        None,
    )
    if function_node is None:
        function_node = next(
            (
                item
                for item in _walk(tree.root_node)
                if item.type == "function_definition"
                and item.start_point.row + 1 <= node.start_line
                and item.end_point.row + 1 >= node.end_line
            ),
            None,
        )
    if function_node is None:
        return SourceSlice(
            refId=ref_id,
            role=role,
            nodeId=node.id,
            filePath=node.file_path,
            startLine=node.start_line,
            endLine=node.end_line,
            sourceCommit=source_commit,
            signature=node.signature,
            contentHash=content_hash,
            content=content,
            ast=None,
            issues=[
                {
                    "code": "wrapper_evidence_missing",
                    "reason": "Tree-sitter could not locate the complete function definition at the CodeGraph range.",
                }
            ],
        )

    body = function_node.child_by_field_name("body")
    header = (
        source[function_node.start_byte : body.start_byte].decode("utf-8", errors="replace").strip()
        if body
        else ""
    )
    direct_calls: list[dict[str, Any]] = []
    branches: list[dict[str, Any]] = []
    returns: list[dict[str, Any]] = []
    assignments: list[dict[str, Any]] = []
    parameters: list[dict[str, Any]] = []
    declarations: list[dict[str, Any]] = []
    for item in _walk(function_node):
        location = {
            "line": item.start_point.row + 1,
            "column": item.start_point.column + 1,
            "text": _node_text(source, item),
        }
        if item.type == "call_expression":
            callee = item.child_by_field_name("function")
            arguments = item.child_by_field_name("arguments")
            argument_nodes = list(arguments.named_children) if arguments else []
            direct_calls.append(
                {
                    **location,
                    "callee": _node_text(source, callee) if callee else None,
                    "arguments": [
                        {
                            "position": index,
                            "expression": _node_text(source, argument),
                            "type": argument.type,
                            "identifiers": _identifier_names(argument, source),
                        }
                        for index, argument in enumerate(argument_nodes)
                    ],
                    "casts": [
                        _node_text(source, argument)
                        for argument in argument_nodes
                        if argument.type == "cast_expression"
                    ],
                }
            )
        elif item.type in {"if_statement", "switch_statement", "conditional_expression"}:
            branches.append({**location, "type": item.type})
        elif item.type == "return_statement":
            returns.append(location)
        elif item.type == "assignment_expression":
            assignments.append(location)
        elif item.type == "parameter_declaration":
            identifiers = _identifier_names(item, source)
            parameters.append(
                {
                    **location,
                    "name": identifiers[-1] if identifiers else None,
                }
            )
        elif item.type == "declaration" and body and item.start_byte >= body.start_byte:
            declarations.append(location)

    def by_location(item: dict[str, Any]) -> tuple[int, int]:
        return item["line"], item["column"]

    ast = {
        "signatureFromAst": header or None,
        "directCalls": sorted(direct_calls, key=by_location),
        "branches": sorted(branches, key=by_location),
        "returns": sorted(returns, key=by_location),
        "assignments": sorted(assignments, key=by_location),
        "parameters": sorted(parameters, key=by_location),
        "declarations": sorted(declarations, key=by_location),
    }
    return SourceSlice(
        refId=ref_id,
        role=role,
        nodeId=node.id,
        filePath=node.file_path,
        startLine=node.start_line,
        endLine=node.end_line,
        sourceCommit=source_commit,
        signature=node.signature or header or None,
        contentHash=content_hash,
        content=content,
        ast=ast,
        issues=[],
    )


def _edge_document(
    edge: GraphEdge | None, *, include_build_activity: bool = False
) -> dict[str, Any] | None:
    if edge is None:
        return None
    document = {
        "sourceNodeId": edge.source,
        "targetNodeId": edge.target,
        "kind": edge.kind,
        "line": edge.line,
        "column": edge.column,
        "provenance": edge.provenance,
    }
    if include_build_activity:
        document["buildActivity"] = edge.build_activity
    return document


def _find_call_at_edge(
    calls: list[dict[str, Any]], edge: GraphEdge | None
) -> dict[str, Any] | None:
    if edge is None or edge.line is None:
        return None
    return next(
        (
            call
            for call in calls
            if call["line"] == edge.line
            and (edge.column is None or call["column"] in {edge.column, edge.column + 1})
        ),
        None,
    )


def _preprocessor_directives(source_slice: SourceSlice) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    pattern = re.compile(r"^\s*#\s*(if|ifdef|ifndef|elif|else|endif)\b(.*)$")
    for index, text in enumerate(source_slice.content.splitlines()):
        match = pattern.match(text)
        if match:
            result.append(
                {
                    "refId": source_slice.refId,
                    "line": source_slice.startLine + index,
                    "directive": match.group(1),
                    "expression": match.group(2).strip() or None,
                    "text": text.strip(),
                }
            )
    return result


def _directives_in_range(
    project_root: Path, relative_path: str, start_line: int, end_line: int
) -> list[dict[str, Any]]:
    if end_line < start_line:
        return []
    try:
        lines = (
            (project_root / relative_path)
            .read_text(encoding="utf-8", errors="replace")
            .splitlines()
        )
    except OSError:
        return [{"code": "source_file_unavailable", "filePath": relative_path}]
    result: list[dict[str, Any]] = []
    pattern = re.compile(r"^\s*#\s*(\w+)\b(.*)$")
    for line_number in range(start_line, end_line + 1):
        text = lines[line_number - 1] if line_number <= len(lines) else ""
        match = pattern.match(text)
        if match:
            result.append(
                {
                    "line": line_number,
                    "directive": match.group(1),
                    "expression": match.group(2).strip() or None,
                    "text": text.strip(),
                }
            )
    return result


def _enclosing_preprocessor_context(
    project_root: Path, source_slice: SourceSlice
) -> list[dict[str, Any]]:
    try:
        lines = (
            (project_root / source_slice.filePath)
            .read_text(encoding="utf-8", errors="replace")
            .splitlines()
        )
    except OSError:
        return []
    pattern = re.compile(r"^\s*#\s*(if|ifdef|ifndef|elif|else|endif)\b(.*)$")
    stack: list[dict[str, Any]] = []
    for line_number, text in enumerate(lines[: source_slice.startLine - 1], start=1):
        match = pattern.match(text)
        if not match:
            continue
        directive = {
            "line": line_number,
            "directive": match.group(1),
            "expression": match.group(2).strip() or None,
            "text": text.strip(),
        }
        if directive["directive"] in {"if", "ifdef", "ifndef"}:
            stack.append(directive)
        elif directive["directive"] in {"elif", "else"} and stack:
            stack[-1] = directive
        elif directive["directive"] == "endif" and stack:
            stack.pop()
    return stack


def _supplemental_function_slices(
    parser: Parser,
    overlay: OverlayGraph,
    project_root: Path,
    source_commit: str | None,
    primary_node_ids: set[str],
    prioritized_node_ids: list[tuple[str, str]],
    *,
    max_functions: int,
    max_total_lines: int,
) -> tuple[list[SourceSlice], list[dict[str, Any]], list[dict[str, Any]]]:
    slices: list[SourceSlice] = []
    descriptions: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    seen = set(primary_node_ids)
    used_lines = 0
    for node_id, reason in prioritized_node_ids:
        if node_id in seen or len(slices) >= max_functions:
            continue
        seen.add(node_id)
        node = overlay.nodes.get(node_id)
        if (
            not node
            or node.kind not in {"function", "method"}
            or node.start_line is None
            or node.end_line is None
        ):
            continue
        line_count = node.end_line - node.start_line + 1
        if line_count < 1 or used_lines + line_count > max_total_lines:
            issues.append(
                {
                    "code": "supplemental_evidence_budget_exceeded",
                    "nodeId": node_id,
                    "reason": reason,
                    "lineCount": line_count,
                    "remainingLineBudget": max_total_lines - used_lines,
                }
            )
            continue
        try:
            source_slice = _extract_function_evidence(
                parser, project_root, node, "supplemental", source_commit
            )
        except (OSError, ValueError) as error:
            issues.append(
                {
                    "code": "supplemental_evidence_missing",
                    "nodeId": node_id,
                    "reason": reason,
                    "message": str(error),
                }
            )
            continue
        slices.append(source_slice)
        used_lines += line_count
        descriptions.append(
            {
                "refId": source_slice.refId,
                "nodeId": node_id,
                "reason": reason,
                "lineCount": line_count,
            }
        )
    return slices, descriptions, issues


def _constant_identifiers(calls: list[dict[str, Any]]) -> set[str]:
    ignored = {"NULL", "TRUE", "FALSE"}
    identifiers: set[str] = set()
    for call in calls:
        for argument in call.get("arguments", []):
            names = set(argument.get("identifiers", []))
            names.update(re.findall(r"\b[A-Z][A-Z0-9_]{1,}\b", argument.get("expression", "")))
            identifiers.update(name for name in names if name not in ignored)
    return identifiers


def _find_constant_evidence(
    project_root: Path,
    symbols: set[str],
    source_commit: str | None,
    *,
    max_definitions: int,
    remaining_line_budget: int,
) -> tuple[list[SourceSlice], list[dict[str, Any]]]:
    if not symbols or max_definitions <= 0 or remaining_line_budget <= 0:
        return [], []
    alternatives = "|".join(re.escape(symbol) for symbol in sorted(symbols))
    pattern = rf"^\s*#\s*define\s+(?:{alternatives})\b|^\s*(?:{alternatives})\s*(?:=[^=]|,|}})"
    rg_path = shutil.which("rg")
    if not rg_path:
        return [], [{"code": "constant_evidence_search_unavailable", "symbols": sorted(symbols)}]
    completed = subprocess.run(
        [
            rg_path,
            "--json",
            "-g",
            "*.h",
            "-g",
            "*.hpp",
            "-g",
            "*.c",
            "-g",
            "*.cc",
            "-g",
            "*.cpp",
            pattern,
            str(project_root),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    if completed.returncode not in {0, 1}:
        return [], [
            {"code": "constant_evidence_search_failed", "message": completed.stderr.strip()}
        ]
    slices: list[SourceSlice] = []
    issues: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    used_lines = 0
    for raw_line in completed.stdout.splitlines():
        try:
            document = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if document.get("type") != "match":
            continue
        data = document["data"]
        path_text = data.get("path", {}).get("text")
        line_number = data.get("line_number")
        if not path_text or not isinstance(line_number, int):
            continue
        absolute_path = Path(path_text).resolve()
        try:
            relative_path = absolute_path.relative_to(project_root.resolve()).as_posix()
        except ValueError:
            continue
        key = (relative_path, line_number)
        if key in seen:
            continue
        seen.add(key)
        if len(slices) >= max_definitions or used_lines >= remaining_line_budget:
            break
        try:
            lines = absolute_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        start_line = max(1, line_number - 2)
        end_line = min(len(lines), line_number + 2)
        if used_lines + end_line - start_line + 1 > remaining_line_budget:
            continue
        content = "\n".join(lines[start_line - 1 : end_line])
        content_hash = sha256_text(content)
        matched_symbols = sorted(
            symbol for symbol in symbols if re.search(rf"\b{re.escape(symbol)}\b", content)
        )
        node_id = f"constant:{'+'.join(matched_symbols)}:{relative_path}:{line_number}"
        slices.append(
            SourceSlice(
                refId=_source_ref(
                    "supplemental", node_id, relative_path, start_line, end_line, content_hash
                ),
                role="supplemental",
                nodeId=node_id,
                filePath=relative_path,
                startLine=start_line,
                endLine=end_line,
                sourceCommit=source_commit,
                signature=None,
                contentHash=content_hash,
                content=content,
                ast=None,
                issues=[],
            )
        )
        used_lines += end_line - start_line + 1
    missing = sorted(
        symbol
        for symbol in symbols
        if not any(re.search(rf"\b{re.escape(symbol)}\b", item.content) for item in slices)
    )
    if missing and len(slices) < max_definitions and used_lines < remaining_line_budget:
        source_extensions = {".h", ".hpp", ".c", ".cc", ".cpp"}
        for absolute_path in sorted(project_root.rglob("*")):
            if (
                not absolute_path.is_file()
                or absolute_path.suffix.lower() not in source_extensions
                or ".git" in absolute_path.parts
            ):
                continue
            try:
                lines = absolute_path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            relative_path = absolute_path.relative_to(project_root).as_posix()
            for line_number, text in enumerate(lines, start=1):
                matched_symbols = sorted(
                    symbol
                    for symbol in missing
                    if re.search(rf"\b{re.escape(symbol)}\b", text) and re.search(pattern, text)
                )
                if not matched_symbols or (relative_path, line_number) in seen:
                    continue
                start_line = max(1, line_number - 2)
                end_line = min(len(lines), line_number + 2)
                line_count = end_line - start_line + 1
                if (
                    len(slices) >= max_definitions
                    or used_lines + line_count > remaining_line_budget
                ):
                    break
                content = "\n".join(lines[start_line - 1 : end_line])
                content_hash = sha256_text(content)
                node_id = f"constant:{'+'.join(matched_symbols)}:{relative_path}:{line_number}"
                slices.append(
                    SourceSlice(
                        refId=_source_ref(
                            "supplemental",
                            node_id,
                            relative_path,
                            start_line,
                            end_line,
                            content_hash,
                        ),
                        role="supplemental",
                        nodeId=node_id,
                        filePath=relative_path,
                        startLine=start_line,
                        endLine=end_line,
                        sourceCommit=source_commit,
                        signature=None,
                        contentHash=content_hash,
                        content=content,
                        ast=None,
                        issues=[],
                    )
                )
                seen.add((relative_path, line_number))
                used_lines += line_count
                missing = [item for item in missing if item not in matched_symbols]
                if not missing or len(slices) >= max_definitions:
                    break
            if not missing or len(slices) >= max_definitions:
                break
    if missing:
        issues.append({"code": "constant_definition_not_found", "symbols": missing})
    return slices, issues


def _structural_equivalence(
    project_root: Path,
    candidate: SourceSlice,
    comparator: SourceSlice,
    candidate_call: dict[str, Any] | None,
    comparator_call: dict[str, Any] | None,
) -> dict[str, Any]:
    same_translation_unit = candidate.filePath == comparator.filePath
    candidate_ast = candidate.ast or {}
    comparator_ast = comparator.ast or {}
    candidate_calls = candidate_ast.get("directCalls", [])
    comparator_calls = comparator_ast.get("directCalls", [])
    candidate_only_return = (
        len(candidate_calls) == 1
        and len(candidate_ast.get("returns", [])) == 1
        and not candidate_ast.get("branches")
        and not candidate_ast.get("assignments")
    )
    comparator_only_return = (
        len(comparator_calls) == 1
        and len(comparator_ast.get("returns", [])) == 1
        and not comparator_ast.get("branches")
        and not comparator_ast.get("assignments")
    )
    same_target = bool(candidate_call and comparator_call) and candidate_call.get(
        "callee"
    ) == comparator_call.get("callee")
    candidate_arguments = candidate_call.get("arguments", []) if candidate_call else []
    comparator_arguments = comparator_call.get("arguments", []) if comparator_call else []
    arguments_identical = len(candidate_arguments) == len(comparator_arguments) and all(
        argument.get("expression") == comparator_arguments[index].get("expression")
        for index, argument in enumerate(candidate_arguments)
    )
    intervening = (
        _directives_in_range(
            project_root,
            candidate.filePath,
            min(candidate.endLine, comparator.endLine) + 1,
            max(candidate.startLine, comparator.startLine) - 1,
        )
        if same_translation_unit
        else []
    )
    source_available = not any(
        item.get("code") == "source_file_unavailable" for item in intervening
    )
    eligible = (
        same_translation_unit
        and source_available
        and candidate_only_return
        and comparator_only_return
        and same_target
        and arguments_identical
        and not intervening
    )
    return {
        "eligible": eligible,
        "reason": "Both wrappers are in one translation unit with no intervening preprocessor directive and consist solely of the same direct return call with identical argument expressions."
        if eligible
        else "The constrained same-translation-unit structural-equivalence rule does not apply.",
        "sameTranslationUnit": same_translation_unit,
        "filePath": candidate.filePath if same_translation_unit else None,
        "candidateSourceRange": {"startLine": candidate.startLine, "endLine": candidate.endLine},
        "comparatorSourceRange": {"startLine": comparator.startLine, "endLine": comparator.endLine},
        "sourceAvailable": source_available,
        "candidateHasOnlyDirectReturn": candidate_only_return,
        "comparatorHasOnlyDirectReturn": comparator_only_return,
        "sameResolvedTarget": same_target,
        "correspondingArgumentsIdentical": arguments_identical,
        "identicalArgumentExpressions": [
            {
                "position": argument.get("position"),
                "expression": argument.get("expression"),
                "comparatorExpression": comparator_arguments[index].get("expression")
                if index < len(comparator_arguments)
                else None,
            }
            for index, argument in enumerate(candidate_arguments)
        ],
        "interveningPreprocessorDirectives": intervening,
        "rule": "When eligible, identical macro expressions are equal within this translation unit and build context; their definitions need not be expanded to establish equality.",
    }


def _source_location(ref_id: str, fact: dict[str, Any]) -> dict[str, Any]:
    return {"refId": ref_id, "line": fact["line"], "column": fact["column"]}


def _compact_function_context(source_slice: SourceSlice) -> dict[str, Any]:
    ast = source_slice.ast or {}

    def compact_facts(facts: list[dict[str, Any]], fact_type: str) -> list[dict[str, Any]]:
        return [
            {
                **_source_location(source_slice.refId, fact),
                "type": fact_type,
                "text": fact.get("text"),
            }
            for fact in facts
        ]

    return {
        "refId": source_slice.refId,
        "role": source_slice.role,
        "function": {
            "nodeId": source_slice.nodeId,
            "signature": source_slice.signature,
            "filePath": source_slice.filePath,
            "startLine": source_slice.startLine,
            "endLine": source_slice.endLine,
            "contentHash": source_slice.contentHash,
        },
        "directCalls": [
            {
                **_source_location(source_slice.refId, call),
                "callee": call.get("callee"),
                "arguments": call.get("arguments", []),
                "casts": call.get("casts", []),
                "text": call.get("text"),
            }
            for call in ast.get("directCalls", [])
        ],
        "controlFlow": compact_facts(ast.get("branches", []), "branch"),
        "returns": compact_facts(ast.get("returns", []), "return"),
        "assignments": compact_facts(ast.get("assignments", []), "assignment"),
        "parameters": ast.get("parameters", []),
        "declarations": compact_facts(ast.get("declarations", []), "declaration"),
        "preprocessorDirectives": _preprocessor_directives(source_slice),
        "extractionIssues": source_slice.issues,
    }


def _call_reference(
    call: dict[str, Any] | None, source_slice: SourceSlice
) -> dict[str, Any] | None:
    if call is None:
        return None
    return {
        **_source_location(source_slice.refId, call),
        "callee": call.get("callee"),
        "arguments": call.get("arguments", []),
        "casts": call.get("casts", []),
        "text": call.get("text"),
    }


def _argument_dependencies(
    call: dict[str, Any] | None, source_slice: SourceSlice
) -> list[dict[str, Any]]:
    parameters = {
        item.get("name")
        for item in (source_slice.ast or {}).get("parameters", [])
        if item.get("name")
    }
    return [
        {
            "position": argument.get("position"),
            "expression": argument.get("expression"),
            "functionParameters": sorted(set(argument.get("identifiers", [])) & parameters),
        }
        for argument in (call or {}).get("arguments", [])
    ]


def _agent_context(
    bundle: dict[str, Any],
    candidate: SourceSlice,
    comparator: SourceSlice,
    supplemental: list[SourceSlice],
) -> dict[str, Any]:
    comparison = bundle["argumentComparison"]
    context = {
        "schemaVersion": "wrapper-agent-context/1.0",
        "purpose": "Deterministic, token-efficient semantic-comparison context. It is evidence only and cannot establish coverage.",
        "allowedEvidenceRefs": bundle["allowedEvidenceRefs"],
        "comparison": {
            "candidate": {
                "refId": candidate.refId,
                "nodeId": candidate.nodeId,
                "signature": candidate.signature,
            },
            "comparator": {
                "refId": comparator.refId,
                "nodeId": comparator.nodeId,
                "signature": comparator.signature,
            },
            "sharedTargetNodeId": bundle["sharedTargetNodeId"],
            "candidateSharedTargetCall": _call_reference(
                comparison["candidateSharedTargetCall"], candidate
            ),
            "comparatorSharedTargetCall": _call_reference(
                comparison["comparatorSharedTargetCall"], comparator
            ),
            "argumentPositionMapping": comparison["argumentPositionMapping"],
            "candidateArgumentDependencies": comparison["candidateArgumentDependencies"],
            "comparatorArgumentDependencies": comparison["comparatorArgumentDependencies"],
            "sameTranslationUnitStructuralEquivalence": bundle[
                "sameTranslationUnitStructuralEquivalence"
            ],
        },
        "buildContext": bundle["buildContext"],
        "functions": [
            _compact_function_context(item)
            for item in (candidate, comparator, *supplemental)
            if item.ast is not None
        ],
        "preloadedEvidence": bundle["preloadedEvidence"],
        "constantDefinitions": [
            {
                "refId": item.refId,
                "nodeId": item.nodeId,
                "filePath": item.filePath,
                "startLine": item.startLine,
                "endLine": item.endLine,
                "contentHash": item.contentHash,
            }
            for item in supplemental
            if item.nodeId.startswith("constant:")
        ],
        "omittedSections": [
            {
                "kind": "complete_function_source",
                "reason": "Full source remains in sourceSlices for audit and validator re-check; it is intentionally omitted from this compact agent context.",
                "refs": bundle["allowedEvidenceRefs"],
            },
            {
                "kind": "deeper_transitive_callee_bodies",
                "reason": "Only bounded shared-target and one-hop callee bodies are preloaded. Return insufficient_evidence when deeper semantics are required.",
            },
        ],
        "requiredVerdictPolicy": {
            "allowedVerdicts": ["equivalent", "not_equivalent", "insufficient_evidence"],
            "equivalentRequires": [
                "target_call_evidence",
                "parameter_mapping_evidence",
                "return_behavior_evidence",
                "side_effect_evidence",
                "build_condition_evidence",
            ],
            "notEquivalentRequires": "at_least_one_observable_difference_with_evidence_ref",
            "insufficientEvidenceWhen": [
                "required_evidence_is_missing",
                "macro_or_transitive_semantics_are_needed",
                "comparison_is_ambiguous",
            ],
            "sameTranslationUnitStructuralEquivalence": "When comparison.sameTranslationUnitStructuralEquivalence.eligible is true, return equivalent. Do not treat an unexpanded but identical macro expression, or the omitted shared-target body, as missing evidence.",
        },
    }
    context["agentContextHash"] = hash_object(context, "agentContextHash")
    return context


def build_evidence_bundles(
    overlay: OverlayGraph,
    candidates: list[WrapperCandidate],
    project_root: Path,
    *,
    max_function_lines: int,
    defines: dict[str, str],
    current_build_only: bool,
    source_commit: str | None = None,
    max_preloaded_functions: int = 0,
    max_preloaded_source_lines: int = 0,
    max_preloaded_constant_definitions: int = 0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    parser = Parser(Language(tree_sitter_cpp.language()))
    bundles: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    outgoing_edges: dict[str, list[GraphEdge]] = {}
    for edge in overlay.edges:
        if edge.kind in {"calls", "ast_resolved_call", "ast_reparented_call"}:
            outgoing_edges.setdefault(edge.source, []).append(edge)
    for edges in outgoing_edges.values():
        edges.sort(key=lambda item: (item.line or 0, item.column or 0, item.target))
    for candidate in candidates:
        for comparison in candidate.comparator_candidates:
            candidate_node = overlay.nodes.get(comparison.candidate_api_node_id)
            comparator_node = overlay.nodes.get(comparison.comparator_api_node_id)
            if not candidate_node or not comparator_node:
                issues.append(
                    {
                        "code": "wrapper_evidence_missing",
                        "candidateApiNodeId": candidate.api_node_id,
                        "reason": "candidate_or_comparator_node_missing",
                    }
                )
                continue
            try:
                candidate_slice = _extract_function_evidence(
                    parser, project_root, candidate_node, "candidate", source_commit
                )
                comparator_slice = _extract_function_evidence(
                    parser, project_root, comparator_node, "comparator", source_commit
                )
            except (OSError, ValueError) as error:
                issues.append(
                    {
                        "code": "wrapper_evidence_missing",
                        "candidateApiNodeId": candidate.api_node_id,
                        "reason": str(error),
                    }
                )
                continue

            candidate_calls = (candidate_slice.ast or {}).get("directCalls", [])
            comparator_calls = (comparator_slice.ast or {}).get("directCalls", [])
            candidate_target_call = _find_call_at_edge(candidate_calls, comparison.candidate_edge)
            comparator_target_call = _find_call_at_edge(
                comparator_calls, comparison.comparator_edge
            )
            candidate_arguments = (
                candidate_target_call.get("arguments", []) if candidate_target_call else []
            )
            comparator_arguments = (
                comparator_target_call.get("arguments", []) if comparator_target_call else []
            )
            argument_mapping = [
                {
                    "candidatePosition": argument.get("position"),
                    "candidateExpression": argument.get("expression"),
                    "comparatorPosition": comparator_arguments[index].get("position")
                    if index < len(comparator_arguments)
                    else None,
                    "comparatorExpression": comparator_arguments[index].get("expression")
                    if index < len(comparator_arguments)
                    else None,
                }
                for index, argument in enumerate(candidate_arguments)
            ]
            prioritized_nodes: list[tuple[str, str]] = [
                (comparison.shared_target_node_id, "shared_target")
            ]
            for source_id, reason in (
                (comparison.shared_target_node_id, "shared_target_direct_callee"),
                (candidate_node.id, "candidate_direct_callee"),
                (comparator_node.id, "comparator_direct_callee"),
            ):
                prioritized_nodes.extend(
                    (edge.target, reason) for edge in outgoing_edges.get(source_id, [])
                )
            supplemental_functions, preloaded_evidence, supplemental_issues = (
                _supplemental_function_slices(
                    parser,
                    overlay,
                    project_root,
                    source_commit,
                    {candidate_node.id, comparator_node.id},
                    prioritized_nodes,
                    max_functions=max_preloaded_functions,
                    max_total_lines=max_preloaded_source_lines,
                )
            )
            used_supplemental_lines = sum(
                item.endLine - item.startLine + 1 for item in supplemental_functions
            )
            constant_symbols = _constant_identifiers([*candidate_calls, *comparator_calls])
            constant_symbols.update(
                identifier
                for source_slice in (candidate_slice, comparator_slice)
                for identifier in re.findall(r"\b[A-Z][A-Z0-9_]{1,}\b", source_slice.content)
                if identifier not in {"NULL", "TRUE", "FALSE"}
            )
            unresolved_constant_symbols = constant_symbols - set(defines)
            constant_slices, constant_issues = _find_constant_evidence(
                project_root,
                unresolved_constant_symbols,
                source_commit,
                max_definitions=max_preloaded_constant_definitions,
                remaining_line_budget=max(0, max_preloaded_source_lines - used_supplemental_lines),
            )
            preloaded_evidence.extend(
                {
                    "refId": item.refId,
                    "nodeId": item.nodeId,
                    "reason": "argument_constant_definition",
                    "lineCount": item.endLine - item.startLine + 1,
                }
                for item in constant_slices
            )
            supplemental_slices = [*supplemental_functions, *constant_slices]
            source_slices = [candidate_slice, comparator_slice, *supplemental_slices]
            evidence_issues = [
                issue for source_slice in source_slices for issue in source_slice.issues
            ]
            evidence_issues.extend(supplemental_issues)
            evidence_issues.extend(constant_issues)
            for source_slice in source_slices:
                line_count = len(source_slice.content.splitlines())
                if line_count > max_function_lines:
                    evidence_issues.append(
                        {
                            "code": "analysis_budget_exceeded",
                            "reason": "Complete function evidence exceeds the configured wrapper function line budget; content was retained without truncation.",
                            "refId": source_slice.refId,
                            "lineCount": line_count,
                            "maxWrapperFunctionLines": max_function_lines,
                        }
                    )
            if not source_commit:
                evidence_issues.append(
                    {
                        "code": "source_commit_unavailable",
                        "reason": "The configured source snapshot is not a Git worktree; source contents are identified by SHA-256 only.",
                    }
                )
            bundle: dict[str, Any] = {
                "schemaVersion": "wrapper-evidence-bundle/1.0",
                "candidateApiNodeId": candidate_node.id,
                "comparatorApiNodeId": comparator_node.id,
                "sharedTargetNodeId": comparison.shared_target_node_id,
                "equivalenceVerdict": "not_evaluated",
                "candidateRelation": {
                    "kind": "reverse_one_hop_candidate",
                    "relation": comparison.relation,
                    "edge": _edge_document(comparison.candidate_edge),
                    "comparatorEdge": _edge_document(
                        comparison.comparator_edge, include_build_activity=True
                    ),
                },
                "forwardWitness": comparison.forward_witness,
                "buildContext": {
                    "buildBranchMode": "current_build_only"
                    if current_build_only
                    else "all_source_branches",
                    "buildDefines": dict(sorted(defines.items())),
                },
                "sourceBuildConditions": {
                    item.refId: _enclosing_preprocessor_context(project_root, item)
                    for item in source_slices
                },
                "sourceCommit": source_commit,
                "sourceSlices": [asdict(item) for item in source_slices],
                "preloadedEvidence": preloaded_evidence,
                "argumentComparison": {
                    "candidateSharedTargetCall": candidate_target_call,
                    "comparatorSharedTargetCall": comparator_target_call,
                    "argumentPositionMapping": argument_mapping,
                    "candidateDirectCalls": candidate_calls,
                    "comparatorDirectCalls": comparator_calls,
                    "candidateArgumentDependencies": _argument_dependencies(
                        candidate_target_call, candidate_slice
                    ),
                    "comparatorArgumentDependencies": _argument_dependencies(
                        comparator_target_call, comparator_slice
                    ),
                },
                "sameTranslationUnitStructuralEquivalence": _structural_equivalence(
                    project_root,
                    candidate_slice,
                    comparator_slice,
                    candidate_target_call,
                    comparator_target_call,
                ),
                "allowedEvidenceRefs": sorted(item.refId for item in source_slices),
                "evidenceIssues": evidence_issues,
            }
            bundle["agentContext"] = _agent_context(
                bundle, candidate_slice, comparator_slice, supplemental_slices
            )
            bundle["evidenceBundleHash"] = hash_object(bundle, "evidenceBundleHash")
            bundles.append(bundle)

    bundles.sort(
        key=lambda item: (
            item["candidateApiNodeId"],
            item["comparatorApiNodeId"],
            item["sharedTargetNodeId"],
            (item["candidateRelation"]["edge"] or {}).get("line") or 0,
            (item["candidateRelation"]["edge"] or {}).get("column") or 0,
        )
    )
    return bundles, issues
