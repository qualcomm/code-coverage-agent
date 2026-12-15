# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Bounded C/C++ header discovery and declaration-to-CodeGraph grounding."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping

import tree_sitter_cpp
from tree_sitter import Language, Node, Parser

from ..codegraph import is_c_family
from ..snapshots import CPP_SOURCE_SUFFIXES, IGNORED_DIRECTORIES
from ..snapshots import source_files as list_source_files
from .models import HeaderCandidate

HEADER_SUFFIXES = frozenset({".h", ".hh", ".hpp", ".hxx"})
SignatureKey = tuple[str, tuple[str, ...], tuple[str, ...]]
_LINKAGE_GUARD = re.compile(
    rb"^[ \t]*#[ \t]*(?:ifdef[ \t]+__cplusplus|if[ \t]+defined[ \t]*"
    rb"(?:\([ \t]*__cplusplus[ \t]*\)|__cplusplus))[ \t]*\r?\n"
    rb'[ \t]*(?P<body>extern[ \t]+"C"[ \t]*\{|\})[ \t]*\r?\n'
    rb"[ \t]*#[ \t]*endif[ \t]*(?://[^\r\n]*)?\r?$",
    re.MULTILINE,
)


def parse_header_references(value: str) -> tuple[str, ...] | None:
    """Return explicit header references, or ``None`` for category/prose input."""

    references = tuple(
        dict.fromkeys(
            item.strip().strip("`-• \"'")
            for item in re.split(r"[\r\n,;]+", value.strip())
            if item.strip().strip("`-• \"'")
        )
    )
    if not references:
        return None
    if all(
        Path(item.replace("\\", "/")).suffix.casefold() in HEADER_SUFFIXES for item in references
    ):
        return references
    return None


@dataclass(frozen=True)
class HeaderDeclaration:
    name: str
    qualified_name: str
    signature: str


@dataclass(frozen=True)
class SourceDefinition:
    declaration: HeaderDeclaration
    start_line: int
    end_line: int


class HeaderCatalogBuilder:
    """Discover product headers and join their declarations to exact graph nodes."""

    MAX_HEADER_BYTES = 4 * 1024 * 1024

    def build(
        self,
        project_root: Path,
        graph_rows: Iterable[Mapping[str, object]],
        *,
        product_paths: tuple[str, ...] = (),
        excluded_paths: tuple[str, ...] = (),
        source_files: Iterable[str] | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> tuple[HeaderCandidate, ...]:
        """``source_files`` are the Build's fingerprinted relative paths; listed when omitted."""
        root = project_root.expanduser().resolve()
        normalized_products = self._normalize_paths(product_paths)
        normalized_excluded = self._normalize_paths(excluded_paths)
        graph_nodes = self._eligible_graph_nodes(
            graph_rows,
            normalized_products,
            normalized_excluded,
        )
        if progress:
            progress("Finding product headers")
        sources = (
            tuple(source_files)
            if source_files is not None
            else tuple(relative for relative, _ in list_source_files(root))
        )
        paths = self._discover_headers(root, sources, normalized_products, normalized_excluded)
        test_references = self._test_references(root, sources, paths, normalized_excluded, progress)
        parsed_headers = []
        for count, path in enumerate(paths, 1):
            if progress:
                progress(f"Reading product headers: {count}/{len(paths)}")
            parsed_headers.append((path, *self._parse(path)))
        graph_signatures = {str(row.get("id")): row.get("signature") for row in graph_nodes}
        graph_nodes = self._resolve_source_signatures(
            root,
            graph_nodes,
            {
                self._symbol_key(item.name)
                for _, declarations, _ in parsed_headers
                for item in declarations
            },
            progress=progress,
        )
        recovered = {
            str(row.get("id")): str(row["signature"])
            for row in graph_nodes
            if row.get("signature") and not graph_signatures.get(str(row.get("id")))
        }
        by_qualified: dict[str, list[Mapping[str, object]]] = {}
        by_name: dict[str, list[Mapping[str, object]]] = {}
        for row in graph_nodes:
            qualified = self._symbol_key(str(row.get("qualified_name") or ""))
            name = self._symbol_key(str(row.get("name") or ""))
            by_qualified.setdefault(qualified, []).append(row)
            by_name.setdefault(name, []).append(row)
        # Build-scoped caches: never reuse facts across graph snapshots.
        signature_keys: dict[tuple[str, str], SignatureKey | None] = {}
        candidates: list[HeaderCandidate] = []
        for count, (path, declarations, diagnostics) in enumerate(parsed_headers, 1):
            if progress:
                progress(f"Matching header declarations: {count}/{len(parsed_headers)} headers")
            relative_path = path.relative_to(root).as_posix()
            grounded = [
                self._ground_declaration(item, by_qualified, by_name, signature_keys)
                for item in declarations
            ]
            node_ids = tuple(sorted({node_id for matches in grounded for node_id in matches}))
            candidates.append(
                HeaderCandidate(
                    candidate_id=f"header:{relative_path}",
                    label=relative_path,
                    source="header",
                    evidence_count=len(node_ids),
                    path=relative_path,
                    declarations=tuple(
                        dict.fromkeys(item.qualified_name or item.name for item in declarations)
                    ),
                    api_node_ids=node_ids,
                    unresolved_declarations=tuple(
                        f"Unresolved declaration: {item.signature}"
                        for item, matches in zip(declarations, grounded)
                        if not matches
                    ),
                    diagnostics=diagnostics,
                    declaration_count=len(declarations),
                    test_references=test_references.get(relative_path, ()),
                    recovered_signatures={
                        node_id: recovered[node_id] for node_id in node_ids if node_id in recovered
                    },
                )
            )
        return tuple(
            sorted(
                candidates,
                key=lambda item: item.path.casefold(),
            )
        )

    @classmethod
    def _test_references(
        cls,
        root: Path,
        sources: tuple[str, ...],
        headers: tuple[Path, ...],
        test_paths: tuple[str, ...],
        progress: Callable[[str], None] | None,
    ) -> dict[str, tuple[str, ...]]:
        """Literal includes are discovery clues, never a coverage denominator."""
        suffixes: dict[str, set[str]] = {}
        for path in headers:
            parts = path.relative_to(root).parts
            for index in range(len(parts)):
                suffixes.setdefault("/".join(parts[index:]), set()).add("/".join(parts))
        files = sorted(
            {
                root / relative
                for relative in sources
                if test_paths
                and cls._is_within_any(relative, test_paths)
                and os.path.splitext(relative)[1].lower() in CPP_SOURCE_SUFFIXES
            }
        )
        references: dict[str, set[str]] = {}
        for count, file in enumerate(files, 1):
            if progress:
                progress(f"Reading test includes: {count}/{len(files)} files")
            source = file.read_bytes()
            if b"include" not in source:
                continue
            tree = Parser(Language(tree_sitter_cpp.language())).parse(source)
            for node in cls._walk_directives(source, tree.root_node):
                if node.type != "preproc_include":
                    continue
                value = node.child_by_field_name("path")
                if value is None or value.type not in {"string_literal", "system_lib_string"}:
                    continue
                include = cls._text(source, value).strip('<>"').replace("\\", "/")
                local = (file.parent / include).resolve()
                matches = set()
                if value.type == "string_literal" and local.is_relative_to(root):
                    local_name = local.relative_to(root).as_posix()
                    if local_name in suffixes.get(local_name, ()):
                        matches = {local_name}
                if not matches:
                    matches = suffixes.get(include, set())
                if len(matches) == 1:
                    references.setdefault(next(iter(matches)), set()).add(
                        file.relative_to(root).as_posix()
                    )
        return {path: tuple(sorted(files)) for path, files in references.items()}

    def _discover_headers(
        self,
        root: Path,
        sources: tuple[str, ...],
        product_paths: tuple[str, ...],
        excluded_paths: tuple[str, ...],
    ) -> tuple[Path, ...]:
        """Headers come from the fingerprinted source list, never a second tree walk."""
        discovered: dict[str, Path] = {}
        for relative_path in sources:
            if os.path.splitext(relative_path)[1].casefold() not in HEADER_SUFFIXES:
                continue
            if product_paths and not self._is_within_any(relative_path, product_paths):
                continue
            if self._is_within_any(relative_path, excluded_paths):
                continue
            discovered[relative_path.casefold()] = root / relative_path
        return tuple(discovered[key] for key in sorted(discovered))

    def _parse(self, path: Path) -> tuple[tuple[HeaderDeclaration, ...], tuple[str, ...]]:
        try:
            if path.stat().st_size > self.MAX_HEADER_BYTES:
                return (), ("Header exceeds the parser size limit",)
            source = path.read_bytes()
        except OSError as error:
            return (), (f"Header could not be read: {type(error).__name__}",)
        tree = Parser(Language(tree_sitter_cpp.language())).parse(self._parser_source(source))
        diagnostics = (
            ("Header contains syntax the parser could not resolve",)
            if tree.root_node.has_error
            else ()
        )
        declarations: list[HeaderDeclaration] = []
        for node in self._walk(tree.root_node):
            if node.type != "function_declarator":
                continue
            container = self._declaration_container(node)
            if container is None or self._is_function_pointer(node):
                continue
            if not self._is_public_declaration(source, container):
                continue
            name = self._declarator_name(source, node)
            if not name:
                continue
            qualified = name if "::" in name else self._qualify(source, container, name)
            signature = self._text(source, node).strip()
            declarations.append(
                HeaderDeclaration(
                    name=name.rsplit("::", 1)[-1],
                    qualified_name=qualified,
                    signature=signature,
                )
            )
        return tuple(dict.fromkeys(declarations)), diagnostics

    @classmethod
    def _eligible_graph_nodes(
        cls,
        rows: Iterable[Mapping[str, object]],
        product_paths: tuple[str, ...],
        excluded_paths: tuple[str, ...],
    ) -> tuple[Mapping[str, object], ...]:
        eligible = []
        for row in rows:
            if row.get("kind") not in {"function", "method"} or not row.get("id"):
                continue
            # Header APIs are C/C++; a Java or Rust function of the same name is not one.
            if not is_c_family(str(row.get("language") or "")):
                continue
            file_path = cls._normalize_path(str(row.get("file_path") or ""))
            if product_paths and not cls._is_within_any(file_path, product_paths):
                continue
            if cls._is_within_any(file_path, excluded_paths):
                continue
            eligible.append(row)
        return tuple(eligible)

    @staticmethod
    def _parser_source(source: bytes) -> bytes:
        """Mask paired C-linkage-only guards; preserve every byte/line position.

        Tree-sitter cannot join an extern-C block split across separate language
        guards. These wrappers change linkage, not declaration names or types.
        Other preprocessor branches and syntax errors remain visible.
        """
        guards = list(_LINKAGE_GUARD.finditer(source))
        depth = 0
        for match in guards:
            depth += 1 if match["body"].startswith(b"extern") else -1
            if depth < 0:
                return source
        if not guards or depth:
            return source
        return _LINKAGE_GUARD.sub(lambda match: re.sub(rb"[^\r\n]", b" ", match.group()), source)

    @classmethod
    def _resolve_source_signatures(
        cls,
        root: Path,
        rows: tuple[Mapping[str, object], ...],
        header_names: set[str],
        *,
        progress: Callable[[str], None] | None = None,
    ) -> tuple[Mapping[str, object], ...]:
        """Recover omitted signatures only from the graph node's exact definition."""
        definitions: dict[Path, dict[tuple[int, int, str, str], list[str]]] = {}
        paths: dict[str, Path | None] = {}
        resolved: list[Mapping[str, object]] = []
        for count, row in enumerate(rows, 1):
            if progress:
                progress(f"Resolving source signatures: {count}/{len(rows)} symbols")
            resolved.append(row)
            name = cls._symbol_key(str(row.get("name") or "")).rsplit("::", 1)[-1]
            if row.get("signature") or name not in header_names:
                continue
            start, end = row.get("start_line"), row.get("end_line")
            if type(start) is not int or type(end) is not int or start < 1 or end < start:
                continue
            try:
                file_path = str(row.get("file_path") or "")
                if file_path not in paths:
                    paths[file_path] = None
                    path = (root / file_path).resolve()
                    if not path.is_relative_to(root):
                        continue
                    relative = path.relative_to(root)
                    if relative.suffix.lower() not in CPP_SOURCE_SUFFIXES or any(
                        part in IGNORED_DIRECTORIES for part in relative.parts[:-1]
                    ):
                        continue
                    paths[file_path] = path
                path = paths[file_path]
                if path is None:
                    continue
                if path not in definitions:
                    lookup: dict[tuple[int, int, str, str], list[str]] = {}
                    for item in cls._read_source_definitions(path):
                        key = (
                            item.start_line,
                            item.end_line,
                            cls._symbol_key(item.declaration.qualified_name),
                            cls._symbol_key(item.declaration.name),
                        )
                        lookup.setdefault(key, []).append(item.declaration.signature)
                    definitions[path] = lookup
            except (OSError, RuntimeError, ValueError):
                continue
            qualified = cls._symbol_key(str(row.get("qualified_name") or row.get("name") or ""))
            matches = definitions[path].get((start, end, qualified, name), [])
            if len(matches) == 1:
                resolved[-1] = dict(row, signature=matches[0])
        return tuple(resolved)

    @classmethod
    def _read_source_definitions(cls, path: Path) -> tuple[SourceDefinition, ...]:
        if not path.is_file() or path.stat().st_size > cls.MAX_HEADER_BYTES:
            return ()
        source = path.read_bytes()
        tree = Parser(Language(tree_sitter_cpp.language())).parse(source)
        definitions = []
        for node in cls._walk(tree.root_node):
            if node.type != "function_declarator" or cls._is_function_pointer(node):
                continue
            container = cls._declaration_container(node)
            # Exact graph file/span/name plus a valid declarator establish the
            # signature. Unsupported body macros do not change parameter types.
            if container is None or container.type != "function_definition" or node.has_error:
                continue
            name = cls._declarator_name(source, node)
            if not name:
                continue
            # An out-of-line `Encoder::configure` inside `namespace media` is still
            # `media::Encoder::configure`; enclosing scopes always apply.
            qualified = cls._qualify(source, container, name)
            definitions.append(
                SourceDefinition(
                    HeaderDeclaration(name.rsplit("::", 1)[-1], qualified, cls._text(source, node)),
                    container.start_point.row + 1,
                    container.end_point.row + 1,
                )
            )
        return tuple(definitions)

    @classmethod
    def _ground_declaration(
        cls,
        declaration: HeaderDeclaration,
        by_qualified: dict[str, list[Mapping[str, object]]],
        by_name: dict[str, list[Mapping[str, object]]],
        signature_keys: dict[tuple[str, str], SignatureKey | None],
    ) -> tuple[str, ...]:
        candidates = by_qualified.get(cls._symbol_key(declaration.qualified_name), [])
        if not candidates:
            candidates = by_name.get(cls._symbol_key(declaration.name), [])
            qualified_groups = {
                cls._symbol_key(str(row.get("qualified_name") or row.get("name") or ""))
                for row in candidates
            }
            if len(qualified_groups) > 1:
                return ()
        candidates = cls._disambiguate_overloads(declaration, candidates, signature_keys)
        return tuple(str(row["id"]) for row in candidates)

    @classmethod
    def _disambiguate_overloads(
        cls,
        declaration: HeaderDeclaration,
        candidates: list[Mapping[str, object]],
        signature_keys: dict[tuple[str, str], SignatureKey | None],
    ) -> list[Mapping[str, object]]:
        def key(signature: str, qualified_name: str) -> SignatureKey | None:
            cache_key = (signature, qualified_name)
            if cache_key not in signature_keys:
                signature_keys[cache_key] = cls._signature_key(signature, qualified_name)
            return signature_keys[cache_key]

        declaration_key = key(
            declaration.signature,
            declaration.qualified_name,
        )
        if declaration_key is None:
            return []
        matches = [
            row
            for row in candidates
            if key(
                str(row.get("signature") or ""),
                str(row.get("qualified_name") or row.get("name") or ""),
            )
            == declaration_key
        ]
        return matches if len(matches) == 1 else []

    @classmethod
    def _signature_key(
        cls,
        signature: str,
        qualified_name: str,
    ) -> tuple[str, tuple[str, ...], tuple[str, ...]] | None:
        value = signature.strip()
        if not value:
            return None
        source = value.encode("utf-8")
        tree = Parser(Language(tree_sitter_cpp.language())).parse(source + b";")
        declarator = next(
            (node for node in cls._walk(tree.root_node) if node.type == "function_declarator"),
            None,
        )
        if declarator is None:
            # A header supplies a declarator without its return type. Add one
            # only for parsing; return types do not distinguish overloads.
            source = b"void " + source
            tree = Parser(Language(tree_sitter_cpp.language())).parse(source + b";")
            declarator = next(
                (node for node in cls._walk(tree.root_node) if node.type == "function_declarator"),
                None,
            )
        if declarator is None or declarator.has_error:
            return None
        parameters = declarator.child_by_field_name("parameters")
        if parameters is None:
            return None
        parameter_keys = tuple(
            cls._parameter_key(source, node)
            for node in parameters.named_children
            if node.type
            in {
                "parameter_declaration",
                "optional_parameter_declaration",
                "variadic_parameter",
                "variadic_parameter_declaration",
            }
        )
        if parameter_keys == ("void",):
            parameter_keys = ()
        qualifiers = tuple(
            cls._compact_cpp(cls._text(source, node))
            for node in declarator.named_children
            if node.start_byte >= parameters.end_byte
            and node.type in {"type_qualifier", "ref_qualifier"}
        )
        return cls._symbol_key(qualified_name), parameter_keys, qualifiers

    @classmethod
    def _parameter_key(cls, source: bytes, parameter: Node) -> str:
        end_byte = parameter.end_byte
        default_value = parameter.child_by_field_name("default_value")
        if default_value is not None:
            end_byte = default_value.start_byte
        value = source[parameter.start_byte : end_byte].decode("utf-8", errors="replace")
        declarator = parameter.child_by_field_name("declarator")
        identifier = cls._declarator_identifier(declarator)
        if identifier is not None and identifier.start_byte < end_byte:
            start = identifier.start_byte - parameter.start_byte
            end = identifier.end_byte - parameter.start_byte
            value = value[:start] + value[end:]
        return cls._compact_cpp(value.rstrip(" ="))

    @classmethod
    def _declarator_identifier(cls, node: Node | None) -> Node | None:
        if node is None:
            return None
        if node.type in {"identifier", "field_identifier"}:
            return node
        nested = node.child_by_field_name("declarator")
        if nested is not None:
            return cls._declarator_identifier(nested)
        for child in reversed(node.named_children):
            identifier = cls._declarator_identifier(child)
            if identifier is not None:
                return identifier
        return None

    @staticmethod
    def _walk(node: Node):
        pending = [node]
        while pending:
            current = pending.pop()
            yield current
            pending.extend(reversed(current.named_children))

    @staticmethod
    def _walk_directives(source: bytes, node: Node):
        """Like ``_walk``, skipping subtrees whose text has no ``#`` (no directive)."""
        pending = [node]
        while pending:
            current = pending.pop()
            yield current
            pending.extend(
                child
                for child in reversed(current.named_children)
                if source.find(b"#", child.start_byte, child.end_byte) != -1
            )

    @staticmethod
    def _declaration_container(node: Node) -> Node | None:
        current = node.parent
        while current is not None:
            if current.type in {"parameter_declaration", "type_definition", "alias_declaration"}:
                return None
            if current.type in {"declaration", "field_declaration", "function_definition"}:
                return current
            current = current.parent
        return None

    @staticmethod
    def _is_function_pointer(node: Node) -> bool:
        declarator = node.child_by_field_name("declarator")
        return declarator is not None and declarator.type == "parenthesized_declarator"

    @classmethod
    def _declarator_name(cls, source: bytes, node: Node) -> str:
        current = node.child_by_field_name("declarator")
        while current is not None:
            if current.type in {
                "identifier",
                "field_identifier",
                "operator_name",
                "destructor_name",
                "qualified_identifier",
            }:
                return cls._text(source, current).strip()
            next_node = current.child_by_field_name("declarator")
            if next_node is None:
                named = [
                    child
                    for child in current.named_children
                    if child.type
                    in {
                        "identifier",
                        "field_identifier",
                        "operator_name",
                        "destructor_name",
                        "qualified_identifier",
                    }
                ]
                return cls._text(source, named[-1]).strip() if named else ""
            current = next_node
        return ""

    @classmethod
    def _qualify(cls, source: bytes, container: Node, name: str) -> str:
        scopes: list[str] = []
        current = container.parent
        while current is not None:
            if current.type in {
                "namespace_definition",
                "class_specifier",
                "struct_specifier",
                "union_specifier",
            }:
                scope = current.child_by_field_name("name")
                if scope is not None:
                    value = cls._text(source, scope).strip()
                    if value:
                        scopes.append(value)
            current = current.parent
        return "::".join((*reversed(scopes), name)) if scopes else name

    @classmethod
    def _is_public_declaration(cls, source: bytes, container: Node) -> bool:
        class_node = cls._nearest_class(container)
        if class_node is None:
            prefix = cls._text(source, container).lstrip()
            return not re.match(r"static\b", prefix)
        body = class_node.child_by_field_name("body")
        if body is None:
            return False
        access = (
            "public" if class_node.type in {"struct_specifier", "union_specifier"} else "private"
        )
        for child in body.named_children:
            if child.start_byte >= container.start_byte:
                break
            if child.type == "access_specifier":
                access = cls._text(source, child).strip().rstrip(":")
        return access == "public"

    @staticmethod
    def _nearest_class(node: Node) -> Node | None:
        current = node.parent
        while current is not None:
            if current.type in {"class_specifier", "struct_specifier", "union_specifier"}:
                return current
            current = current.parent
        return None

    @staticmethod
    def _text(source: bytes, node: Node) -> str:
        return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")

    @staticmethod
    def _normalize_path(value: str) -> str:
        normalized = value.replace("\\", "/").strip("/")
        return "" if normalized == "." else normalized

    @classmethod
    def _normalize_paths(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(cls._normalize_path(value) for value in values))

    @classmethod
    def _is_within_any(cls, path: str, parents: tuple[str, ...]) -> bool:
        normalized = cls._normalize_path(path)
        return any(
            not parent or normalized == parent or normalized.startswith(f"{parent}/")
            for parent in parents
        )

    @staticmethod
    def _symbol_key(value: str) -> str:
        return re.sub(r"\s+", "", value).replace(".", "::")

    @staticmethod
    def _compact_cpp(value: str) -> str:
        without_comments = re.sub(r"/\*.*?\*/|//[^\r\n]*", "", value, flags=re.DOTALL)
        return re.sub(r"\s+", "", without_comments)
