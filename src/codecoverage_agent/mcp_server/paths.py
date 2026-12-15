# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Where MCP data lives, which project a call is about, and keeping Git clean."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

from ..errors import PathValidationError

# Lines in info/exclude that already keep CodeGraph's index directory out of Git
# at any depth; an anchored "/.codegraph" would miss a project in a subdirectory.
_EXCLUDE_PATTERNS = {".codegraph", ".codegraph/", "**/.codegraph", "**/.codegraph/"}


def user_data_dir() -> Path:
    """The per-user data directory used when none is configured."""
    if os.name == "nt":
        base = os.getenv("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "CodeCoverageAgent"
    base = os.getenv("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "codecoverage-agent"


@dataclass(frozen=True)
class ProjectRoot:
    path: Path
    # "argument", "client-root" or "working-directory": how the root was chosen.
    source: str


def path_from_uri(uri: str) -> Path | None:
    """The local path of a ``file://`` root URI; None for any other scheme."""
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    if parsed.netloc and parsed.netloc != "localhost":
        # A UNC share such as file://server/share/project.
        return Path(url2pathname(f"//{parsed.netloc}{parsed.path}"))
    return Path(url2pathname(parsed.path))


def resolve_project_root(
    project_root: str | None, client_roots: Sequence[Path] | None, cwd: Path
) -> ProjectRoot:
    """Choose the project directory for a call.

    An explicit ``project_root`` wins; a relative one is taken against the single
    client root (or ``cwd`` when the client has none) and it must lie inside a
    client root when the client declares any. Without one, the client's single
    root is used, and only a client without roots falls back to ``cwd``. A home
    directory or a filesystem root is never accepted: indexing it would scan far
    more than one project.

    Client roots that are not directories here are ignored. When none is, the
    client runs on another machine (the server was started through ``ssh``, for
    example): its roots say nothing about this one, so ``project_root`` must be
    an absolute path on this machine.
    """
    declared = [root.expanduser().resolve() for root in client_roots or ()]
    roots = [root for root in declared if root.is_dir()]
    if declared and not roots:
        resolved = _root_for_remote_client(project_root, declared)
    elif project_root:
        candidate = Path(project_root).expanduser()
        if not candidate.is_absolute():
            if len(roots) > 1:
                raise PathValidationError(
                    "project_root is relative but the client has several roots; "
                    "pass an absolute path: " + ", ".join(str(root) for root in roots)
                )
            candidate = (roots[0] if roots else cwd) / candidate
        resolved = ProjectRoot(candidate.resolve(), "argument")
        if roots and not any(_is_within(resolved.path, root) for root in roots):
            raise PathValidationError(
                f"project_root {resolved.path} is outside the client's roots: "
                + ", ".join(str(root) for root in roots)
            )
    elif len(roots) == 1:
        resolved = ProjectRoot(roots[0], "client-root")
    elif roots:
        raise PathValidationError(
            "The client has several roots; pass project_root to choose one: "
            + ", ".join(str(root) for root in roots)
        )
    else:
        resolved = ProjectRoot(cwd.resolve(), "working-directory")
    _refuse_broad_root(resolved)
    if not resolved.path.is_dir():
        raise PathValidationError(f"Project root is not a directory: {resolved.path}")
    return resolved


def _root_for_remote_client(project_root: str | None, declared: Sequence[Path]) -> ProjectRoot:
    workspace = ", ".join(str(root) for root in declared)
    if not project_root:
        raise PathValidationError(
            f"The client's workspace ({workspace}) is not on this machine; pass "
            "project_root as an absolute path on this machine"
        )
    candidate = Path(project_root).expanduser()
    if not candidate.is_absolute():
        raise PathValidationError(
            f"project_root must be an absolute path on this machine: the client's "
            f"workspace ({workspace}) is not on it"
        )
    return ProjectRoot(candidate.resolve(), "argument")


def _refuse_broad_root(root: ProjectRoot) -> None:
    path = root.path
    broad = path == Path(path.anchor) or path == Path.home().resolve()
    if broad:
        hint = (
            "the MCP server was started there and the client sent no roots; "
            "pass project_root or start the server in the project directory"
            if root.source == "working-directory"
            else "choose the project directory itself"
        )
        raise PathValidationError(f"Refusing to analyze {path}: {hint}")


def _is_within(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def project_identity(root: Path) -> tuple[str, str]:
    """A stable Project id and display name for a project directory."""
    digest = hashlib.sha256(os.path.normcase(str(root)).encode("utf-8")).hexdigest()
    return f"project-{digest[:12]}", root.name or str(root)


def exclude_codegraph(root: Path) -> dict[str, Any]:
    """Keep CodeGraph's ``.codegraph/`` index out of ``git status``.

    Writes the repository-local ``info/exclude``, which is never committed, so the
    caller's tracked files stay untouched. Reports what happened instead of
    failing: the index works either way.
    """
    git_dir = _git_dir(root)
    if git_dir is None:
        return {"status": "not-a-git-repo"}
    exclude = git_dir / "info" / "exclude"
    try:
        text = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
        if any(line.strip() in _EXCLUDE_PATTERNS for line in text.splitlines()):
            return {"status": "present", "path": str(exclude)}
        exclude.parent.mkdir(parents=True, exist_ok=True)
        separator = "" if not text or text.endswith("\n") else "\n"
        with exclude.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(f"{separator}# CodeCoverageAgent: CodeGraph index\n.codegraph/\n")
        return {"status": "added", "path": str(exclude)}
    except OSError as error:
        return {"status": "failed", "path": str(exclude), "detail": str(error)}


def _git_dir(root: Path) -> Path | None:
    for directory in (root, *root.parents):
        marker = directory / ".git"
        if marker.is_dir():
            git_dir = marker
        elif marker.is_file():
            # A worktree or submodule: ``.git`` names the real directory.
            text = marker.read_text(encoding="utf-8", errors="replace").strip()
            if not text.startswith("gitdir:"):
                return None
            git_dir = (directory / text.removeprefix("gitdir:").strip()).resolve()
        else:
            continue
        # Linked worktrees read info/exclude from the common directory.
        common = git_dir / "commondir"
        if common.is_file():
            git_dir = (git_dir / common.read_text(encoding="utf-8").strip()).resolve()
        return git_dir
    return None
