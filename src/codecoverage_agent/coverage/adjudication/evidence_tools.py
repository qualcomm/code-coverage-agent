# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from codecoverage_agent.coverage.engine.evidence import hash_object, sha256_text
from codecoverage_agent.coverage.engine.overlay import OverlayGraph

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "get_function_source",
        "description": (
            "Read the source range recorded for one exact function node in the analysis "
            "overlay. Use this when a node ID is already present in the evidence or a graph "
            "tool result and the function body is needed for semantic comparison. Do not "
            "guess node IDs. The read is restricted to project_root and fails when the "
            "recorded function exceeds the configured source-line limit."
        ),
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["node_id"],
            "properties": {
                "node_id": {
                    "type": "string",
                    "description": (
                        "Exact overlay node ID copied from candidateApiNodeId, "
                        "comparatorApiNodeId, sharedTargetNodeId, or a previous graph result."
                    ),
                }
            },
        },
    },
    {
        "type": "function",
        "name": "get_callees",
        "description": (
            "List immediate outgoing call targets for one exact node ID in the combined "
            "analysis overlay (CodeGraph calls plus resolved GoogleTest lifecycle edges). Use this "
            "to inspect one call hop; it does not perform transitive traversal. Results are "
            "bounded and report whether they were truncated."
        ),
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["node_id"],
            "properties": {
                "node_id": {
                    "type": "string",
                    "description": "Exact overlay node ID whose direct callees are required.",
                }
            },
        },
    },
    {
        "type": "function",
        "name": "get_callers",
        "description": (
            "List immediate incoming callers for one exact node ID in the combined analysis "
            "overlay (CodeGraph calls plus resolved GoogleTest lifecycle edges). Use this to inspect "
            "one reverse call hop; it does not perform transitive traversal. Results are "
            "bounded and report whether they were truncated."
        ),
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["node_id"],
            "properties": {
                "node_id": {
                    "type": "string",
                    "description": "Exact overlay node ID whose direct callers are required.",
                }
            },
        },
    },
    {
        "type": "function",
        "name": "find_symbol_definition",
        "description": (
            "Search project_root for bounded C/C++ definition candidates for one exact "
            "identifier. Use this when a required macro, constant, type, enum, or function "
            "does not have a known overlay node ID. This is an identifier search, not an "
            "arbitrary text or regular-expression search. Results include source evidence "
            "and report whether they were truncated."
        ),
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["symbol"],
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": (
                        "Exact case-sensitive C/C++ identifier, for example MODE_SECURE or "
                        "ExampleApi_connect_common."
                    ),
                }
            },
        },
    },
]


class EvidenceToolbox:
    def __init__(
        self,
        project_root: Path,
        overlay: OverlayGraph,
        *,
        max_source_lines: int,
        max_graph_results: int = 12,
        max_symbol_results: int = 8,
    ) -> None:
        self.project_root = project_root.resolve()
        self.overlay = overlay
        self.max_source_lines = max_source_lines
        self.max_graph_results = max_graph_results
        self.max_symbol_results = max_symbol_results

    @property
    def definitions(self) -> list[dict[str, Any]]:
        return copy.deepcopy(TOOL_DEFINITIONS)

    def execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        parameter_by_tool = {
            "get_function_source": "node_id",
            "get_callees": "node_id",
            "get_callers": "node_id",
            "find_symbol_definition": "symbol",
        }
        parameter = parameter_by_tool.get(name)
        if not parameter:
            return {
                "ok": False,
                "tool": name,
                "error": "tool_not_allowed",
                "allowedTools": sorted(parameter_by_tool),
            }
        if not isinstance(arguments, dict):
            return {
                "ok": False,
                "tool": name,
                "error": "invalid_arguments",
                "message": "Tool arguments must be a JSON object.",
            }
        unexpected = sorted(set(arguments) - {parameter})
        value = arguments.get(parameter)
        if unexpected or not isinstance(value, str) or not value.strip():
            return {
                "ok": False,
                "tool": name,
                "error": "invalid_arguments",
                "message": f"Expected exactly one non-empty string parameter: {parameter}.",
                "unexpectedParameters": unexpected,
            }
        value = value.strip()
        if name == "get_function_source":
            return self._get_function_source(value)
        if name == "get_callees":
            return self._graph_neighbors(value, outgoing=True)
        if name == "get_callers":
            return self._graph_neighbors(value, outgoing=False)
        if name == "find_symbol_definition":
            return self._find_symbol_definition(value)
        raise AssertionError(f"Unhandled evidence tool: {name}")

    def _safe_path(self, relative_path: str) -> Path:
        resolved = (self.project_root / relative_path).resolve()
        try:
            resolved.relative_to(self.project_root)
        except ValueError as error:
            raise ValueError("source path escapes project root") from error
        return resolved

    def _source_evidence(
        self,
        *,
        node_id: str,
        file_path: str,
        start_line: int,
        end_line: int,
        signature: str | None = None,
    ) -> dict[str, Any]:
        line_count = end_line - start_line + 1
        if line_count < 1 or line_count > self.max_source_lines:
            raise ValueError(
                f"source range has {line_count} lines; limit is {self.max_source_lines}"
            )
        source_path = self._safe_path(file_path)
        lines = source_path.read_text(encoding="utf-8", errors="replace").splitlines()
        content = "\n".join(lines[start_line - 1 : end_line])
        content_hash = sha256_text(content)
        identity = "\0".join((node_id, file_path, str(start_line), str(end_line), content_hash))
        ref_id = f"tool:source:{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24]}"
        return {
            "refId": ref_id,
            "role": "supplemental",
            "nodeId": node_id,
            "filePath": file_path.replace("\\", "/"),
            "startLine": start_line,
            "endLine": end_line,
            "sourceCommit": None,
            "signature": signature,
            "contentHash": content_hash,
            "content": content,
            "ast": None,
            "issues": [],
        }

    def _get_function_source(self, node_id: str) -> dict[str, Any]:
        node = self.overlay.nodes.get(node_id)
        if not node:
            return {"ok": False, "error": "node_not_found", "nodeId": node_id}
        if not node.file_path or node.start_line is None or node.end_line is None:
            return {"ok": False, "error": "node_source_range_missing", "nodeId": node_id}
        try:
            evidence = self._source_evidence(
                node_id=node.id,
                file_path=node.file_path,
                start_line=node.start_line,
                end_line=node.end_line,
                signature=node.signature,
            )
        except (OSError, ValueError) as error:
            return {"ok": False, "error": str(error), "nodeId": node_id}
        return {
            "ok": True,
            "tool": "get_function_source",
            "node": {
                "id": node.id,
                "name": node.name,
                "qualifiedName": node.qualified_name,
                "kind": node.kind,
            },
            "sourceEvidence": [evidence],
            "lineCount": evidence["endLine"] - evidence["startLine"] + 1,
        }

    def _graph_neighbors(self, node_id: str, *, outgoing: bool) -> dict[str, Any]:
        if node_id not in self.overlay.nodes:
            return {"ok": False, "error": "node_not_found", "nodeId": node_id}
        matching = [
            edge
            for edge in self.overlay.edges
            if edge.kind in {"calls", "ast_resolved_call", "ast_reparented_call"}
            and (edge.source == node_id if outgoing else edge.target == node_id)
        ]
        matching.sort(key=lambda edge: (edge.line or 0, edge.column or 0, edge.id))
        facts: list[dict[str, Any]] = []
        for edge in matching[: self.max_graph_results]:
            other_id = edge.target if outgoing else edge.source
            other = self.overlay.nodes.get(other_id)
            facts.append(
                {
                    "sourceNodeId": edge.source,
                    "targetNodeId": edge.target,
                    "kind": edge.kind,
                    "provenance": edge.provenance,
                    "line": edge.line,
                    "column": edge.column,
                    "otherNode": (
                        {
                            "id": other.id,
                            "name": other.name,
                            "qualifiedName": other.qualified_name,
                            "kind": other.kind,
                            "language": other.language,
                            "filePath": other.file_path,
                            "startLine": other.start_line,
                            "endLine": other.end_line,
                        }
                        if other
                        else None
                    ),
                }
            )
        return {
            "ok": True,
            "tool": "get_callees" if outgoing else "get_callers",
            "nodeId": node_id,
            "facts": facts,
            "resultCount": len(facts),
            "resultLimit": self.max_graph_results,
            "truncated": len(matching) > len(facts),
        }

    def _find_symbol_definition(self, symbol: str) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Za-z_]\w*", symbol):
            return {"ok": False, "error": "invalid_c_cpp_identifier", "symbol": symbol}
        escaped = re.escape(symbol)
        pattern = (
            rf"^\s*#\s*define\s+{escaped}\b"
            rf"|^\s*(?:typedef|struct|enum|class)\b[^;{{}}]*\b{escaped}\b"
            rf"|^\s*[A-Za-z_][\w\s\*]*\b{escaped}\s*\([^;]*\)\s*(?:;|\{{)?\s*$"
            rf"|^\s*{escaped}\s*(?:=|,)"
        )
        try:
            match_documents = self._search_symbol(pattern)
        except (OSError, subprocess.TimeoutExpired) as error:
            return {
                "ok": False,
                "tool": "find_symbol_definition",
                "error": "symbol_search_failed",
                "symbol": symbol,
                "message": str(error),
            }
        matches: list[dict[str, Any]] = []
        source_evidence: list[dict[str, Any]] = []
        for path_text, line_number, text in match_documents[: self.max_symbol_results]:
            if not path_text or not isinstance(line_number, int):
                continue
            absolute_path = Path(path_text).resolve()
            try:
                relative_path = absolute_path.relative_to(self.project_root).as_posix()
                evidence = self._source_evidence(
                    node_id=f"symbol:{symbol}:{relative_path}:{line_number}",
                    file_path=relative_path,
                    start_line=line_number,
                    end_line=line_number,
                )
            except (OSError, ValueError):
                continue
            matches.append({"filePath": relative_path, "line": line_number, "text": text})
            source_evidence.append(evidence)
        return {
            "ok": True,
            "tool": "find_symbol_definition",
            "symbol": symbol,
            "matches": matches,
            "sourceEvidence": source_evidence,
            "resultCount": len(matches),
            "resultLimit": self.max_symbol_results,
            "truncated": len(match_documents) > len(matches),
        }

    def _search_symbol(self, pattern: str) -> list[tuple[str, int, str]]:
        rg_path = shutil.which("rg")
        if rg_path:
            command = [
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
                str(self.project_root),
            ]
            completed = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=20,
            )
            if completed.returncode not in {0, 1}:
                raise OSError(completed.stderr.strip() or f"rg exited with {completed.returncode}")
            results: list[tuple[str, int, str]] = []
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
                text = data.get("lines", {}).get("text", "").rstrip("\r\n")
                if path_text and isinstance(line_number, int):
                    results.append((path_text, line_number, text))
            return results

        compiled = re.compile(pattern)
        extensions = {".h", ".hpp", ".c", ".cc", ".cpp"}
        results = []
        for source_path in sorted(self.project_root.rglob("*")):
            if not source_path.is_file() or source_path.suffix.lower() not in extensions:
                continue
            try:
                lines = source_path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line_number, text in enumerate(lines, start=1):
                if compiled.search(text):
                    results.append((str(source_path), line_number, text))
                    if len(results) > self.max_symbol_results:
                        return results
        return results


def expand_evidence_bundle(
    bundle: dict[str, Any],
    tool_calls: list[dict[str, Any]],
) -> dict[str, Any]:
    expanded = copy.deepcopy(bundle)
    base_hash = expanded["evidenceBundleHash"]
    existing_refs = {item["refId"] for item in expanded.get("sourceSlices", [])}
    supplemental_facts: list[dict[str, Any]] = []
    expansion_calls: list[dict[str, Any]] = []
    for call in tool_calls:
        result = call["result"]
        added_refs: list[str] = []
        for evidence in result.get("sourceEvidence", []):
            if evidence["refId"] in existing_refs:
                continue
            expanded["sourceSlices"].append(copy.deepcopy(evidence))
            expanded["allowedEvidenceRefs"].append(evidence["refId"])
            existing_refs.add(evidence["refId"])
            added_refs.append(evidence["refId"])
        facts = result.get("facts") or result.get("matches")
        if facts:
            supplemental_facts.append(
                {
                    "tool": call["name"],
                    "arguments": call["arguments"],
                    "facts": copy.deepcopy(facts),
                }
            )
        expansion_calls.append(
            {
                "tool": call["name"],
                "arguments": call["arguments"],
                "ok": bool(result.get("ok")),
                "addedEvidenceRefs": added_refs,
                "resultHash": hash_object(result),
            }
        )
    expanded["sourceSlices"].sort(key=lambda item: (item["role"], item["refId"]))
    expanded["allowedEvidenceRefs"] = sorted(set(expanded["allowedEvidenceRefs"]))
    context = expanded["agentContext"]
    context["supplementalGraphFacts"] = supplemental_facts
    context["supplementalSourceEvidence"] = [
        {
            "refId": item["refId"],
            "nodeId": item["nodeId"],
            "filePath": item["filePath"],
            "startLine": item["startLine"],
            "endLine": item["endLine"],
            "contentHash": item["contentHash"],
        }
        for item in expanded["sourceSlices"]
        if item.get("role") == "supplemental"
    ]
    context["agentContextHash"] = hash_object(context, "agentContextHash")
    expanded["expansion"] = {
        "baseEvidenceBundleHash": base_hash,
        "toolCalls": expansion_calls,
    }
    expanded["evidenceBundleHash"] = hash_object(expanded, "evidenceBundleHash")
    return expanded
