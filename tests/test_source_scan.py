# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""One source walk per index: listing order, escape checks and reuse of the manifest."""

import os
import sqlite3
from unittest.mock import patch

import pytest
import tree_sitter_cpp
from tree_sitter import Language, Parser

from codecoverage_agent import snapshots
from codecoverage_agent.codegraph import read_call_edges, read_node_rows
from codecoverage_agent.intake.header_catalog import HeaderCatalogBuilder
from codecoverage_agent.intake.test_evidence import attach_test_calls
from codecoverage_agent.snapshots import source_files, source_manifest, verify_sources
from tests.support import FakeCodeGraphIndexer, IntakeHarness


def _write(root, relative, text="int x;\n"):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _symlink(target, link, *, directory=False):
    try:
        os.symlink(target, link, target_is_directory=directory)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")


def test_source_files_are_listed_top_down_name_sorted_files_first(tmp_path):
    for relative in ("b.c", "a.h", "z/inner.c", "m/deep/x.cpp", "m/y.h", "notes.txt"):
        _write(tmp_path, relative)
    for ignored in (".git/hooks.c", ".codegraph/graph.h", "__pycache__/cached.c"):
        _write(tmp_path, ignored)

    listed = [relative for relative, _ in source_files(tmp_path)]

    assert listed == ["a.h", "b.c", "m/y.h", "m/deep/x.cpp", "z/inner.c"]
    assert list(source_manifest(tmp_path)) == listed


def test_manifest_hashes_match_each_file_and_report_progress(tmp_path):
    _write(tmp_path, "one.c", "int one;\n")
    _write(tmp_path, "sub/two.h", "int two;\n")
    progress = []

    manifest = source_manifest(tmp_path, progress=progress.append)

    assert manifest == {
        "one.c": snapshots.sha256_file(tmp_path / "one.c"),
        "sub/two.h": snapshots.sha256_file(tmp_path / "sub/two.h"),
    }
    assert progress[-1].endswith(" 2 files")
    verify_sources(tmp_path, manifest)
    _write(tmp_path, "sub/two.h", "int changed;\n")
    with pytest.raises(ValueError, match="sub/two.h"):
        verify_sources(tmp_path, manifest)


def test_file_symlink_outside_the_build_root_is_refused(tmp_path):
    root, outside = tmp_path / "build", tmp_path / "outside"
    _write(outside, "secret.h")
    root.mkdir()
    _symlink(outside / "secret.h", root / "secret.h")

    with pytest.raises(ValueError, match="escapes Build Root: secret.h"):
        source_files(root)


def test_directory_symlink_is_refused(tmp_path):
    root = tmp_path / "build"
    _write(root, "real/a.c")
    _symlink(root / "real", root / "alias", directory=True)

    with pytest.raises(ValueError, match="directory symlink is unsupported: alias"):
        source_files(root)


def test_an_index_checks_its_sources_once_after_codegraph(tmp_path):
    harness = IntakeHarness(tmp_path)
    calls = []
    original = snapshots.source_manifest

    def counted(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    def no_second_walk(_root):
        raise AssertionError("the header catalog must reuse the source manifest")

    with (
        patch.object(snapshots, "source_manifest", counted),
        patch("codecoverage_agent.intake.header_catalog.list_source_files", no_second_walk),
    ):
        view = harness.index()

    assert view.repository_catalog["header_candidates"]
    # The fake indexer fingerprints before "CodeGraph"; the workflow verifies once.
    assert len(calls) == 1


def test_headers_come_only_from_fingerprinted_sources(tmp_path):
    _write(tmp_path, "src/api.h", "int Api_open(void);\n")
    _write(tmp_path, "src/later.h", "int Api_later(void);\n")
    _write(tmp_path, ".git/stray.h", "int Stray(void);\n")

    headers = HeaderCatalogBuilder().build(tmp_path, (), source_files=("src/api.h",))
    assert [header.path for header in headers] == ["src/api.h"]

    listed = HeaderCatalogBuilder().build(tmp_path, ())
    assert [header.path for header in listed] == ["src/api.h", "src/later.h"]


def test_includes_inside_function_bodies_are_still_found(tmp_path):
    source = b'int f(void) {\n  int a = 1;\n#include "inner.h"\n  return a;\n}\nint g(void);\n'
    tree = Parser(Language(tree_sitter_cpp.language())).parse(source)

    types = [node.type for node in HeaderCatalogBuilder._walk_directives(source, tree.root_node)]

    assert "preproc_include" in types
    assert "declaration" not in types  # `int g(void);` has no `#` and is pruned.

    _write(tmp_path, "src/inner.h", "int Inner_call(void);\n")
    _write(tmp_path, "tests/body.c", source.decode())
    _write(tmp_path, "tests/plain.c", "int no_directives(void) { return 0; }\n")
    headers = HeaderCatalogBuilder().build(tmp_path, (), excluded_paths=("tests",))
    assert headers[0].test_references == ("tests/body.c",)


def _call_graph(tmp_path):
    result = FakeCodeGraphIndexer(
        symbols=(
            ("test_case", "tests/test.cpp", False),
            ("Product_open", "src/api.cpp", True),
            ("Product_close", "src/api.cpp", True),
        )
    ).index(tmp_path)
    with sqlite3.connect(result.db_path) as database:
        database.executemany(
            "INSERT INTO edges(source,target,kind) VALUES(?,?,?)",
            [("node-0", "node-1", "calls"), ("node-0", "node-2", "references")],
        )
    return result.db_path


def test_node_rows_can_be_read_by_id_and_call_edges_alone(tmp_path):
    db_path = _call_graph(tmp_path)

    selected = read_node_rows(db_path, {"node-2", "node-0", "missing"})
    assert sorted(row["id"] for row in selected) == ["node-0", "node-2"]
    assert read_node_rows(db_path, ()) == []
    assert read_call_edges(db_path) == [("node-0", "node-1")]


def test_test_calls_reuse_rows_already_read(tmp_path):
    db_path = _call_graph(tmp_path)
    headers = HeaderCatalogBuilder().build(tmp_path, read_node_rows(db_path))
    target = next(header for header in headers if header.path == "src/public_api.h")

    with patch("codecoverage_agent.intake.test_evidence.read_node_rows") as reread:
        reached = attach_test_calls(db_path, (target,), ("tests",), rows=read_node_rows(db_path))

    reread.assert_not_called()
    assert reached == attach_test_calls(db_path, (target,), ("tests",))
