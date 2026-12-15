# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Collect bounded, verbatim context from a run's frozen C/C++ sources."""

from __future__ import annotations

import hashlib
import posixpath
import re
from pathlib import Path
from typing import Any

from ..codegraph import GraphNode, is_under_paths, normalize_relative_path
from ..coverage.engine.gtest_parser import LIFECYCLE_METHODS, AstFileFacts, parse_gtest_file
from ..errors import TestGapAnalysisError
from ..plan import AnalysisPlan
from ..snapshots import SOURCE_SUFFIXES

MAX_SOURCE_CHARS = 40_000
MAX_INITIAL_SOURCE_CHARS = 36_000
MAX_EVIDENCE_ITEMS = 50
MAX_SNIPPET_LINES = 600
MAX_SNIPPET_CHARS = 12_000
HEADER_SUFFIXES = {".h", ".hh", ".hpp", ".hxx", ".inc", ".inl"}
TEST_MACRO = re.compile(r"\b(?:TEST|TEST_F|TEST_P|TYPED_TEST|TYPED_TEST_P)\s*\(")
IDENTIFIER = re.compile(r"\b[A-Za-z_]\w*\b")


def symbol_score(text: str, symbols: set[str]) -> int:
    """Exact symbols outrank unrelated tests and substrings in file headers."""
    return sum(1 for name in IDENTIFIER.findall(text) if name in symbols)


class SourceContext:
    def __init__(
        self,
        plan: AnalysisPlan,
        existing: list[dict[str, Any]] | None = None,
        *,
        character_limit: int = MAX_SOURCE_CHARS,
        nodes: list[GraphNode] | None = None,
    ):
        self.plan = plan
        self.items = list(existing or [])
        self.omissions: list[dict[str, Any]] = []
        self.characters = sum(len(item["content"]) for item in self.items)
        self.character_limit = character_limit
        self.nodes = nodes or []
        self._lines: dict[str, list[str]] = {}
        self._facts: dict[str, AstFileFacts] = {}
        self._headers: dict[str, list[str]] = {}
        for path in sorted(plan.source.files):
            if Path(path).suffix.lower() in HEADER_SUFFIXES:
                self._headers.setdefault(Path(path).name, []).append(path)

    def _read(self, path: str) -> str:
        expected = self.plan.source.files.get(path)
        if expected is None:
            raise TestGapAnalysisError(
                f"Evidence file is not in the frozen source manifest: {path}"
            )
        resolved = (self.plan.project_root / path).resolve()
        if not resolved.is_relative_to(self.plan.project_root.resolve()):
            raise TestGapAnalysisError("Evidence path escapes the frozen Build Root")
        try:
            content = resolved.read_bytes()
        except OSError as error:
            raise TestGapAnalysisError(f"Frozen source is unavailable: {path}") from error
        # Hash exactly the bytes that will be read by the model, not an earlier read.
        if hashlib.sha256(content).hexdigest() != expected:
            raise TestGapAnalysisError(f"Frozen source changed before AI test-gap analysis: {path}")
        return content.decode("utf-8", errors="replace")

    def lines(self, path: str) -> list[str]:
        path = normalize_relative_path(path)
        if path not in self._lines:
            self._lines[path] = self._read(path).splitlines()
        return self._lines[path]

    def unchanged_text(self, path: str) -> str | None:
        """A frozen file's text, or None when it changed or is unreadable; not cached."""
        path = normalize_relative_path(path)
        if path in self._lines:
            return "\n".join(self._lines[path])
        try:
            return self._read(path)
        except TestGapAnalysisError:
            return None

    def facts(self, path: str) -> AstFileFacts:
        if path not in self._facts:
            lines = self.lines(path)
            facts = parse_gtest_file(
                self.plan.project_root / path, self.plan.project_root, self.plan.defines
            )
            if facts.source.splitlines() != lines:
                raise TestGapAnalysisError(
                    f"Frozen source changed while parsing test context: {path}"
                )
            self._facts[path] = facts
        return self._facts[path]

    def add(self, path: str, start: int, end: int, role: str) -> str | None:
        path = normalize_relative_path(path)
        if path not in self.plan.source.files or Path(path).suffix.lower() not in SOURCE_SUFFIXES:
            return None
        lines = self.lines(path)
        start, end = max(1, start), min(len(lines), end)
        if start > end:
            return None
        for item in self.items:
            if (
                item["filePath"] == path
                and item["startLine"] <= start
                and item["endLine"] >= end
                and (role != "test_candidate" or item["role"] == role)
            ):
                return item["refId"]
        content = "\n".join(lines[start - 1 : end])
        reason = None
        if end - start + 1 > MAX_SNIPPET_LINES or len(content) > MAX_SNIPPET_CHARS:
            reason = "complete_source_unit_exceeds_snippet_limit"
        elif self.characters + len(content) > self.character_limit:
            reason = "total_source_character_limit"
        elif len(self.items) >= MAX_EVIDENCE_ITEMS:
            reason = "evidence_item_limit"
        if reason:
            omission = dict(filePath=path, startLine=start, endLine=end, role=role, reason=reason)
            if omission not in self.omissions and len(self.omissions) < MAX_EVIDENCE_ITEMS:
                self.omissions.append(omission)
            return None
        identity = f"{role}\0{path}\0{start}\0{end}"
        item = {
            "refId": f"source:{hashlib.sha256(identity.encode()).hexdigest()[:24]}",
            "role": role,
            "filePath": path,
            "startLine": start,
            "endLine": end,
            "contentHash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "content": content,
        }
        self.items.append(item)
        self.characters += len(content)
        return item["refId"]

    def node(self, node: GraphNode, role: str) -> str | None:
        if not node.start_line:
            return None
        return self.add(
            node.file_path, max(1, node.start_line - 8), node.end_line or node.start_line, role
        )

    def included_headers(self, path: str) -> list[str]:
        names = re.findall(
            r'^\s*#\s*include\s*[<"]([^>"\n]+)[>"]', "\n".join(self.lines(path)), re.MULTILINE
        )
        result: list[str] = []
        for name in names:
            relative = posixpath.normpath(posixpath.join(posixpath.dirname(path), name))
            direct = next(
                ([item] for item in (relative, name) if item in self.plan.source.files), []
            )
            matches = direct or [
                item
                for item in self._headers.get(Path(name).name, [])
                if item == name or item.endswith(f"/{name}")
            ]
            # Ambiguous include roots are not silently guessed.
            matches = list(dict.fromkeys(matches))
            if len(matches) == 1 and matches[0] not in result:
                result.append(matches[0])
        return result

    def contracts(self, paths: list[str], symbols: set[str]) -> None:
        headers: list[str] = []
        for path in paths:
            if path not in self.plan.source.files:
                continue
            siblings = [Path(path).with_suffix(suffix).as_posix() for suffix in (".h", ".hpp")]
            for header in [*siblings, *self.included_headers(path)]:
                if header in self.plan.source.files and header not in headers:
                    headers.append(header)
        for path in headers[:12]:
            lines = self.lines(path)
            hits = [i for i, line in enumerate(lines) if symbol_score(line, symbols)]
            ranges: list[tuple[int, int]] = []
            for i in hits:
                start, end = max(1, i + 1 - 32), min(len(lines), i + 1 + 12)
                if ranges and start <= ranges[-1][1] + 1:
                    ranges[-1] = (ranges[-1][0], end)
                else:
                    ranges.append((start, end))
            for start, end in ranges[:8]:
                self.add(path, start, end, "api_contract")

    def test_context(self, path: str, symbols: set[str]) -> None:
        facts = self.facts(path)
        lines = self.lines(path)
        tests = sorted(
            facts.tests,
            key=lambda case: (
                -symbol_score("\n".join(lines[case.start_line - 1 : case.end_line]), symbols),
                not case.compiled_in_build_context,
                case.start_line,
            ),
        )[:2]
        for test in tests:
            self.add(path, test.start_line, test.end_line, "test_candidate")

        contexts = [facts]
        headers = self.included_headers(path)
        visited = set()
        while headers and len(visited) < 12:
            header = headers.pop(0)
            if header in visited:
                continue
            visited.add(header)
            contexts.append(self.facts(header))
            headers.extend(self.included_headers(header))
        pending = [test.fixture for test in tests if test.macro_kind != "TEST"]
        pending.extend(cls.name for cls in facts.classes if "Environment" in cls.bases)
        seen: set[str] = set()
        while pending and len(seen) < 12:
            name = pending.pop(0)
            if name in seen:
                continue
            seen.add(name)
            matches = [cls for context in contexts for cls in context.classes if cls.name == name]
            if len(matches) != 1:
                continue
            cls = matches[0]
            role = "test_candidate" if cls.file_path == path else "test_fixture"
            self.add(cls.file_path, cls.start_line, cls.end_line, role)
            for node in self.nodes:
                qualified = node.qualified_name or ""
                if (
                    node.name in LIFECYCLE_METHODS
                    and (
                        qualified == f"{cls.name}::{node.name}"
                        or qualified.endswith(f"::{cls.name}::{node.name}")
                    )
                    and (
                        node.file_path == path
                        or is_under_paths(node.file_path, self.plan.test_paths)
                    )
                ):
                    self.node(node, "test_fixture")
            pending.extend(cls.bases)

        first_unit = min(
            [item.start_line for item in facts.tests]
            + [item.start_line for item in facts.classes]
            + [len(lines) + 1]
        )
        self.add(path, 1, min(160, first_unit - 1), "test_candidate")
        if not tests:
            anchors = [i + 1 for i, line in enumerate(lines) if symbol_score(line, symbols)]
            if anchors:
                self.add(path, max(1, anchors[0] - 16), anchors[0] + 32, "test_candidate")

    def manifest(self) -> list[dict[str, Any]]:
        return [
            {
                key: item[key]
                for key in ("refId", "role", "filePath", "startLine", "endLine", "contentHash")
            }
            for item in self.items
        ]
