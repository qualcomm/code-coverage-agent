# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from codecoverage_agent.errors import PathValidationError
from codecoverage_agent.intake import IntakeDiscovery


class IntakeDiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temporary.name) / "workspace"
        self.build_root = self.workspace_root / "release-2026-09"
        self.project_root = self.build_root / "samples" / "ClientSDK"
        self.test_root = self.project_root / "tests"
        (self.project_root / "include").mkdir(parents=True)
        self.test_root.mkdir(parents=True)
        (self.project_root / "client.cpp").write_text("int api();\n", encoding="utf-8")
        (self.project_root / "include" / "client.h").write_text("int api();\n", encoding="utf-8")
        (self.test_root / "client_test.cpp").write_text("int test();\n", encoding="utf-8")
        self.discovery = IntakeDiscovery(
            self.workspace_root,
            workspace_label="/srv/projects",
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_resolves_paths_using_the_workspace_build_project_test_hierarchy(self) -> None:
        spec = self.discovery.discover(
            "release-2026-09",
            "samples/ClientSDK",
            "samples/ClientSDK/tests",
            "include/client.h",
        )

        self.assertEqual("release-2026-09", spec.build_root)
        self.assertEqual("samples/ClientSDK", spec.project_path)
        self.assertEqual(
            "samples/ClientSDK/tests",
            spec.test_path,
        )
        self.assertEqual(str(self.build_root.resolve()), spec.path_config.project_root)
        self.assertEqual(("samples/ClientSDK",), spec.path_config.product_paths)
        self.assertEqual(
            ("samples/ClientSDK/tests",),
            spec.path_config.test_paths,
        )
        self.assertEqual(("include/client.h",), spec.intent.headers)

    def test_explicit_header_lines_become_a_header_scope(self) -> None:
        spec = self.discovery.discover(
            "release-2026-09",
            "samples/ClientSDK",
            "samples/ClientSDK/tests",
            "include/client.h\ninclude/client.hpp",
        )

        self.assertEqual(("include/client.h", "include/client.hpp"), spec.intent.headers)

    def test_api_names_and_descriptions_are_left_for_clarification(self) -> None:
        for target in ("Client.open\nClient.close", "networking public APIs"):
            with self.subTest(target=target):
                spec = self.discovery.discover(
                    "release-2026-09",
                    "samples/ClientSDK",
                    "samples/ClientSDK/tests",
                    target,
                )
                self.assertIsNone(spec.intent)

    def test_lists_workspace_and_build_directories_without_exposing_real_mount_path(self) -> None:
        workspace = self.discovery.list_directories()
        build = self.discovery.list_directories("samples", build_root="release-2026-09")

        self.assertEqual("/srv/projects", workspace.workspace_root)
        self.assertIsNone(workspace.build_root)
        self.assertEqual(["release-2026-09"], [item.path for item in workspace.directories])
        self.assertEqual("release-2026-09", build.build_root)
        self.assertEqual("samples", build.path)
        self.assertEqual(".", build.parent)
        self.assertEqual(["samples/ClientSDK"], [item.path for item in build.directories])

    def test_rejects_absolute_and_escaping_build_roots(self) -> None:
        with self.assertRaisesRegex(
            PathValidationError,
            "Build Root must be relative to Workspace Root",
        ):
            self.discovery.discover(
                str(self.build_root),
                "samples/ClientSDK",
                "samples/ClientSDK/tests",
                "ExampleApi_",
            )

        with self.assertRaisesRegex(
            PathValidationError,
            "Build Root must stay inside Workspace Root",
        ):
            self.discovery.discover(
                "../release-2026-09",
                "samples/ClientSDK",
                "samples/ClientSDK/tests",
                "ExampleApi_",
            )

    def test_rejects_absolute_and_escaping_project_and_test_paths(self) -> None:
        with self.assertRaisesRegex(
            PathValidationError,
            "Project Path must be relative to Build Root",
        ):
            self.discovery.discover(
                "release-2026-09",
                str(self.project_root),
                "samples/ClientSDK/tests",
                "ExampleApi_",
            )

        with self.assertRaisesRegex(
            PathValidationError,
            "Test Path must stay inside Build Root",
        ):
            self.discovery.discover(
                "release-2026-09",
                "samples/ClientSDK",
                "../other-tests",
                "ExampleApi_",
            )

    def test_rejects_symlinks_that_escape_their_selected_scope(self) -> None:
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        build_link = self.workspace_root / "outside-link"
        project_link = self.build_root / "project-link"
        try:
            os.symlink(outside, build_link, target_is_directory=True)
            os.symlink(outside, project_link, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"directory symlinks are unavailable: {error}")

        with self.assertRaisesRegex(
            PathValidationError,
            "Build Root must stay inside its configured root",
        ):
            self.discovery.discover("outside-link", ".", ".", "ExampleApi_")

        with self.assertRaisesRegex(
            PathValidationError,
            "Project Path must stay inside its configured root",
        ):
            self.discovery.discover(
                "release-2026-09",
                "project-link",
                "samples/ClientSDK/tests",
                "ExampleApi_",
            )

        workspace = self.discovery.list_directories()
        build = self.discovery.list_directories(build_root="release-2026-09")
        self.assertNotIn("outside-link", [item.name for item in workspace.directories])
        self.assertNotIn("project-link", [item.name for item in build.directories])


if __name__ == "__main__":
    unittest.main()
