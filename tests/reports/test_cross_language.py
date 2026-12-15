# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

from codecoverage_agent.reports.generator import generate_markdown
from tests.coverage.test_cross_language import run_analysis


def test_complete_reports_accept_cross_language_test_entries(tmp_path):
    state = run_analysis(tmp_path)
    report = state["report"]
    output = generate_markdown(
        run_id="cross-language", plan=state["plan"], coverage=report.model_dump_json().encode()
    )
    assert "| Covered APIs with attributable test evidence | 4 |" in output
    assert "| Covered APIs without attributable test evidence | 0 |" in output
    for item in report.classifications:
        if item.coverage != "covered":
            assert item.test_entry_paths == []
            continue
        assert item.test_entry_paths
        for entry in item.test_entry_paths:
            assert entry.call_chain[0].kind in {"function", "method", "file"}
            escaped_id = entry.test_node_id.replace("_", "\\_")
            assert f"({escaped_id})" in output
            bridge_steps = [
                step
                for step in entry.call_chain
                if step.incoming_edge and step.incoming_edge.get("bridge")
            ]
            assert bridge_steps
            assert all(step.incoming_edge["confidence"] == "exact" for step in bridge_steps)
