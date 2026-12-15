# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

from codecoverage_agent.errors import CodeGraphIndexError
from codecoverage_agent.intake.codegraph import (
    CODEGRAPH_VERSION,
    RepositoryCatalogBuilder,
    SubprocessCodeGraphIndexer,
)
from codecoverage_agent.intake.header_catalog import HeaderCatalogBuilder
from codecoverage_agent.serialization import jsonable
from tests.support import FakeCodeGraphIndexer


class SubprocessCodeGraphIndexerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.project_root = Path(self.temporary.name) / "project"
        self.project_root.mkdir()
        self.indexer = SubprocessCodeGraphIndexer("codegraph-test")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_first_index_uses_codegraph_init_for_the_exact_project_root(self) -> None:
        with self._run_successfully() as run:
            result = self.indexer.index(self.project_root)

        self.assertEqual(
            ["codegraph-test", "init", str(self.project_root)],
            run.call_args.args[0],
        )
        self.assertEqual(self.project_root, run.call_args.kwargs["cwd"])
        self.assertEqual(CODEGRAPH_VERSION, result.codegraph_version)

    def test_version_accepts_only_the_pinned_release(self) -> None:
        with self._version_output("codegraph v1.6.2\n") as run:
            self.assertEqual("1.6.2", self.indexer.version())
        self.assertEqual(["codegraph-test", "version"], run.call_args.args[0])

        with self._version_output("1.6.0\n"):
            with self.assertRaisesRegex(CodeGraphIndexError, "1.6.0 is installed.*1.6.2"):
                self.indexer.version()

        with self._version_output("", returncode=1, stderr="unknown command"):
            with self.assertRaisesRegex(CodeGraphIndexError, "unknown command"):
                self.indexer.version()

    def test_unsupported_version_stops_before_indexing(self) -> None:
        with (
            self._version_output("1.5.9\n"),
            patch("codecoverage_agent.intake.codegraph.subprocess.Popen") as popen,
        ):
            with self.assertRaisesRegex(CodeGraphIndexError, "requires CodeGraph 1.6.2"):
                self.indexer.index(self.project_root)
        popen.assert_not_called()

    def test_missing_executable_is_reported_by_the_version_check(self) -> None:
        with patch(
            "codecoverage_agent.intake.codegraph.subprocess.run", side_effect=FileNotFoundError
        ):
            with self.assertRaisesRegex(CodeGraphIndexError, "not found: codegraph-test"):
                self.indexer.version()

    def test_bundle_home_runs_its_node_directly(self) -> None:
        home = Path(self.temporary.name) / "codegraph bundle"
        script = home / "lib" / "dist" / "bin" / "codegraph.js"
        script.parent.mkdir(parents=True)
        script.touch()
        (home / "node").touch()
        indexer = SubprocessCodeGraphIndexer("ignored", home=home)

        self.assertEqual(
            [
                str((home / "node").resolve()),
                "--liftoff-only",
                "--disable-warning=ExperimentalWarning",
                str(script.resolve()),
            ],
            indexer.command(),
        )
        (home / "node.exe").touch()
        self.assertEqual(str((home / "node.exe").resolve()), indexer.command()[0])

        with self._run_successfully(indexer) as run:
            indexer.index(self.project_root)
        self.assertEqual(
            [*indexer.command(), "init", str(self.project_root)],
            run.call_args.args[0],
        )

    def test_incomplete_bundle_home_is_rejected(self) -> None:
        home = Path(self.temporary.name) / "not-a-bundle"
        home.mkdir()
        indexer = SubprocessCodeGraphIndexer(home=home)

        with self.assertRaisesRegex(CodeGraphIndexError, "Not a CodeGraph bundle"):
            indexer.version()

    def test_existing_graph_uses_codegraph_index_for_a_full_rebuild(self) -> None:
        graph = self._write_graph()

        with self._run_successfully() as run:
            self.indexer.index(self.project_root)

        self.assertTrue(graph.is_file())
        self.assertEqual(
            ["codegraph-test", "index", str(self.project_root)],
            run.call_args.args[0],
        )

    def _write_graph(self) -> Path:
        graph = self.project_root / ".codegraph" / "codegraph.db"
        graph.parent.mkdir(exist_ok=True)
        graph.touch()
        return graph

    def test_process_reports_activity_while_waiting_for_completion(self) -> None:
        progress = []
        with self._run_successfully() as run:
            create = run.side_effect

            def waits_once(*args, **kwargs):
                process = create(*args, **kwargs)
                process.communicate.side_effect = [subprocess.TimeoutExpired(args[0], 5), ("", "")]
                return process

            run.side_effect = waits_once
            self.indexer.index(self.project_root, progress=progress.append)
        self.assertTrue(
            any(item.startswith("Building CodeGraph: process active") for item in progress)
        )
        # Sources are fingerprinted once before CodeGraph; the final check runs in the workflow.
        self.assertTrue(progress[0].startswith("Checking source files"))
        self.assertTrue(progress[-1].startswith("Building CodeGraph"))

    def test_utf8_failure_output_is_reported_whatever_the_locale(self) -> None:
        # A real child writing CodeGraph's UTF-8 progress symbols, then failing.
        script = (
            "import sys; sys.stderr.buffer.write('\\u2714 parsed\\n\\u2716 out of memory'"
            ".encode('utf-8')); sys.exit(1)"
        )
        with (
            patch.object(
                SubprocessCodeGraphIndexer, "command", return_value=[sys.executable, "-c", script]
            ),
            patch.object(SubprocessCodeGraphIndexer, "version", return_value=CODEGRAPH_VERSION),
        ):
            with self.assertRaisesRegex(CodeGraphIndexError, "✖ out of memory"):
                self.indexer.index(self.project_root)

    def test_process_timeout_kills_and_reaps_child(self) -> None:
        process = MagicMock()
        process.__enter__.return_value = process
        process.communicate.return_value = ("", "")
        with (
            patch("codecoverage_agent.intake.codegraph.subprocess.Popen", return_value=process),
            patch.object(SubprocessCodeGraphIndexer, "version", return_value=CODEGRAPH_VERSION),
        ):
            with self.assertRaisesRegex(CodeGraphIndexError, "exceeded"):
                SubprocessCodeGraphIndexer("codegraph", timeout_seconds=0).index(self.project_root)
        process.kill.assert_called_once()
        process.communicate.assert_called_once_with()

    @contextmanager
    def _version_output(self, stdout: str, *, returncode: int = 0, stderr: str = ""):
        with patch(
            "codecoverage_agent.intake.codegraph.subprocess.run",
            side_effect=lambda command, **_kwargs: subprocess.CompletedProcess(
                command, returncode, stdout, stderr
            ),
        ) as run:
            yield run

    @contextmanager
    def _run_successfully(self, indexer: SubprocessCodeGraphIndexer | None = None):
        def create_graph(*_args, **_kwargs):
            self._write_graph()
            process = MagicMock()
            process.__enter__.return_value = process
            process.communicate.return_value = ("", "")
            process.returncode = 0
            process.args = _args[0]
            return process

        with (
            patch(
                "codecoverage_agent.intake.codegraph.subprocess.Popen",
                side_effect=create_graph,
            ) as run,
            patch.object(SubprocessCodeGraphIndexer, "_git_output", return_value=None),
            patch.object(SubprocessCodeGraphIndexer, "_git_bytes", return_value=b""),
            patch.object(indexer or self.indexer, "version", return_value=CODEGRAPH_VERSION),
        ):
            yield run


class RepositoryCatalogBuilderTests(unittest.TestCase):
    def test_header_declarations_ground_to_source_definition_nodes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "src").mkdir()
            (root / "src" / "socket_api.h").write_text(
                "int Socket_open(void);\nint Socket_close(void);\n",
                encoding="utf-8",
            )
            result = FakeCodeGraphIndexer(
                symbols=(
                    ("Socket_open", "src/socket.c", False),
                    ("Socket_close", "src/socket.c", False),
                    ("Socket_internal", "src/socket.c", False),
                )
            ).index(root)
            builder = RepositoryCatalogBuilder()
            catalog = builder.build(
                result.db_path,
                project_root=root,
                product_paths=("src",),
            )

            header = next(
                item for item in catalog.header_candidates if item.path == "src/socket_api.h"
            )
            matches = builder.resolve_matches(result.db_path, ("socket_api.h",), jsonable(catalog))

        self.assertEqual(2, header.evidence_count)
        self.assertEqual(
            ["Socket_close", "Socket_open"],
            [item["name"] for item in matches],
        )

    def test_duplicate_header_filename_is_not_silently_combined(self) -> None:
        catalog = {
            "header_candidates": [
                {"candidate_id": "header:a/socket.h", "path": "a/socket.h"},
                {"candidate_id": "header:b/socket.h", "path": "b/socket.h"},
            ]
        }

        with self.assertRaisesRegex(ValueError, "ambiguous"):
            RepositoryCatalogBuilder.resolve_headers(catalog, ("socket.h",))

    def test_same_c_signature_in_two_headers_with_two_nodes_blocks_both(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for module in ("alpha", "beta"):
                (root / module).mkdir()
                (root / module / f"{module}.h").write_text(
                    "int Shared_init(void);\n", encoding="utf-8"
                )
            headers = HeaderCatalogBuilder().build(
                root,
                tuple(
                    {
                        "id": f"{module}-init",
                        "kind": "function",
                        "name": "Shared_init",
                        "qualified_name": "Shared_init",
                        "file_path": f"{module}/{module}.c",
                        "signature": "int Shared_init(void)",
                    }
                    for module in ("alpha", "beta")
                ),
            )
        self.assertEqual(["alpha/alpha.h", "beta/beta.h"], [item.path for item in headers])
        for header in headers:
            # C has no namespaces to tell the two apart, so neither header may guess.
            self.assertEqual((), header.api_node_ids, header.path)
            self.assertEqual(1, len(header.unresolved_declarations), header.path)

    def test_node_redeclared_in_two_selected_headers_is_counted_once(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "src").mkdir()
            for name in ("public.h", "compat.h"):
                (root / "src" / name).write_text("int Shared_open(void);\n", encoding="utf-8")
            result = FakeCodeGraphIndexer(symbols=(("Shared_open", "src/shared.c", False),)).index(
                root
            )
            builder = RepositoryCatalogBuilder()
            catalog = builder.build(result.db_path, project_root=root, product_paths=("src",))
            by_path = {item.path: item for item in catalog.header_candidates}
            matches = builder.resolve_matches(
                result.db_path, ("src/public.h", "src/compat.h"), jsonable(catalog)
            )
        node_id = by_path["src/public.h"].api_node_ids
        self.assertEqual(1, len(node_id))
        self.assertEqual(node_id, by_path["src/compat.h"].api_node_ids)
        self.assertEqual([node_id[0]], [str(item["id"]) for item in matches])

    def test_header_scan_excludes_private_and_file_static_declarations(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "src").mkdir()
            (root / "src" / "client.hpp").write_text(
                """
                class Client {
                public:
                    int open();
                private:
                    int hidden();
                };
                struct PublicApi { int close(); };
                static int local_helper();
                """,
                encoding="utf-8",
            )
            result = FakeCodeGraphIndexer(
                symbols=(
                    ("Client::open", "src/client.cpp", False),
                    ("Client::hidden", "src/client.cpp", False),
                    ("PublicApi::close", "src/client.cpp", False),
                    ("local_helper", "src/client.cpp", False),
                )
            ).index(root)

            catalog = RepositoryCatalogBuilder().build(
                result.db_path,
                project_root=root,
                product_paths=("src",),
            )

        header = next(item for item in catalog.header_candidates if item.path == "src/client.hpp")
        self.assertEqual(("Client::open", "PublicApi::close"), header.declarations)
        self.assertEqual(2, header.evidence_count)

    def test_header_grounding_uses_signatures_to_select_one_overload(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "include").mkdir()
            (root / "include" / "client.hpp").write_text(
                "class Client { public: int connect(const char* host); };\n",
                encoding="utf-8",
            )

            headers = HeaderCatalogBuilder().build(
                root,
                (
                    {
                        "id": "connect-int",
                        "kind": "method",
                        "name": "connect",
                        "qualified_name": "Client::connect",
                        "file_path": "src/client.cpp",
                        "signature": "int Client::connect(int timeout)",
                    },
                    {
                        "id": "connect-host",
                        "kind": "method",
                        "name": "connect",
                        "qualified_name": "Client::connect",
                        "file_path": "src/client.cpp",
                        "signature": "int Client::connect(const char*)",
                    },
                ),
                product_paths=("include", "src"),
            )

        header = next(item for item in headers if item.path == "include/client.hpp")
        self.assertEqual(("connect-host",), header.api_node_ids)

    def test_header_grounding_does_not_guess_between_overloads_without_signatures(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "include").mkdir()
            (root / "include" / "client.hpp").write_text(
                "class Client { public: int connect(const char* host); };\n",
                encoding="utf-8",
            )

            headers = HeaderCatalogBuilder().build(
                root,
                (
                    {
                        "id": "connect-one",
                        "kind": "method",
                        "name": "connect",
                        "qualified_name": "Client::connect",
                        "file_path": "src/client.cpp",
                        "signature": None,
                    },
                    {
                        "id": "connect-two",
                        "kind": "method",
                        "name": "connect",
                        "qualified_name": "Client::connect",
                        "file_path": "src/client.cpp",
                        "signature": None,
                    },
                ),
                product_paths=("include", "src"),
            )

        header = next(item for item in headers if item.path == "include/client.hpp")
        self.assertEqual((), header.api_node_ids)

    def test_target_resolution_excludes_test_subtree_inside_product_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result = FakeCodeGraphIndexer(
                symbols=(
                    ("ExampleApi_open", "src/socket.c", True),
                    ("ExampleApi_test", "src/tests/test_socket.c", True),
                )
            ).index(root)

            builder = RepositoryCatalogBuilder()
            catalog = builder.build(
                result.db_path,
                project_root=root,
                product_paths=("src",),
                excluded_paths=("src/tests",),
            )
            matches = builder.resolve_matches(
                result.db_path, ("src/public_api.h",), jsonable(catalog)
            )

        self.assertEqual(["ExampleApi_open"], [item["name"] for item in matches])

    def test_missing_overload_cannot_borrow_the_only_same_name_node(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "client.hpp").write_text(
                "int connect(int timeout);\nint connect(const char* host);\n", encoding="utf-8"
            )
            headers = HeaderCatalogBuilder().build(
                root,
                (
                    {
                        "id": "connect-int",
                        "kind": "function",
                        "name": "connect",
                        "qualified_name": "connect",
                        "file_path": "client.cpp",
                        "signature": "int connect(int timeout)",
                    },
                ),
            )
        self.assertEqual(("connect-int",), headers[0].api_node_ids)
        self.assertEqual(1, len(headers[0].unresolved_declarations))
        self.assertIn("const char*", headers[0].unresolved_declarations[0])

    def test_symbols_and_parameter_types_are_case_sensitive(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "api.hpp").write_text("int Open(Handle h);\n", encoding="utf-8")
            for name, signature in (("open", "int open(Handle h)"), ("Open", "int Open(handle h)")):
                with self.subTest(signature=signature):
                    header = HeaderCatalogBuilder().build(
                        root,
                        (
                            {
                                "id": "api",
                                "kind": "function",
                                "name": name,
                                "qualified_name": name,
                                "file_path": "api.cpp",
                                "signature": signature,
                            },
                        ),
                    )[0]
                    self.assertEqual((), header.api_node_ids)
                    self.assertEqual(1, len(header.unresolved_declarations))

    def test_missing_c_signatures_are_resolved_from_exact_source_definitions(self) -> None:
        root = Path(__file__).parents[1] / "fixtures" / "sample_c_project"
        rows = tuple(
            {
                "id": name,
                "kind": "function",
                "name": name,
                "qualified_name": name,
                "file_path": "src/example_api.c",
                "signature": None,
                "start_line": start,
                "end_line": start + 2,
            }
            for name, start in (("ExampleApi_open", 10), ("ExampleApi_close", 14))
        )
        header = HeaderCatalogBuilder().build(root, rows, product_paths=("src",))[0]
        self.assertEqual(("ExampleApi_close", "ExampleApi_open"), header.api_node_ids)
        self.assertEqual((), header.unresolved_declarations)
        self.assertTrue(all(row["signature"] is None for row in rows))
        self.assertEqual({"ExampleApi_close", "ExampleApi_open"}, set(header.recovered_signatures))
        self.assertIn("ExampleApi_open(", header.recovered_signatures["ExampleApi_open"])

    def test_missing_cpp_signatures_still_distinguish_overloads(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "client.hpp").write_text(
                "class Client { public: int connect(const char* host); };\n", encoding="utf-8"
            )
            (root / "client.cpp").write_text(
                "int Client::connect(int timeout) { return 0; }\n"
                "int Client::connect(const char* host) { return 1; }\n",
                encoding="utf-8",
            )
            rows = tuple(
                {
                    "id": node_id,
                    "kind": "method",
                    "name": "connect",
                    "qualified_name": "Client::connect",
                    "file_path": "client.cpp",
                    "signature": None,
                    "start_line": line,
                    "end_line": line,
                }
                for node_id, line in (("connect-int", 1), ("connect-host", 2))
            )
            header = HeaderCatalogBuilder().build(root, rows)[0]
            self.assertEqual(("connect-host",), header.api_node_ids)
            self.assertEqual((), header.unresolved_declarations)

    def test_missing_signatures_for_out_of_line_methods_inside_a_namespace(self) -> None:
        # Real CodeGraph 1.6.0 shape: no signature, qualified with the namespace.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "client.hpp").write_text(
                "namespace net {\nclass Client {\n public:\n  int connect(int timeout);\n"
                "  int connect(const char* host);\n};\n}\n",
                encoding="utf-8",
            )
            (root / "client.cpp").write_text(
                "namespace net {\n"
                "int Client::connect(int timeout) { return 0; }\n"
                "int Client::connect(const char* host) { return 1; }\n"
                "}\n",
                encoding="utf-8",
            )
            rows = tuple(
                {
                    "id": node_id,
                    "kind": "method",
                    "name": "connect",
                    "qualified_name": "net::Client::connect",
                    "file_path": "client.cpp",
                    "signature": None,
                    "start_line": line,
                    "end_line": line,
                }
                for node_id, line in (("connect-int", 2), ("connect-host", 3))
            )
            header = HeaderCatalogBuilder().build(root, rows)[0]
        self.assertEqual(("connect-host", "connect-int"), header.api_node_ids)
        self.assertEqual((), header.unresolved_declarations)
        self.assertIn("int timeout", header.recovered_signatures["connect-int"])

    def test_source_signatures_require_matching_location_identity_and_parameters(self) -> None:
        root = Path(__file__).parents[1] / "fixtures" / "sample_c_project"
        base = {
            "id": "open",
            "kind": "function",
            "name": "ExampleApi_open",
            "qualified_name": "ExampleApi_open",
            "file_path": "src/example_api.c",
            "signature": None,
            "start_line": 7,
            "end_line": 9,
        }
        for changes in (
            {"start_line": None},
            {"end_line": 8},
            {"start_line": 11, "end_line": 13},
            {"file_path": "../sample_c_project/src/example_api.h"},
            {"file_path": "../outside.c"},
            {"signature": "int ExampleApi_open(const char*)"},
        ):
            with self.subTest(changes=changes):
                header = HeaderCatalogBuilder().build(root, (base | changes,))[0]
                self.assertEqual((), header.api_node_ids)
                self.assertEqual(2, len(header.unresolved_declarations))

    def test_source_signatures_cannot_depend_on_files_outside_the_source_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "api.h").write_text("int open(int descriptor);\n", encoding="utf-8")
            for relative in ("api.txt", ".codegraph/api.c"):
                with self.subTest(relative=relative):
                    source = root / relative
                    source.parent.mkdir(exist_ok=True)
                    source.write_text("int open(int descriptor) { return 0; }\n", encoding="utf-8")
                    header = HeaderCatalogBuilder().build(
                        root,
                        (
                            {
                                "id": "open",
                                "kind": "function",
                                "name": "open",
                                "file_path": relative,
                                "start_line": 1,
                                "end_line": 1,
                            },
                        ),
                    )[0]
                    self.assertEqual((), header.api_node_ids)
                    self.assertEqual(1, len(header.unresolved_declarations))


if __name__ == "__main__":
    unittest.main()
