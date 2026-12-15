# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from codecoverage_agent.cli import main
from codecoverage_agent.codegraph import load_codegraph, read_node_rows
from codecoverage_agent.intake import ChangeImpact, IntakeState, PlanFreshnessService, RetryIndex
from codecoverage_agent.intake.snapshot_cleanup import prune_snapshots
from codecoverage_agent.snapshots import freeze_graph
from tests.support import IntakeHarness


@pytest.fixture
def harness(tmp_path):
    return IntakeHarness(tmp_path)


def _graph(path: Path, stamp: str) -> Path:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, file_path TEXT,
                            updated_at TEXT);
        CREATE TABLE edges (id INTEGER PRIMARY KEY, source TEXT, target TEXT, kind TEXT);
        CREATE INDEX idx_edges_kind ON edges(kind);
        CREATE TABLE unresolved_refs (id INTEGER PRIMARY KEY, name TEXT);
        """
    )
    connection.executemany(
        "INSERT INTO nodes VALUES(?, 'function', ?, 'src/a.c', ?)",
        [("b", "B", stamp), ("a", "A", stamp)],
    )
    connection.executemany(
        "INSERT INTO edges(source, target, kind) VALUES(?, ?, ?)",
        [("a", "b", "calls"), ("a", "b", "references"), ("b", "a", "calls")],
    )
    connection.execute("INSERT INTO unresolved_refs(name) VALUES('missing')")
    connection.commit()
    connection.close()
    return path


def _sessions(harness):
    with harness.database.connect() as connection:
        return {
            row["session_id"]: row
            for row in connection.execute(
                "SELECT session_id, state, snapshot_id FROM intake_sessions"
            )
        }


def test_snapshot_keeps_only_nodes_and_call_edges(tmp_path):
    original = _graph(tmp_path / "codegraph.db", "t1")
    _, frozen, _ = freeze_graph(original, tmp_path / "data", tmp_path, {})
    connection = sqlite3.connect(frozen)
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    connection.close()
    assert tables == {"nodes", "edges"}
    full, slim = load_codegraph(original), load_codegraph(frozen)
    assert sorted(full.nodes, key=lambda n: n.id) == sorted(slim.nodes, key=lambda n: n.id)
    assert full.edges == slim.edges
    assert {row["id"] for row in read_node_rows(frozen)} == {"a", "b"}


def test_reindexing_an_unchanged_graph_reuses_the_same_snapshot(tmp_path):
    first = freeze_graph(_graph(tmp_path / "one.db", "t1"), tmp_path / "data", tmp_path, {})
    second = freeze_graph(_graph(tmp_path / "two.db", "t2"), tmp_path / "data", tmp_path, {})
    assert first == second
    assert len(list((tmp_path / "data" / "snapshots").glob("*.db"))) == 1


def test_new_index_releases_the_older_open_intake_which_can_retry(harness):
    old = harness.index()
    old_path = Path(harness.workflow._snapshot(_sessions(harness)[old.session_id])["db_path"])
    harness.indexer.symbols = (("Other_open", "src/other.c", True),)
    new = harness.index()
    sessions = _sessions(harness)
    assert sessions[old.session_id]["state"] == IntakeState.FAILED
    assert sessions[old.session_id]["snapshot_id"] is None
    assert sessions[new.session_id]["state"] == IntakeState.CLARIFYING
    assert not old_path.exists()
    stale = harness.workflow.get(old.session_id)
    assert "cleaned up" in stale.error
    retried = harness.workflow.handle(old.session_id, RetryIndex(), stale.revision)
    assert retried.state == IntakeState.INDEXING


def test_other_projects_and_builds_keep_their_snapshots(harness):
    harness.index("build-a", project="one")
    harness.indexer.symbols = (("Other_open", "src/other.c", True),)
    harness.index("build-b", project="one")
    harness.index("build-a", project="two")
    assert {row["state"] for row in _sessions(harness).values()} == {IntakeState.CLARIFYING}


def test_runs_keep_what_they_need_and_old_completed_runs_become_invalid(harness):
    planned = harness.confirm(harness.review(harness.index()))
    harness.indexer.symbols = (("Other_open", "src/other.c", True),)
    harness.index()
    assert Path(planned.frozen_plan["graph"]["dbPath"]).is_file()

    with harness.database.transaction() as connection:
        connection.execute("UPDATE runs SET status = 'completed'")
    newer = harness.confirm(harness.review(harness.index()))
    with harness.database.transaction() as connection:
        connection.execute("UPDATE runs SET status = 'completed'")
    prune_snapshots(harness.database)
    assert not Path(planned.frozen_plan["graph"]["dbPath"]).exists()
    assert Path(newer.frozen_plan["graph"]["dbPath"]).is_file()
    service = PlanFreshnessService(harness.database, harness.workflow)
    assert service.assess(planned.run_id).impact == ChangeImpact.INVALID
    assert service.assess(newer.run_id).impact == ChangeImpact.REUSABLE


def test_dry_run_reports_and_only_old_orphan_files_are_removed(harness):
    session = harness.index()
    directory = harness.database.data_dir / "snapshots"
    young = directory / "graph-young.tmp"
    stale = directory / "snapshot-orphan.db"
    young.write_bytes(b"x")
    stale.write_bytes(b"xy")
    two_hours_ago = time.time() - 7200
    os.utime(stale, (two_hours_ago, two_hours_ago))
    report = prune_snapshots(harness.database, dry_run=True)
    assert report["dryRun"] and report["orphanFiles"] == ["snapshot-orphan.db"]
    assert stale.exists() and young.exists()
    report = prune_snapshots(harness.database)
    assert not stale.exists() and young.exists()
    assert report["freedBytes"] == 2 and report["removed"] == []
    assert _sessions(harness)[session.session_id]["state"] == IntakeState.CLARIFYING


def test_operator_command_prunes_snapshots(harness, capsys):
    harness.index()
    assert (
        main(
            [
                "--data-dir",
                str(harness.database.data_dir),
                "operator",
                "prune-snapshots",
                "--dry-run",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["dryRun"] is True and report["removed"] == [] and len(report["kept"]) == 1
