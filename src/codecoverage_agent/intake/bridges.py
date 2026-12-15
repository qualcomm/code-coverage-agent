# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Cross-language call links that CodeGraph does not draw.

CodeGraph resolves calls within one language. A Java ``native`` method, a Rust
``extern "C"`` function or a CPython method table joins two languages by a naming
rule or a registration table instead. Each link found here is either *exact*: one
rule names exactly one target, and B walks it like any call; or *probable*: a name
guess or several candidates, reported next to a not-covered API but never counted.

Links come from the Build's fingerprinted sources and the graph's own nodes. The
result is sorted, so the same Build always yields the same snapshot.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping

from ..codegraph import (
    BRIDGE_PROVENANCE_PREFIX,
    PROBABLE_BRIDGE_PROVENANCE_PREFIX,
    is_c_family,
    normalize_relative_path,
    read_call_edges,
    read_node_rows,
)
from ..snapshots import CPP_SOURCE_SUFFIXES

MAX_SOURCE_BYTES = 4 * 1024 * 1024
FUNCTION_KINDS = frozenset({"function", "method"})
OTHER_LANGUAGE_BY_SUFFIX = {".java": "java", ".rs": "rust", ".py": "python"}


@dataclass(frozen=True, order=True)
class BridgeEdge:
    source: str
    target: str
    bridge: str
    confidence: str
    evidence: str
    line: int | None = None
    candidates: tuple[str, ...] = ()

    @property
    def exact(self) -> bool:
        return self.confidence == "exact"

    @property
    def provenance(self) -> str:
        prefix = BRIDGE_PROVENANCE_PREFIX if self.exact else PROBABLE_BRIDGE_PROVENANCE_PREFIX
        return prefix + self.bridge

    @property
    def edge_id(self) -> str:
        payload = "\0".join((self.source, self.target, self.bridge)).encode()
        return "bridge:" + hashlib.sha256(payload).hexdigest()[:32]

    @property
    def metadata(self) -> str:
        value: dict[str, object] = {
            "bridge": self.bridge,
            "confidence": self.confidence,
            "evidence": self.evidence,
        }
        if self.candidates:
            value["candidates"] = list(self.candidates)
        return json.dumps(value, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class _Node:
    id: str
    kind: str
    name: str
    qualified_name: str
    file_path: str
    language: str
    start_line: int
    end_line: int

    def contains(self, line: int) -> bool:
        return self.start_line <= line <= self.end_line


# Comments are blanked to spaces so offsets and line numbers never move. ``text``
# keeps string literals (registration tables name functions in them); ``code``
# blanks them too, for brace matching and call scanning.
_C_TOKENS = re.compile(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])\'', re.S)
_PY_TOKENS = re.compile(
    r'#[^\n]*|"""(?:\\.|.)*?"""|\'\'\'(?:\\.|.)*?\'\'\''
    r'|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'',
    re.S,
)


def _blank(value: str) -> str:
    return re.sub(r"[^\n]", " ", value)


@dataclass
class _Source:
    path: str
    text: str
    code: str
    line_starts: list[int]

    @classmethod
    def parse(cls, path: str, raw: str, python: bool) -> _Source:
        tokens = _PY_TOKENS if python else _C_TOKENS
        comments = ("#", '"""', "'''") if python else ("//", "/*")

        def text(match: re.Match[str]) -> str:
            value = match.group()
            return _blank(value) if value.startswith(comments) else value

        kept = tokens.sub(text, raw)
        code = tokens.sub(lambda match: _blank(match.group()), raw)
        starts = [0, *(index + 1 for index, char in enumerate(raw) if char == "\n")]
        return cls(path, kept, code, starts)

    def line(self, offset: int) -> int:
        return bisect.bisect_right(self.line_starts, offset)

    def offset(self, line: int) -> int:
        return self.line_starts[min(max(line, 1), len(self.line_starts)) - 1]

    def lines(self, start: int, end: int, *, code: bool = False) -> str:
        value = self.code if code else self.text
        stop = self.line_starts[end] if end < len(self.line_starts) else len(value)
        return value[self.offset(start) : stop]

    def block_end(self, opening: int) -> int:
        """Offset just past the ``}`` matching the ``{`` at ``opening``."""
        depth = 0
        for index in range(opening, len(self.code)):
            char = self.code[index]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return index + 1
        return len(self.code)


def _language(row: Mapping[str, object], file_path: str) -> str:
    language = str(row.get("language") or "").lower()
    if language:
        return "c" if is_c_family(language) else language
    suffix = os.path.splitext(file_path)[1].lower()
    if suffix in CPP_SOURCE_SUFFIXES:
        return "c"
    return OTHER_LANGUAGE_BY_SUFFIX.get(suffix, "")


def _jni_mangle(value: str) -> str:
    """JNI "Resolving Native Method Names": ``/`` separates, the rest is escaped."""
    result = []
    for char in value:
        if char == "/":
            result.append("_")
        elif char == "_":
            result.append("_1")
        elif char == ";":
            result.append("_2")
        elif char == "[":
            result.append("_3")
        elif char.isascii() and char.isalnum():
            result.append(char)
        else:
            units = char.encode("utf-16-be")
            result.extend(
                f"_0{int.from_bytes(units[index : index + 2], 'big'):04x}"
                for index in range(0, len(units), 2)
            )
    return "".join(result)


def _names_pattern(prefix: str, names: Iterable[str], suffix: str) -> re.Pattern[str]:
    # Longest first, so a name never stops a longer name that starts with it.
    ordered = sorted(set(names), key=lambda name: (-len(name), name))
    alternatives = "|".join(re.escape(name) for name in ordered)
    return re.compile(f"{prefix}({alternatives}){suffix}")


@dataclass
class _Graph:
    nodes: list[_Node]
    existing: set[tuple[str, str]]
    functions: dict[str, list[_Node]] = field(default_factory=lambda: defaultdict(list))
    files: dict[str, _Node] = field(default_factory=dict)
    by_name: dict[tuple[str, str], list[_Node]] = field(default_factory=lambda: defaultdict(list))
    sources: dict[str, _Source | None] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for node in self.nodes:
            if node.kind in FUNCTION_KINDS:
                self.functions[node.file_path].append(node)
                self.by_name[(node.language, node.name)].append(node)
            elif node.kind == "file":
                self.files.setdefault(node.file_path, node)

    def caller(self, file_path: str, line: int) -> _Node | None:
        """The smallest function around ``line``, else the file for file-scope code."""
        enclosing = [node for node in self.functions.get(file_path, ()) if node.contains(line)]
        if enclosing:
            return min(enclosing, key=lambda node: (node.end_line - node.start_line, node.id))
        return self.files.get(file_path)

    def declared_at(self, file_path: str, name: str, line: int) -> list[_Node]:
        return [
            node
            for node in self.functions.get(file_path, ())
            if node.name == name and node.contains(line)
        ]

    def is_declaration(self, node: _Node) -> bool:
        source = self.sources.get(node.file_path)
        return source is not None and "{" not in source.lines(
            node.start_line, node.end_line, code=True
        )

    def is_static(self, node: _Node) -> bool:
        """A file-local C function cannot be the target of a link from another file."""
        source = self.sources.get(node.file_path)
        if source is None or node.kind != "function" or "::" in node.qualified_name:
            return False
        head = source.lines(node.start_line, node.start_line + 2, code=True)
        position = re.search(rf"\b{re.escape(node.name)}\b", head)
        return bool(re.search(r"\bstatic\b", head[: position.start() if position else None]))

    def c_functions(self, name: str, prefer_file: str | None = None) -> tuple[list[_Node], bool]:
        """C/C++ definitions ``name`` can mean, and whether that is exactly one."""
        short = name.rsplit("::", 1)[-1]
        candidates = [
            node
            for node in self.by_name.get(("c", short), ())
            if "::" not in name
            or node.qualified_name == name
            or node.qualified_name.endswith("::" + name)
        ]
        definitions = [node for node in candidates if not self.is_declaration(node)]
        if prefer_file:
            local = [node for node in definitions if node.file_path == prefer_file]
            if local:
                return local, len(local) == 1
        public = [node for node in definitions if not self.is_static(node)]
        return public, len(public) == 1


class _Links:
    def __init__(self, existing: set[tuple[str, str]]) -> None:
        self.existing = existing
        self.edges: dict[tuple[str, str], BridgeEdge] = {}

    def add(
        self,
        caller: _Node | None,
        targets: Iterable[_Node],
        bridge: str,
        *,
        exact: bool,
        evidence: str,
        line: int | None,
    ) -> None:
        if caller is None:
            return
        ids = tuple(sorted({target.id for target in targets}))
        confidence = "exact" if exact and len(ids) == 1 else "probable"
        for target in ids:
            key = (caller.id, target)
            if target == caller.id or key in self.existing:
                continue
            edge = BridgeEdge(
                caller.id,
                target,
                bridge,
                confidence,
                evidence,
                line,
                ids if confidence == "probable" else (),
            )
            current = self.edges.get(key)
            if current is None or self._rank(edge) < self._rank(current):
                self.edges[key] = edge

    @staticmethod
    def _rank(edge: BridgeEdge) -> tuple:
        return (not edge.exact, edge.line or 0, edge.bridge, edge.evidence)


# --- Java --------------------------------------------------------------------

_JAVA_PACKAGE = re.compile(r"^[ \t]*package[ \t]+([\w.]+)[ \t]*;", re.M)
_JAVA_SCOPE = re.compile(r"\b(?:class|interface|enum|record)\s+([A-Za-z_$][\w$]*)|[{}]")
_JAVA_NATIVE = re.compile(r"\bnative\b[^;{}()=]*?\b([A-Za-z_$][\w$]*)\s*\(")


@dataclass
class _JavaFile:
    source: _Source
    package: str
    changes: list[int]
    scopes: list[tuple[str | None, ...]]

    @classmethod
    def parse(cls, source: _Source) -> _JavaFile:
        found = _JAVA_PACKAGE.search(source.code)
        stack: list[str | None] = []
        pending: str | None = None
        changes, scopes = [0], [()]
        for match in _JAVA_SCOPE.finditer(source.code):
            if match.group(1):
                pending = match.group(1)
                continue
            if match.group() == "{":
                stack.append(pending)
                pending = None
            elif stack:
                stack.pop()
            changes.append(match.end())
            scopes.append(tuple(stack))
        return cls(source, found.group(1) if found else "", changes, scopes)

    def types_at(self, offset: int) -> tuple[str, ...] | None:
        """Enclosing named types; ``None`` inside a method, lambda or anonymous class."""
        scope = self.scopes[bisect.bisect_right(self.changes, offset) - 1]
        if not scope or None in scope:
            return None
        return tuple(name for name in scope if name is not None)

    def class_names(self, types: tuple[str, ...]) -> tuple[str, str]:
        """Dotted source name and JNI binary name (``a/b/Outer$Inner``)."""
        dotted = ".".join((*([self.package] if self.package else []), *types))
        binary = "/".join(self.package.split(".")) + "/" if self.package else ""
        return dotted, binary + "$".join(types)


@dataclass
class _Java:
    methods: dict[tuple[str, str], list[_Node]] = field(default_factory=lambda: defaultdict(list))
    classes: set[str] = field(default_factory=set)
    natives: dict[tuple[str, str], list[_Node]] = field(default_factory=lambda: defaultdict(list))
    native_declarations: dict[tuple[str, str], int] = field(
        default_factory=lambda: defaultdict(int)
    )
    native_lines: dict[str, tuple[str, int]] = field(default_factory=dict)


def _index_java(graph: _Graph, sources: list[_Source]) -> _Java:
    java = _Java()
    for source in sources:
        parsed = _JavaFile.parse(source)
        for node in graph.functions.get(source.path, ()):
            line_start = source.offset(node.start_line)
            line = source.lines(node.start_line, node.start_line, code=True)
            position = re.search(rf"(?<![\w$]){re.escape(node.name)}\s*\(", line)
            types = parsed.types_at(line_start + (position.start() if position else 0))
            if types:
                dotted, _ = parsed.class_names(types)
                java.methods[(dotted, node.name)].append(node)
                java.classes.add(dotted)
        for match in _JAVA_NATIVE.finditer(source.code):
            types = parsed.types_at(match.start(1))
            if not types:
                continue
            _, binary = parsed.class_names(types)
            line = source.line(match.start(1))
            key = (binary, match.group(1))
            java.native_declarations[key] += 1
            for node in graph.declared_at(source.path, match.group(1), line):
                java.natives[key].append(node)
                java.native_lines[node.id] = (source.path, line)
    return java


def _link_jni_names(graph: _Graph, java: _Java, links: _Links) -> None:
    exported = defaultdict(list)
    for (language, name), nodes in graph.by_name.items():
        if language == "c" and name.startswith("Java_"):
            exported[name].extend(
                node
                for node in nodes
                if not graph.is_declaration(node) and not graph.is_static(node)
            )
    if not exported:
        return
    for (binary, method), natives in sorted(java.natives.items()):
        short = f"Java_{_jni_mangle(binary)}_{_jni_mangle(method)}"
        targets = exported.get(short, [])
        # The VM tries the short name first; the long ``__<signature>`` form is
        # only needed for overloads, which source text alone cannot tell apart.
        exact = len(targets) == 1
        if not targets:
            targets = [
                node
                for name, nodes in exported.items()
                if name.startswith(short + "__")
                for node in nodes
            ]
            exact = len(targets) == 1 and java.native_declarations[(binary, method)] == 1
        if not targets:
            continue
        first = min(targets, key=lambda node: (node.file_path, node.start_line))
        for native in natives:
            links.add(
                native,
                targets,
                "jni",
                exact=exact,
                evidence=f"{first.file_path}:{first.start_line}",
                line=java.native_lines[native.id][1],
            )


_JNI_TABLE = re.compile(r"\bJNINativeMethod\b[^=;{]*=\s*(?=\{)")
_JNI_ENTRY = re.compile(
    r'\{\s*"([^"]+)"\s*,\s*"([^"]*)"\s*,\s*'
    r"(?:\(\s*void\s*\*\s*\)\s*|reinterpret_cast\s*<\s*void\s*\*\s*>\s*\(\s*)?"
    r"\(?\s*&?\s*([A-Za-z_]\w*(?:::\w+)*)"
)
# C++ ``env->FindClass("a/b/C")`` and C ``(*env)->FindClass(env, "a/b/C")``.
_FIND_CLASS = re.compile(r'\bFindClass\s*\(\s*(?:[A-Za-z_]\w*\s*,\s*)?"([^"]+)"')


def _link_jni_tables(graph: _Graph, java: _Java, sources: list[_Source], links: _Links) -> None:
    natives_by_method: dict[str, list[str]] = defaultdict(list)
    for binary, method in java.natives:
        natives_by_method[method].append(binary)
    for source in sources:
        if "JNINativeMethod" not in source.text:
            continue
        found_classes = set(_FIND_CLASS.findall(source.text))
        for table in _JNI_TABLE.finditer(source.code):
            body = source.text[table.end() : source.block_end(table.end())]
            for entry in _JNI_ENTRY.finditer(body):
                method, function = entry.group(1), entry.group(3)
                classes = sorted(set(natives_by_method[method]) & found_classes)
                java_exact = len(classes) == 1
                if not classes:
                    classes = sorted(natives_by_method[method])
                natives = [node for binary in classes for node in java.natives[(binary, method)]]
                java_exact = java_exact and len(natives) == 1
                targets, c_exact = graph.c_functions(function, prefer_file=source.path)
                line = source.line(table.end() + entry.start())
                for native in natives:
                    links.add(
                        native,
                        targets,
                        "jni-register",
                        exact=java_exact and c_exact,
                        evidence=f"{source.path}:{line}",
                        line=java.native_lines[native.id][1],
                    )


# --- Rust --------------------------------------------------------------------

_RUST_EXPORT = re.compile(
    r'#\[\s*(?:unsafe\s*\(\s*)?(?:no_mangle|export_name\s*=\s*"([^"]+)")\s*\)?\s*\]'
)
_RUST_EXPORTED_FN = re.compile(
    r"(?:\s*#\[[^\]]*\])*\s*(?:pub(?:\s*\([^)]*\))?\s+)?(?:const\s+)?(?:async\s+)?"
    r'(?:unsafe\s+)?(?:extern\s*(?:"[^"]*"\s*)?)?fn\s+([A-Za-z_]\w*)'
)
_RUST_EXTERN_BLOCK = re.compile(r'\bextern\s*"C(?:-unwind)?"\s*(?=\{)')
_RUST_IMPORTED_FN = re.compile(
    r'(?:#\[\s*link_name\s*=\s*"([^"]+)"\s*\]\s*)?(?:#\[[^\]]*\]\s*)*'
    r"(?:pub(?:\s*\([^)]*\))?\s+)?(?:safe\s+|unsafe\s+)?fn\s+([A-Za-z_]\w*)"
)


def _link_c_to_rust(
    graph: _Graph, rust: list[_Source], c_sources: list[_Source], links: _Links
) -> None:
    exports: dict[str, list[_Node]] = defaultdict(list)
    for source in rust:
        for attribute in _RUST_EXPORT.finditer(source.text):
            function = _RUST_EXPORTED_FN.match(source.text, attribute.end())
            if not function:
                continue
            symbol = attribute.group(1) or function.group(1)
            line = source.line(function.start(1))
            exports[symbol].extend(graph.declared_at(source.path, function.group(1), line))
    # A C/C++ definition of the same name is what C code links to instead.
    exports = {
        symbol: nodes
        for symbol, nodes in exports.items()
        if nodes and not graph.c_functions(symbol)[0]
    }
    if not exports:
        return
    calls = _names_pattern(r"(?<![\w.])(?<!->)(?<!::)", exports, r"\s*\(")
    for source in c_sources:
        for match in calls.finditer(source.code):
            line = source.line(match.start(1))
            caller = graph.caller(source.path, line)
            # File-scope matches are prototypes; a function named alike is its declaration.
            if caller is None or caller.kind == "file" or caller.name == match.group(1):
                continue
            targets = exports[match.group(1)]
            links.add(
                caller,
                targets,
                "rust-export",
                exact=len(targets) == 1,
                evidence=f"{source.path}:{line}",
                line=line,
            )


def _link_rust_to_c(graph: _Graph, rust: list[_Source], links: _Links) -> None:
    imports: dict[str, str] = {}
    blocks: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for source in rust:
        for block in _RUST_EXTERN_BLOCK.finditer(source.text):
            end = source.block_end(block.end())
            blocks[source.path].append((block.start(), end))
            for function in _RUST_IMPORTED_FN.finditer(source.text, block.end(), end):
                imports.setdefault(function.group(2), function.group(1) or function.group(2))
    if not imports:
        return

    def in_block(path: str, offset: int) -> bool:
        return any(start <= offset < end for start, end in blocks.get(path, ()))

    def is_declaration(node: _Node) -> bool:
        source = graph.sources.get(node.file_path)
        return source is not None and in_block(node.file_path, source.offset(node.start_line))

    calls = _names_pattern(r"(?<![\w.])(?:[A-Za-z_]\w*::)*", imports, r"\s*\(")
    for source in rust:
        for match in calls.finditer(source.code):
            name = match.group(1)
            if in_block(source.path, match.start()) or re.search(
                r"\bfn\s*$", source.code[max(0, match.start() - 16) : match.start()]
            ):
                continue
            line = source.line(match.start(1))
            caller = graph.caller(source.path, line)
            targets, unique = graph.c_functions(imports[name])
            # A Rust function of the same name may be what this call means.
            shadowed = any(
                not is_declaration(node) for node in graph.by_name.get(("rust", name), ())
            )
            links.add(
                caller,
                targets,
                "rust-extern",
                exact=unique and not shadowed,
                evidence=f"{source.path}:{line}",
                line=line,
            )


# --- Python ------------------------------------------------------------------

_PY_METHOD_TABLE = re.compile(r"\bPyMethodDef\b[^=;{]*=\s*(?=\{)")
_PY_METHOD_ENTRY = re.compile(
    r'\{\s*"([A-Za-z_]\w*)"\s*,\s*'
    r"(?:\(\s*PyCFunction(?:WithKeywords)?\s*\)\s*|_PyCFunction_CAST\s*\(\s*)?"
    r"\(?\s*&?\s*([A-Za-z_]\w*)"
)
_PY_MODULE_DEF = re.compile(r'PyModuleDef_HEAD_INIT\s*,\s*"([\w.]+)"')
_PY_INIT = re.compile(r"\bPyInit_(\w+)\s*\(")
_PYBIND_MODULE = re.compile(r"\b(?:PYBIND11_MODULE|NB_MODULE)\s*\(\s*(\w+)\s*,\s*(\w+)")
_PY_IMPORT = re.compile(r"^[ \t]*import[ \t]+([^\n;]+)", re.M)
_PY_FROM = re.compile(r"^[ \t]*from[ \t]+([\w.]+)[ \t]+import[ \t]*(\([^)]*\)|[^\n;]+)", re.M)
_PY_CDLL = re.compile(
    r"(?<![\w.])([A-Za-z_]\w*)\s*=\s*(?:ctypes\s*\.\s*)?"
    r"(?:CDLL|PyDLL|WinDLL|cdll\s*\.\s*LoadLibrary|\w+\s*\.\s*dlopen)\s*\("
)
_PY4J = re.compile(r"\bjvm\s*\.\s*((?:[A-Za-z_$][\w$]*\s*\.\s*)+)([A-Za-z_$][\w$]*)\s*\(")
_JCLASS = re.compile(
    r"(?<![\w.])([A-Za-z_]\w*)\s*=\s*(?:jpype\s*\.\s*)?JClass\s*\(\s*[\"']([\w.$]+)[\"']\s*\)"
)
_JAVA_ARGV = re.compile(r"""\[\s*["']java["']\s*,([^\]]*)\]""")
_JAVA_COMMAND = re.compile(r"""["']java[ \t]+([^"'\n]+)["']""")
_JAVA_CLASS_NAME = re.compile(r"^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*$")
_JAVA_OPTIONS_WITH_VALUE = frozenset({"-cp", "-classpath", "--class-path", "-p", "--module-path"})


def _python_exports(graph: _Graph, c_sources: list[_Source]) -> dict[tuple[str, str], list]:
    """``(module, python name)`` to the C function and table line that registers it."""
    exports: dict[tuple[str, str], list[tuple[str, _Source, int, str]]] = defaultdict(list)
    for source in c_sources:
        if "PyMethodDef" in source.text:
            modules = {
                name.rsplit(".", 1)[-1]
                for name in (*_PY_MODULE_DEF.findall(source.text), *_PY_INIT.findall(source.code))
            }
            for table in _PY_METHOD_TABLE.finditer(source.code):
                body = source.text[table.end() : source.block_end(table.end())]
                for entry in _PY_METHOD_ENTRY.finditer(body):
                    line = source.line(table.end() + entry.start())
                    for module in modules:
                        exports[(module, entry.group(1))].append(
                            (entry.group(2), source, line, "cpython")
                        )
        for module in _PYBIND_MODULE.finditer(source.text):
            definition = re.compile(
                rf'\b{re.escape(module.group(2))}\s*\.\s*def\s*\(\s*"(\w+)"\s*,\s*'
                r"(?:py::overload_cast\s*<[^>]*>\s*\(\s*)?&?\s*([A-Za-z_][\w:]*)"
            )
            for entry in definition.finditer(source.text, module.end()):
                line = source.line(entry.start())
                exports[(module.group(1), entry.group(1))].append(
                    (entry.group(2), source, line, "pybind11")
                )
    return exports


def _python_imports(source: _Source) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    """Module aliases (``alias`` -> module) and imported names (``name`` -> module, name)."""
    modules: dict[str, str] = {}
    names: dict[str, tuple[str, str]] = {}
    for match in _PY_IMPORT.finditer(source.text):
        for item in match.group(1).split(","):
            parts = item.split()
            if not parts:
                continue
            module = parts[0]
            alias = parts[2] if len(parts) == 3 and parts[1] == "as" else module
            modules[alias] = module.rsplit(".", 1)[-1]
    for match in _PY_FROM.finditer(source.text):
        package = match.group(1).rsplit(".", 1)[-1]
        for item in match.group(2).strip("()").replace("\n", " ").split(","):
            parts = item.split()
            if not parts or parts[0] == "*":
                continue
            alias = parts[2] if len(parts) == 3 and parts[1] == "as" else parts[0]
            names[alias] = (package, parts[0])
            modules.setdefault(alias, parts[0])
    return modules, names


def _link_python(
    graph: _Graph,
    python: list[_Source],
    c_sources: list[_Source],
    java: _Java,
    links: _Links,
) -> None:
    exports = _python_exports(graph, c_sources)
    for source in python:
        modules, names = _python_imports(source)
        if exports:
            for alias, module in modules.items():
                attribute = re.compile(rf"(?<![\w.]){re.escape(alias)}\s*\.\s*(\w+)\s*\(")
                for match in attribute.finditer(source.code):
                    _link_python_export(
                        graph, source, links, exports, (module, match.group(1)), match.start()
                    )
            for alias, key in names.items():
                if key not in exports:
                    continue
                for match in re.finditer(rf"(?<![\w.]){re.escape(alias)}\s*\(", source.code):
                    if not re.search(
                        r"\bdef\s*$", source.code[max(0, match.start() - 8) : match.start()]
                    ):
                        _link_python_export(graph, source, links, exports, key, match.start())
        for library in _PY_CDLL.finditer(source.code):
            attribute = re.compile(rf"(?<![\w.]){re.escape(library.group(1))}\s*\.\s*(\w+)\s*\(")
            for match in attribute.finditer(source.code, library.end()):
                line = source.line(match.start())
                links.add(
                    graph.caller(source.path, line),
                    graph.c_functions(match.group(1))[0],
                    "ctypes",
                    exact=False,
                    evidence=f"{source.path}:{line}",
                    line=line,
                )
        _link_python_to_java(graph, source, java, links)


def _link_python_export(
    graph: _Graph,
    source: _Source,
    links: _Links,
    exports: Mapping[tuple[str, str], list],
    key: tuple[str, str],
    offset: int,
) -> None:
    registered = exports.get(key)
    if not registered:
        return
    line = source.line(offset)
    targets: list[_Node] = []
    exact = len(registered) == 1
    for function, table, table_line, bridge in registered:
        found, unique = graph.c_functions(function, prefer_file=table.path)
        targets.extend(found)
        exact = exact and unique
    links.add(
        graph.caller(source.path, line),
        targets,
        registered[0][3],
        exact=exact,
        evidence=f"{registered[0][1].path}:{registered[0][2]}",
        line=line,
    )


def _link_python_to_java(graph: _Graph, source: _Source, java: _Java, links: _Links) -> None:
    def link(class_name: str, method: str, offset: int, bridge: str, exact: bool) -> None:
        class_name = class_name.replace("$", ".")
        if class_name not in java.classes:
            return
        targets = java.methods.get((class_name, method), [])
        line = source.line(offset)
        links.add(
            graph.caller(source.path, line),
            targets,
            bridge,
            exact=exact and len(targets) == 1,
            evidence=f"{source.path}:{line}",
            line=line,
        )

    for match in _PY4J.finditer(source.code):
        class_name = re.sub(r"\s+", "", match.group(1)).rstrip(".")
        link(class_name, match.group(2), match.start(), "py4j", True)
    for match in _JCLASS.finditer(source.text):
        attribute = re.compile(rf"(?<![\w.]){re.escape(match.group(1))}\s*\.\s*(\w+)\s*\(")
        for call in attribute.finditer(source.code, match.end()):
            link(match.group(2), call.group(1), call.start(), "jpype", True)
    commands = [
        (match.start(), re.findall(r"""["']([^"']*)["']""", match.group(1)))
        for match in _JAVA_ARGV.finditer(source.text)
    ] + [(match.start(), match.group(1).split()) for match in _JAVA_COMMAND.finditer(source.text)]
    for offset, arguments in commands:
        class_name = _java_main_class(arguments)
        if class_name:
            link(class_name, "main", offset, "subprocess-java", False)


def _java_main_class(arguments: list[str]) -> str | None:
    """The class ``java [options] <class>`` runs; ``-jar`` needs the jar's manifest."""
    skip = False
    for argument in arguments:
        if skip:
            skip = False
            continue
        if argument in {"-jar", "--jar"}:
            return None
        if argument in _JAVA_OPTIONS_WITH_VALUE:
            skip = True
            continue
        if argument.startswith("-"):
            continue
        if _JAVA_CLASS_NAME.match(argument) and not argument.endswith((".jar", ".zip", ".class")):
            return argument
        return None
    return None


# --- Entry point ---------------------------------------------------------------


def find_bridges(
    database: Path,
    root: Path,
    sources: Mapping[str, str] | Iterable[str],
    *,
    progress: Callable[[str], None] | None = None,
) -> list[BridgeEdge]:
    """Exact and probable cross-language call links for one indexed Build."""
    relatives = sorted(normalize_relative_path(path) for path in sources)
    by_language: dict[str, list[str]] = defaultdict(list)
    for relative in relatives:
        suffix = os.path.splitext(relative)[1].lower()
        language = "c" if suffix in CPP_SOURCE_SUFFIXES else OTHER_LANGUAGE_BY_SUFFIX.get(suffix)
        if language:
            by_language[language].append(relative)
    if not any(by_language.get(language) for language in ("java", "rust", "python")):
        return []
    if progress:
        progress("Linking cross-language calls")
    nodes = []
    for row in read_node_rows(database):
        file_path = normalize_relative_path(row.get("file_path"))
        start, end = row.get("start_line"), row.get("end_line")
        if type(start) is not int:
            start = 0
        nodes.append(
            _Node(
                id=str(row["id"]),
                kind=str(row.get("kind") or ""),
                name=str(row.get("name") or ""),
                qualified_name=str(row.get("qualified_name") or row.get("name") or ""),
                file_path=file_path,
                language=_language(row, file_path),
                start_line=start,
                end_line=end if type(end) is int and end >= start else start,
            )
        )
    graph = _Graph(nodes, set(read_call_edges(database)))
    resolved_root = root.resolve()
    parsed: dict[str, list[_Source]] = defaultdict(list)
    for language, paths in by_language.items():
        for relative in paths:
            source = _read(resolved_root, relative, language == "python")
            graph.sources[relative] = source
            if source is not None:
                parsed[language].append(source)
    links = _Links(graph.existing)
    java = _index_java(graph, parsed["java"])
    _link_jni_names(graph, java, links)
    _link_jni_tables(graph, java, parsed["c"], links)
    _link_c_to_rust(graph, parsed["rust"], parsed["c"], links)
    _link_rust_to_c(graph, parsed["rust"], links)
    _link_python(graph, parsed["python"], parsed["c"], java, links)
    return sorted(links.edges.values())


def _read(root: Path, relative: str, python: bool) -> _Source | None:
    path = root / relative
    try:
        if path.stat().st_size > MAX_SOURCE_BYTES:
            return None
        raw = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None
    return _Source.parse(relative, raw, python)
