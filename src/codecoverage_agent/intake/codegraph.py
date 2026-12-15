# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""CodeGraph indexing adapter and read-only repository catalog extraction."""

from __future__ import annotations

import re
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable, Protocol

from ..artifacts import sha256_file
from ..codegraph import read_node_rows
from ..errors import CodeGraphIndexError
from ..serialization import utc_now
from ..snapshots import source_manifest
from .header_catalog import HeaderCatalogBuilder
from .models import DomainCandidate, IndexResult, RepositoryDomainCatalog
from .test_evidence import attach_test_calls

# The CodeGraph release whose graph schema and C/C++ extraction this release is
# validated against. Installers ship exactly this build.
CODEGRAPH_VERSION = "1.6.2"
_VERSION_PATTERN = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?")
# CodeGraph (Node) always writes UTF-8; the locale code page (cp1252 on Windows)
# would crash the reader thread on its progress symbols and lose error output.
_TEXT_OUTPUT = {"encoding": "utf-8", "errors": "replace"}


def installed_codegraph_home() -> Path | None:
    """The CodeGraph bundle an installer unpacked into this Python environment."""
    home = Path(sys.prefix) / f"codegraph-{CODEGRAPH_VERSION}"
    return home if home.is_dir() else None


class CodeGraphIndexer(Protocol):
    def index(
        self, project_root: Path, *, progress: Callable[[str], None] | None = None
    ) -> IndexResult:
        """Index project_root and return the immutable facts needed by Intake."""


class SubprocessCodeGraphIndexer:
    """Runs the local CodeGraph CLI without introducing a remote graph service.

    ``home`` selects an official CodeGraph bundle directory (``node``, ``lib/``,
    ``bin/``) and starts its bundled Node directly; otherwise ``executable`` is
    run as a command. Graph shape changes between CodeGraph releases, so only
    ``expected_version`` is accepted.
    """

    def __init__(
        self,
        executable: str = "codegraph",
        timeout_seconds: int = 1800,
        *,
        home: str | Path | None = None,
        expected_version: str = CODEGRAPH_VERSION,
    ):
        self.executable = executable
        self.home = Path(home).expanduser() if home else None
        self.timeout_seconds = timeout_seconds
        self.expected_version = expected_version

    def command(self) -> list[str]:
        """Return the argument prefix that starts CodeGraph."""
        if self.home is None:
            return [self.executable]
        home = self.home.resolve()
        node = next((home / name for name in ("node.exe", "node") if (home / name).is_file()), None)
        script = home / "lib" / "dist" / "bin" / "codegraph.js"
        if node is None or not script.is_file():
            raise CodeGraphIndexError(f"Not a CodeGraph bundle directory: {home}")
        # These are the options of the bundle's own bin/ launchers. Starting Node
        # directly keeps Build Root arguments away from cmd.exe on Windows.
        return [str(node), "--liftoff-only", "--disable-warning=ExperimentalWarning", str(script)]

    def version(self) -> str:
        """Return the installed CodeGraph version, refusing any other than the pinned one."""
        command = self.command()
        try:
            completed = subprocess.run(
                [*command, "version"], capture_output=True, check=False, timeout=60, **_TEXT_OUTPUT
            )
        except FileNotFoundError as error:
            raise CodeGraphIndexError(f"CodeGraph executable not found: {command[0]}") from error
        except subprocess.TimeoutExpired as error:
            raise CodeGraphIndexError("CodeGraph version check exceeded 60 seconds") from error
        output = completed.stdout or completed.stderr or ""
        match = _VERSION_PATTERN.search(output)
        if completed.returncode != 0 or match is None:
            detail = output.strip() or "no output"
            raise CodeGraphIndexError(f"Cannot read the CodeGraph version: {detail}")
        if match.group() != self.expected_version:
            raise CodeGraphIndexError(
                f"CodeGraph {match.group()} is installed; "
                f"this release requires CodeGraph {self.expected_version}"
            )
        return match.group()

    def index(
        self, project_root: Path, *, progress: Callable[[str], None] | None = None
    ) -> IndexResult:
        codegraph_version = self.version()
        sources = source_manifest(project_root, progress=progress)
        db_path = project_root / ".codegraph" / "codegraph.db"
        # CodeGraph v1.x requires `init` to create the first graph. Its `index`
        # command only rebuilds an already initialized project and can otherwise
        # select an initialized parent directory. Select the lifecycle command
        # from the expected output file so the graph is always rooted here.
        lifecycle = ["index"] if db_path.is_file() else ["init"]
        command = self.command()
        try:
            if progress:
                progress("Building CodeGraph")
            with subprocess.Popen(
                [*command, *lifecycle, str(project_root)],
                cwd=project_root,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **_TEXT_OUTPUT,
            ) as process:
                started = time.monotonic()
                try:
                    while True:
                        remaining = self.timeout_seconds - (time.monotonic() - started)
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(process.args, self.timeout_seconds)
                        try:
                            stdout, stderr = process.communicate(timeout=min(5, remaining))
                            break
                        except subprocess.TimeoutExpired:
                            if progress:
                                elapsed = int(time.monotonic() - started)
                                progress(f"Building CodeGraph: process active ({elapsed}s)")
                except BaseException:
                    process.kill()
                    process.communicate()
                    raise
                completed = subprocess.CompletedProcess(
                    process.args, process.returncode, stdout, stderr
                )
        except FileNotFoundError as error:
            raise CodeGraphIndexError(f"CodeGraph executable not found: {command[0]}") from error
        except subprocess.TimeoutExpired as error:
            raise CodeGraphIndexError(
                f"CodeGraph indexing exceeded {self.timeout_seconds} seconds"
            ) from error

        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "unknown error").strip()
            raise CodeGraphIndexError(f"CodeGraph indexing failed: {detail}")

        if not db_path.is_file():
            raise CodeGraphIndexError(f"CodeGraph did not produce the expected database: {db_path}")

        # The fingerprint above is checked once more by IntakeWorkflow.complete_index
        # after the snapshot and catalog are built; that single pass covers this run.
        source_commit = self._git_output(project_root, ["rev-parse", "HEAD"])
        return IndexResult(
            db_path=str(db_path.resolve()),
            db_hash=sha256_file(db_path),
            indexed_at=utc_now(),
            source_commit=source_commit,
            source_files=sources,
            codegraph_version=codegraph_version,
        )

    @staticmethod
    def _git_output(project_root: Path, arguments: list[str]) -> str | None:
        value = SubprocessCodeGraphIndexer._git_bytes(project_root, arguments)
        return value.decode("utf-8", errors="replace").strip() if value else None

    @staticmethod
    def _git_bytes(project_root: Path, arguments: list[str]) -> bytes:
        try:
            completed = subprocess.run(
                ["git", "-C", str(project_root), *arguments],
                capture_output=True,
                check=False,
                timeout=30,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return b""
        return completed.stdout if completed.returncode == 0 else b""


def check_codegraph(indexer: SubprocessCodeGraphIndexer) -> dict[str, Any]:
    """Report whether the configured CodeGraph starts and is the pinned version."""
    result: dict[str, Any] = {"expectedVersion": indexer.expected_version}
    try:
        return {**result, "ok": True, "command": indexer.command(), "version": indexer.version()}
    except CodeGraphIndexError as error:
        return {**result, "ok": False, "reason": str(error)}


class RepositoryCatalogBuilder:
    """Builds non-authoritative domain candidates from authoritative graph facts."""

    def __init__(self, header_catalog: HeaderCatalogBuilder | None = None) -> None:
        self.header_catalog = header_catalog or HeaderCatalogBuilder()

    def build(
        self,
        db_path: str | Path,
        *,
        project_root: str | Path | None = None,
        product_paths: tuple[str, ...] = (),
        excluded_paths: tuple[str, ...] = (),
        source_files: Mapping[str, str] | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> RepositoryDomainCatalog:
        if progress:
            progress("Reading graph symbols")
        rows = read_node_rows(db_path)
        languages = sorted({row.get("language") for row in rows if row.get("language")})
        files = {row.get("file_path") for row in rows if row.get("file_path")}
        prefixes: Counter[str] = Counter()
        directories: Counter[str] = Counter()

        for row in rows:
            name = row.get("name") or row.get("qualified_name") or ""
            prefix = self._symbol_prefix(name)
            if prefix:
                prefixes[prefix] += 1
            file_path = row.get("file_path")
            if file_path:
                parts = Path(file_path).parts
                if parts:
                    directories[parts[0]] += 1

        candidates: list[DomainCandidate] = []
        for prefix, count in prefixes.most_common(12):
            candidates.append(
                DomainCandidate(
                    candidate_id=f"symbol-prefix:{prefix}",
                    label=prefix,
                    source="symbol-prefix",
                    evidence_count=count,
                )
            )
        for directory, count in directories.most_common(8):
            candidates.append(
                DomainCandidate(
                    candidate_id=f"directory:{directory}",
                    label=directory,
                    source="directory",
                    evidence_count=count,
                )
            )

        root = (
            Path(project_root).expanduser().resolve()
            if project_root is not None
            else Path(db_path).expanduser().resolve().parent.parent
        )
        headers = self.header_catalog.build(
            root,
            rows,
            product_paths=product_paths,
            excluded_paths=excluded_paths,
            source_files=source_files,
            progress=progress,
        )
        if progress:
            progress("Tracing test calls to product headers")
        headers = attach_test_calls(db_path, headers, excluded_paths, rows=rows)
        return RepositoryDomainCatalog(
            symbol_count=len(rows),
            exported_symbol_count=sum(bool(row.get("is_exported")) for row in rows),
            file_count=len(files),
            languages=tuple(languages),
            category_candidates=tuple(candidates),
            header_candidates=headers,
            generated_at=utc_now(),
        )

    def resolve_matches(
        self,
        db_path: str | Path,
        headers: tuple[str, ...],
        repository_catalog: Mapping[str, object],
    ) -> tuple[dict[str, object], ...]:
        """Use only the exact nodes resolved from the selected header declarations."""
        selected = self.resolve_headers(repository_catalog, headers)
        ids = {str(node_id) for header in selected for node_id in header.get("api_node_ids", ())}
        rows = {str(row["id"]): row for row in read_node_rows(db_path, ids)}
        if ids - rows.keys():
            raise ValueError("Header catalog does not match its graph snapshot")
        return tuple(
            sorted(
                (rows[node_id] for node_id in ids),
                key=lambda row: (str(row.get("qualified_name") or row.get("name")), str(row["id"])),
            )
        )

    @classmethod
    def resolve_headers(
        cls,
        repository_catalog: Mapping[str, object],
        references: tuple[str, ...],
    ) -> tuple[Mapping[str, object], ...]:
        raw_headers = repository_catalog.get("header_candidates", ())
        headers = tuple(item for item in raw_headers if isinstance(item, Mapping))
        selected: list[Mapping[str, object]] = []
        selected_ids: set[str] = set()
        for reference in references:
            normalized = cls._normalize_header_reference(reference)
            if not normalized:
                continue
            exact = [
                item
                for item in headers
                if cls._normalize_header_reference(str(item.get("path") or item.get("label") or ""))
                == normalized
            ]
            matches = exact
            if not matches:
                matches = [
                    item
                    for item in headers
                    if cls._normalize_header_reference(
                        str(item.get("path") or item.get("label") or "")
                    ).endswith(f"/{normalized}")
                ]
            if not matches and "/" not in normalized:
                matches = [
                    item
                    for item in headers
                    if Path(str(item.get("path") or item.get("label") or "")).name.casefold()
                    == normalized.casefold()
                ]
            if not matches:
                raise ValueError(f"Header was not found in the selected Project Path: {reference}")
            if len(matches) > 1:
                options = ", ".join(
                    sorted(str(item.get("path") or item.get("label") or "") for item in matches)
                )
                raise ValueError(f"Header name is ambiguous; choose one path: {options}")
            candidate = matches[0]
            candidate_id = str(candidate.get("candidate_id") or candidate.get("path") or "")
            if candidate_id not in selected_ids:
                selected_ids.add(candidate_id)
                selected.append(candidate)
        if not selected:
            raise ValueError("Select at least one product header")
        return tuple(selected)

    @staticmethod
    def _normalize_scope_paths(paths: tuple[str, ...]) -> tuple[str, ...]:
        normalized = []
        for path in paths:
            value = path.replace("\\", "/").strip("/")
            normalized.append("" if value == "." else value)
        return tuple(dict.fromkeys(normalized))

    @staticmethod
    def _normalize_header_reference(value: str) -> str:
        normalized = value.strip().strip("`\"'").replace("\\", "/").strip("/")
        while normalized.startswith("./"):
            normalized = normalized[2:]
        return normalized.casefold()

    @staticmethod
    def _symbol_prefix(name: str) -> str | None:
        leaf = name.rsplit("::", 1)[-1].rsplit(".", 1)[-1]
        parts = leaf.split("_")
        if len(parts) >= 3:
            return "_".join(parts[:-1]) + "_"
        if len(parts) == 2 and len(parts[0]) >= 3:
            return parts[0] + "_"
        return None
