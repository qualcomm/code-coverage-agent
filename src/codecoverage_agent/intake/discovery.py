# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Resolve user-facing source locations into a concrete analysis draft."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..errors import PathValidationError
from .header_catalog import parse_header_references
from .models import PathConfig, SessionIntent


@dataclass(frozen=True)
class GuidedIntakeSpec:
    project_id: str
    project_name: str
    build_root: str
    project_path: str
    test_path: str
    path_config: PathConfig
    target_text: str
    intent: SessionIntent | None


@dataclass(frozen=True)
class WorkspaceDirectory:
    name: str
    path: str


@dataclass(frozen=True)
class WorkspaceListing:
    workspace_root: str
    build_root: str | None
    path: str
    parent: str | None
    directories: tuple[WorkspaceDirectory, ...]


class IntakeDiscovery:
    """Resolve and browse source locations below one configured Workspace Root.

    Callers use only relative paths. This module owns the mapping from the
    user-facing Workspace/Build/Project/Test hierarchy to absolute paths used
    by indexing and analysis.
    """

    def __init__(
        self,
        workspace_root: str | Path = ".",
        *,
        workspace_label: str | None = None,
    ) -> None:
        root = Path(workspace_root).expanduser().resolve()
        if not root.is_dir():
            raise PathValidationError(f"Configured Workspace Root is not a directory: {root}")
        if not os.access(root, os.R_OK | os.W_OK | os.X_OK):
            raise PathValidationError(
                f"Configured Workspace Root is not readable and writable: {root}"
            )
        self.workspace_root = root
        self.workspace_label = workspace_label.strip() if workspace_label else str(root)

    def discover(
        self,
        build_root: str,
        project_path: str,
        test_path: str,
        target_api: str,
    ) -> GuidedIntakeSpec:
        requested_build = self._relative_path(build_root, "Build Root", "Workspace Root")
        resolved_build = self._resolve_within(
            self.workspace_root,
            requested_build,
            "Build Root",
            require_directory=True,
        )
        if not resolved_build.is_dir():
            raise PathValidationError(
                f"Build Root does not exist in the configured Workspace Root: {requested_build}"
            )
        if not os.access(resolved_build, os.R_OK | os.W_OK | os.X_OK):
            raise PathValidationError(f"Build Root is not readable and writable: {requested_build}")

        requested_project = self._relative_path(project_path, "Project Path", "Build Root")
        resolved_project = self._resolve_within(
            resolved_build,
            requested_project,
            "Project Path",
            require_directory=True,
        )
        if not resolved_project.is_dir():
            raise PathValidationError(
                f"Project Path does not exist in Build Root: {requested_project}"
            )
        if not os.access(resolved_project, os.R_OK | os.X_OK):
            raise PathValidationError(f"Project Path is not readable: {requested_project}")

        requested_test = self._relative_path(test_path, "Test Path", "Build Root")
        resolved_test = self._resolve_within(
            resolved_build,
            requested_test,
            "Test Path",
            require_directory=True,
        )
        if not resolved_test.is_dir():
            raise PathValidationError(f"Test Path does not exist in Build Root: {requested_test}")
        if not os.access(resolved_test, os.R_OK | os.X_OK):
            raise PathValidationError(f"Test Path is not readable: {requested_test}")

        canonical_build = self._relative_to(resolved_build, self.workspace_root)
        canonical_project = self._relative_to(resolved_project, resolved_build)
        canonical_test = self._relative_to(resolved_test, resolved_build)

        target_text = target_api.strip()
        if not target_text:
            raise ValueError("Target API is required")
        identity = hashlib.sha256(canonical_project.casefold().encode("utf-8")).hexdigest()[:10]
        project_name = resolved_project.name or resolved_build.name
        slug = re.sub(r"[^a-z0-9]+", "-", project_name.casefold()).strip("-") or "project"
        return GuidedIntakeSpec(
            project_id=f"project-{slug}-{identity}",
            project_name=project_name,
            build_root=canonical_build,
            project_path=canonical_project,
            test_path=canonical_test,
            path_config=PathConfig(
                project_root=str(resolved_build),
                product_paths=(canonical_project,),
                test_paths=(canonical_test,),
            ),
            target_text=target_text,
            intent=self.infer_intent(target_text),
        )

    def list_directories(
        self,
        relative_path: str = ".",
        *,
        build_root: str | None = None,
    ) -> WorkspaceListing:
        """List one directory level in the Workspace Root or a selected Build Root."""

        base = self.workspace_root
        canonical_build = None
        scope_name = "Workspace Root"
        if build_root is not None:
            requested_build = self._relative_path(build_root, "Build Root", "Workspace Root")
            base = self._resolve_within(
                self.workspace_root,
                requested_build,
                "Build Root",
                require_directory=True,
            )
            if not base.is_dir():
                raise PathValidationError(
                    f"Build Root does not exist in the configured Workspace Root: {requested_build}"
                )
            canonical_build = self._relative_to(base, self.workspace_root)
            scope_name = "Build Root"

        requested = self._relative_path(relative_path or ".", "Directory", scope_name)
        current = self._resolve_within(
            base,
            requested,
            "Directory",
            require_directory=True,
        )
        if not current.is_dir():
            raise PathValidationError(f"Directory does not exist in {scope_name}: {requested}")
        if not os.access(current, os.R_OK | os.X_OK):
            raise PathValidationError(f"Directory is not readable in {scope_name}: {requested}")
        current_path = self._relative_to(current, base)
        directories: list[WorkspaceDirectory] = []
        try:
            children = sorted(current.iterdir(), key=lambda item: item.name.casefold())
        except OSError as error:
            raise PathValidationError(
                f"Directory cannot be listed in {scope_name}: {requested}"
            ) from error
        for child in children:
            if child.name.startswith("."):
                continue
            try:
                resolved = child.resolve()
                resolved.relative_to(base)
            except (OSError, RuntimeError, ValueError):
                continue
            if not resolved.is_dir() or not os.access(resolved, os.R_OK | os.X_OK):
                continue
            directories.append(
                WorkspaceDirectory(
                    name=child.name,
                    path=self._relative_to(resolved, base),
                )
            )
        parent = None
        if current != base:
            parent = self._relative_to(current.parent, base)
        return WorkspaceListing(
            workspace_root=self.workspace_label,
            build_root=canonical_build,
            path=current_path,
            parent=parent,
            directories=tuple(directories),
        )

    @staticmethod
    def _relative_path(value: str, label: str, scope: str) -> str:
        text = value.strip().replace("\\", "/")
        if not text:
            raise PathValidationError(f"{label} is required")
        if text.startswith("/") or re.match(r"^[A-Za-z]:/", text):
            raise PathValidationError(f"{label} must be relative to {scope}")
        parts = []
        for part in PurePosixPath(text).parts:
            if part in {"", "."}:
                continue
            if part == "..":
                raise PathValidationError(f"{label} must stay inside {scope}")
            parts.append(part)
        return "/".join(parts) or "."

    @staticmethod
    def _resolve_within(
        base: Path,
        relative_path: str,
        label: str,
        *,
        require_directory: bool = False,
    ) -> Path:
        parts = () if relative_path == "." else PurePosixPath(relative_path).parts
        try:
            candidate = base.joinpath(*parts).resolve()
        except (OSError, RuntimeError) as error:
            raise PathValidationError(f"{label} cannot be resolved: {relative_path}") from error
        try:
            candidate.relative_to(base)
        except ValueError as error:
            raise PathValidationError(f"{label} must stay inside its configured root") from error
        if require_directory and candidate.exists() and not candidate.is_dir():
            raise PathValidationError(f"{label} is not a directory: {relative_path}")
        return candidate

    @staticmethod
    def _relative_to(path: Path, base: Path) -> str:
        relative = path.relative_to(base).as_posix()
        return relative or "."

    @staticmethod
    def infer_intent(target_text: str) -> SessionIntent | None:
        cleaned = target_text.strip()
        headers = parse_header_references(cleaned)
        if headers:
            return SessionIntent(headers=headers)
        return None
