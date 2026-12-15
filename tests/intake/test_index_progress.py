# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Regression coverage for catalog scaling and observable indexing progress."""

from pathlib import Path

from codecoverage_agent.intake.header_catalog import HeaderCatalogBuilder


def test_grounding_does_not_scan_every_graph_node_for_every_declaration(tmp_path: Path):
    size = 300
    (tmp_path / "api.h").write_text(
        "\n".join(f"int api_{i}(int value);" for i in range(size)), encoding="utf-8"
    )
    rows = tuple(
        dict(
            id=str(i),
            kind="function",
            name=f"api_{i}",
            qualified_name=f"api_{i}",
            signature=f"int api_{i}(int value)",
            file_path="api.c",
        )
        for i in range(size)
    )

    class MeasuredBuilder(HeaderCatalogBuilder):
        normalizations = 0

        @staticmethod
        def _symbol_key(value):
            MeasuredBuilder.normalizations += 1
            return HeaderCatalogBuilder._symbol_key(value)

    headers = MeasuredBuilder().build(tmp_path, rows)
    assert set(headers[0].api_node_ids) == {str(i) for i in range(size)}
    assert not headers[0].unresolved_declarations
    # Operation count is deterministic; a wall-clock threshold would be flaky.
    assert MeasuredBuilder.normalizations < 20 * size
