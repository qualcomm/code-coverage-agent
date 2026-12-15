# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codecoverage_agent.errors import PathValidationError
from codecoverage_agent.mcp_server.paths import (
    exclude_codegraph,
    path_from_uri,
    project_identity,
    resolve_project_root,
    user_data_dir,
)


class TemporaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name).resolve()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def directory(self, *parts: str) -> Path:
        path = self.base.joinpath(*parts)
        path.mkdir(parents=True, exist_ok=True)
        return path


class ResolveProjectRootTests(TemporaryTests):
    def test_an_explicit_root_wins(self) -> None:
        project = self.directory("project")
        root = resolve_project_root(str(project), None, self.base)
        self.assertEqual((project, "argument"), (root.path, root.source))

    def test_a_relative_root_is_taken_against_the_client_root(self) -> None:
        project = self.directory("workspace", "project")
        root = resolve_project_root("project", [project.parent], self.base)
        self.assertEqual(project, root.path)

    def test_a_relative_root_without_client_roots_uses_the_working_directory(self) -> None:
        project = self.directory("project")
        self.assertEqual(project, resolve_project_root("project", None, self.base).path)

    def test_a_relative_root_with_several_client_roots_is_ambiguous(self) -> None:
        roots = [self.directory("a"), self.directory("b")]
        with self.assertRaisesRegex(PathValidationError, "several roots"):
            resolve_project_root("project", roots, self.base)

    def test_an_explicit_root_must_lie_inside_a_client_root(self) -> None:
        inside = self.directory("workspace", "project")
        outside = self.directory("elsewhere")
        workspace = [inside.parent]
        self.assertEqual(inside, resolve_project_root(str(inside), workspace, self.base).path)
        with self.assertRaisesRegex(PathValidationError, "outside the client's roots"):
            resolve_project_root(str(outside), workspace, self.base)

    def test_the_single_client_root_is_used_without_an_argument(self) -> None:
        project = self.directory("project")
        root = resolve_project_root(None, [project], Path(project.anchor))
        self.assertEqual((project, "client-root"), (root.path, root.source))

    def test_several_client_roots_need_an_argument(self) -> None:
        with self.assertRaisesRegex(PathValidationError, "pass project_root"):
            resolve_project_root(None, [self.directory("a"), self.directory("b")], self.base)

    def test_the_working_directory_is_the_last_resort(self) -> None:
        project = self.directory("project")
        root = resolve_project_root(None, [], project)
        self.assertEqual((project, "working-directory"), (root.path, root.source))

    def test_a_filesystem_root_is_refused(self) -> None:
        anchor = Path(self.base.anchor)
        with self.assertRaisesRegex(PathValidationError, "start the server in the project"):
            resolve_project_root(None, None, anchor)
        with self.assertRaisesRegex(PathValidationError, "choose the project directory"):
            resolve_project_root(str(anchor), None, self.base)

    def test_the_home_directory_is_refused(self) -> None:
        home = self.directory("home")
        with patch.object(Path, "home", return_value=home):
            with self.assertRaisesRegex(PathValidationError, "Refusing to analyze"):
                resolve_project_root(None, [home], self.base)
            self.directory("home", "project")
            self.assertEqual(
                home / "project", resolve_project_root("project", [home], self.base).path
            )

    def test_client_roots_missing_here_are_ignored(self) -> None:
        project = self.directory("project")
        missing = self.base / "elsewhere"
        root = resolve_project_root(None, [missing, project], self.base)
        self.assertEqual((project, "client-root"), (root.path, root.source))

    def test_a_client_on_another_machine_needs_an_absolute_root_here(self) -> None:
        # Over ssh the client's workspace is a path on the client's machine.
        remote = [self.base / "client-machine" / "project"]
        project = self.directory("project")
        root = resolve_project_root(str(project), remote, self.base)
        self.assertEqual((project, "argument"), (root.path, root.source))
        with self.assertRaisesRegex(PathValidationError, "not on this machine"):
            resolve_project_root(None, remote, project)
        with self.assertRaisesRegex(PathValidationError, "absolute path on this machine"):
            resolve_project_root("project", remote, self.base)
        with self.assertRaisesRegex(PathValidationError, "Refusing to analyze"):
            resolve_project_root(str(Path(self.base.anchor)), remote, self.base)

    def test_a_missing_directory_is_refused(self) -> None:
        with self.assertRaisesRegex(PathValidationError, "not a directory"):
            resolve_project_root(str(self.base / "missing"), None, self.base)


class PathFromUriTests(TemporaryTests):
    def test_a_file_uri_round_trips(self) -> None:
        project = self.directory("my project")
        self.assertEqual(project, path_from_uri(project.as_uri()))

    def test_a_localhost_uri_is_local(self) -> None:
        project = self.directory("project")
        uri = project.as_uri().replace("file://", "file://localhost", 1)
        self.assertEqual(project, path_from_uri(uri))

    def test_a_unc_share_keeps_its_server(self) -> None:
        path = path_from_uri("file://server/share/project")
        self.assertEqual("//server/share/project", str(path).replace("\\", "/"))

    def test_other_schemes_are_not_paths(self) -> None:
        self.assertIsNone(path_from_uri("https://example.com/project"))
        self.assertIsNone(path_from_uri("untitled:Untitled-1"))


class ExcludeCodeGraphTests(TemporaryTests):
    def test_the_index_directory_is_added_once(self) -> None:
        project = self.directory("project")
        self.directory("project", ".git")
        added = exclude_codegraph(project)
        self.assertEqual("added", added["status"])
        exclude = project / ".git" / "info" / "exclude"
        self.assertEqual(str(exclude), added["path"])
        self.assertIn(".codegraph/\n", exclude.read_text(encoding="utf-8"))

        self.assertEqual("present", exclude_codegraph(project)["status"])
        self.assertEqual(1, exclude.read_text(encoding="utf-8").count(".codegraph/"))

    def test_existing_rules_are_kept(self) -> None:
        project = self.directory("project")
        info = self.directory("project", ".git", "info")
        (info / "exclude").write_bytes(b"*.log")
        self.assertEqual("added", exclude_codegraph(project)["status"])
        lines = (info / "exclude").read_text(encoding="utf-8").splitlines()
        self.assertEqual("*.log", lines[0])
        self.assertEqual(".codegraph/", lines[-1])

    def test_an_existing_equivalent_rule_counts(self) -> None:
        project = self.directory("project")
        info = self.directory("project", ".git", "info")
        (info / "exclude").write_text("**/.codegraph\n", encoding="utf-8")
        self.assertEqual("present", exclude_codegraph(project)["status"])

    def test_a_subdirectory_project_uses_the_enclosing_repository(self) -> None:
        self.directory("repo", ".git")
        project = self.directory("repo", "packages", "lib")
        result = exclude_codegraph(project)
        self.assertEqual(str(self.base / "repo" / ".git" / "info" / "exclude"), result["path"])

    def test_a_linked_worktree_writes_the_common_exclude(self) -> None:
        worktree_git = self.directory("main", ".git", "worktrees", "feature")
        (worktree_git / "commondir").write_text("../..\n", encoding="utf-8")
        worktree = self.directory("feature")
        (worktree / ".git").write_text(f"gitdir: {worktree_git}\n", encoding="utf-8")
        result = exclude_codegraph(worktree)
        self.assertEqual("added", result["status"])
        self.assertEqual(str(self.base / "main" / ".git" / "info" / "exclude"), result["path"])

    def test_a_relative_gitdir_is_taken_against_its_directory(self) -> None:
        self.directory("modules", "lib")
        project = self.directory("lib")
        (project / ".git").write_text("gitdir: ../modules/lib\n", encoding="utf-8")
        result = exclude_codegraph(project)
        self.assertEqual(str(self.base / "modules" / "lib" / "info" / "exclude"), result["path"])

    def test_a_directory_outside_git_is_left_alone(self) -> None:
        project = self.directory("project")
        with patch("codecoverage_agent.mcp_server.paths._git_dir", return_value=None):
            self.assertEqual({"status": "not-a-git-repo"}, exclude_codegraph(project))
        self.assertFalse((project / ".git").exists())

    def test_an_unwritable_exclude_is_reported_not_raised(self) -> None:
        project = self.directory("project")
        # A directory where the exclude file should be makes the write fail.
        self.directory("project", ".git", "info", "exclude")
        result = exclude_codegraph(project)
        self.assertEqual("failed", result["status"])
        self.assertIn("detail", result)


class IdentityAndDataDirTests(TemporaryTests):
    def test_the_project_id_is_stable_per_directory(self) -> None:
        a, name = project_identity(self.base / "a")
        self.assertEqual("a", name)
        self.assertEqual(a, project_identity(self.base / "a")[0])
        self.assertNotEqual(a, project_identity(self.base / "b")[0])
        self.assertRegex(a, r"^project-[0-9a-f]{12}$")

    def test_the_user_data_dir_follows_the_platform_convention(self) -> None:
        if os.name == "nt":
            with patch.dict(os.environ, {"LOCALAPPDATA": str(self.base)}):
                self.assertEqual(self.base / "CodeCoverageAgent", user_data_dir())
        else:
            with patch.dict(os.environ, {"XDG_DATA_HOME": str(self.base)}):
                self.assertEqual(self.base / "codecoverage-agent", user_data_dir())


if __name__ == "__main__":
    unittest.main()
