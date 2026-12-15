# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""The fixture catalog must match ``expectations.json`` exactly."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from codecoverage_agent.intake.codegraph import RepositoryCatalogBuilder
from tests.e2e.manifest_indexer import ManifestCodeGraphIndexer, load_manifest, manifest_drift

FIXTURE = Path(__file__).parents[1] / "fixtures" / "intake_multimodule_project"
EXPECTATIONS = json.loads((FIXTURE / "expectations.json").read_text(encoding="utf-8"))


@pytest.fixture
def build_root(tmp_path: Path) -> Path:
    root = tmp_path / EXPECTATIONS["buildRoot"]
    shutil.copytree(FIXTURE, root)
    return root


def build_catalog(root: Path, test_paths: tuple[str, ...]):
    result = ManifestCodeGraphIndexer().index(root)
    return RepositoryCatalogBuilder().build(
        result.db_path,
        project_root=root,
        product_paths=tuple(EXPECTATIONS["productPaths"]),
        excluded_paths=test_paths,
    )


def by_path(catalog) -> dict:
    return {item.path: item for item in catalog.header_candidates}


def test_manifest_spans_match_sources():
    assert manifest_drift(FIXTURE) == []


def test_manifest_drift_is_detected(build_root: Path):
    source = build_root / "src" / "net" / "net_socket.c"
    source.write_text("\n" + source.read_text(encoding="utf-8"), encoding="utf-8")
    assert any("fn:net_open" in item for item in manifest_drift(build_root))
    with pytest.raises(RuntimeError, match="drifted"):
        ManifestCodeGraphIndexer().index(build_root)


def test_catalog_matches_expectations(build_root: Path):
    catalog = build_catalog(build_root, tuple(EXPECTATIONS["testPaths"]))
    headers = by_path(catalog)
    assert (
        catalog.symbol_count
        == EXPECTATIONS["symbolCount"]
        == len(load_manifest(build_root)["nodes"])
    )
    assert set(headers) == set(EXPECTATIONS["headers"]) | set(EXPECTATIONS["blockedHeaders"])
    for path, expected in EXPECTATIONS["headers"].items():
        header = headers[path]
        assert list(header.api_node_ids) == expected["apiNodeIds"], path
        assert header.evidence_count == len(expected["apiNodeIds"]), path
        assert list(header.declarations) == expected["declarations"], path
        assert list(header.test_references) == expected["testReferences"], path
        assert header.unresolved_declarations == () and header.diagnostics == (), path
        assert [
            {
                "apiNodeId": item["api_node_id"],
                "distance": item["distance"],
                "testFile": item["test_file"],
            }
            for item in header.test_call_evidence
        ] == expected["testCallEvidence"], path
    for path, expected in EXPECTATIONS["blockedHeaders"].items():
        header = headers[path]
        assert list(header.diagnostics) == expected["diagnostics"]
        assert list(header.unresolved_declarations) == expected["unresolvedDeclarations"]
    for path in EXPECTATIONS["notCandidates"]:
        assert path not in headers


def test_traps_hold(build_root: Path):
    headers = by_path(build_catalog(build_root, tuple(EXPECTATIONS["testPaths"])))
    # static inline helper and private member are never APIs.
    assert "fn:net_is_valid" not in headers["src/net/net_socket.h"].api_node_ids
    assert "m:encoder_apply_defaults" not in headers["src/media/codec.h"].api_node_ids
    # Same-named free functions in two namespaces ground to different nodes.
    assert "fn:storage_codec_reset" in headers["src/storage/codec.h"].api_node_ids
    assert "fn:media_codec_reset" in headers["src/media/codec.h"].api_node_ids
    # NetFlow.Connects reaches Net_open through a test helper (distance 2 from the
    # TEST body); discovery evidence starts at the nearest test-path node.
    evidence = {
        item["api_node_id"]: item for item in headers["src/net/net_socket.h"].test_call_evidence
    }
    assert evidence["fn:net_open"]["test_symbol"] == "NetHelper_connect"


def test_unconfigured_nested_test_dir_turns_helpers_into_apis(build_root: Path):
    """Risk 2 pinned: without ``src/net/tests`` the test fixture header is an API."""
    headers = by_path(build_catalog(build_root, ("tests",)))
    leaked = headers["src/net/tests/net_test_fixture.h"]
    assert leaked.api_node_ids == ("fn:net_test_make_handle",)
    assert leaked.diagnostics == ()
