# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Remove graph snapshots that no open Intake or useful Run still needs."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from ..database import AgentDatabase
from ..serialization import isoformat, utc_now
from .models import IndexJobState, IntakeState

# Held while a snapshot is published and recorded, and while snapshots are pruned,
# so cleanup never removes a file whose database row is about to be written.
SNAPSHOT_LOCK = threading.RLock()
ORPHAN_GRACE_SECONDS = 3600
PRUNED_ERROR = "The graph copy for this Intake was cleaned up; retry indexing"
_OPEN_STATES = (str(IntakeState.CLARIFYING), str(IntakeState.PLAN_REVIEW))
_RUNNABLE_STATUSES = ("planned", "analyzing", "failed")


def prune_snapshots(database: AgentDatabase, *, dry_run: bool = False) -> dict[str, Any]:
    """Keep snapshots for the latest open Intake of each Project and Build Root,
    for Runs that can still execute, and for the latest completed Run of each Project.

    Older open Intakes whose snapshot is removed become FAILED and can retry indexing.
    Older completed Runs keep their reports; their freshness check reports INVALID.
    """
    with SNAPSHOT_LOCK:
        directory = database.data_dir / "snapshots"
        with database.transaction(immediate=True) as connection:
            rows = {
                row["snapshot_id"]: Path(row["db_path"])
                for row in connection.execute("SELECT snapshot_id, db_path FROM index_snapshots")
            }
            keep = _needed_snapshots(connection)
            removed = sorted(rows.keys() - keep)
            if removed and not dry_run:
                _release(connection, removed)
        files = [rows[snapshot_id] for snapshot_id in removed]
        recorded = {path.resolve() for path in rows.values()}
        cutoff = time.time() - ORPHAN_GRACE_SECONDS
        orphans = sorted(
            path
            for pattern in ("snapshot-*.db", "graph-*.tmp")
            for path in (directory.glob(pattern) if directory.is_dir() else ())
            if path.resolve() not in recorded and path.stat().st_mtime < cutoff
        )
        freed = 0
        for path in (*files, *orphans):
            if path.is_file():
                freed += path.stat().st_size
                if not dry_run:
                    path.unlink(missing_ok=True)
        return {
            "dryRun": dry_run,
            "kept": sorted(keep & rows.keys()),
            "removed": removed,
            "orphanFiles": [path.name for path in orphans],
            "freedBytes": freed,
        }


def _needed_snapshots(connection: Any) -> set[str]:
    keep = {
        row["snapshot_id"]
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        for row in connection.execute(
            f"""SELECT snapshot_id FROM (
                    SELECT snapshot_id, ROW_NUMBER() OVER (
                        PARTITION BY project_id, json_extract(path_config_json, '$.project_root')
                        ORDER BY updated_at DESC, session_id DESC) AS position
                    FROM intake_sessions
                    WHERE snapshot_id IS NOT NULL AND state IN ({_placeholders(_OPEN_STATES)}))
                WHERE position = 1""",
            _OPEN_STATES,
        )
    }
    # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
    runs = connection.execute(
        f"""SELECT plan_path FROM runs WHERE status IN ({_placeholders(_RUNNABLE_STATUSES)})
            UNION SELECT plan_path FROM (
                SELECT plan_path, ROW_NUMBER() OVER (
                    PARTITION BY project_id ORDER BY created_at DESC, run_id DESC) AS position
                FROM runs WHERE status = 'completed')
            WHERE position = 1""",
        _RUNNABLE_STATUSES,
    ).fetchall()
    for row in runs:
        path = Path(row["plan_path"])
        if path.is_file():
            keep.add(str(json.loads(path.read_text(encoding="utf-8"))["graph"]["snapshotId"]))
    return keep


def _release(connection: Any, removed: list[str]) -> None:
    now = isoformat(utc_now())
    marks = _placeholders(removed)
    stale = [
        row["session_id"]
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        for row in connection.execute(
            f"""SELECT session_id FROM intake_sessions
                WHERE snapshot_id IN ({marks}) AND state IN ({_placeholders(_OPEN_STATES)})""",
            (*removed, *_OPEN_STATES),
        )
    ]
    if stale:
        sessions = _placeholders(stale)
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        connection.execute(
            f"""UPDATE intake_sessions SET state = ?, error = ?, catalog_json = NULL,
                   plan_preview_json = NULL, revision = revision + 1, updated_at = ?
                WHERE session_id IN ({sessions})""",
            (str(IntakeState.FAILED), PRUNED_ERROR, now, *stale),
        )
        # A succeeded job cannot be retried; record the cleanup as its failure.
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        connection.execute(
            f"""UPDATE index_jobs SET status = ?, progress = 'Graph copy cleaned up',
                   error = ?, updated_at = ?, completed_at = ?
                WHERE session_id IN ({sessions})""",
            (str(IndexJobState.FAILED), PRUNED_ERROR, now, now, *stale),
        )
    # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
    connection.execute(
        f"UPDATE intake_sessions SET snapshot_id = NULL WHERE snapshot_id IN ({marks})", removed
    )
    # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
    connection.execute(f"DELETE FROM index_snapshots WHERE snapshot_id IN ({marks})", removed)


def _placeholders(values: Any) -> str:
    return ", ".join("?" for _ in values)
