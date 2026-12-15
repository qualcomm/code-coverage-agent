# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class _ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> bool:
        try:
            return bool(super().__exit__(exc_type, exc_value, traceback))
        finally:
            self.close()


@dataclass(frozen=True, slots=True)
class TaskRecord:
    id: int
    run_id: str
    stage: str
    ordinal: int
    cache_key: str
    status: str
    attempt_count: int
    max_attempts: int
    payload: dict[str, Any]
    result: dict[str, Any] | None
    record: dict[str, Any] | None
    error: dict[str, Any] | None
    reused_from_task_id: int | None


class AdjudicationTaskStore:
    """SQLite-backed durable queue and result cache for wrapper tasks."""

    def __init__(self, path: Path, *, lease_seconds: int = 900) -> None:
        self.path = path.resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lease_seconds = lease_seconds
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30, factory=_ClosingConnection)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS adjudication_runs(
                  id TEXT PRIMARY KEY,
                  run_key TEXT NOT NULL,
                  status TEXT NOT NULL,
                  metadata_json TEXT NOT NULL,
                  created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL,
                  completed_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_adjudication_runs_resume
                  ON adjudication_runs(run_key, status, updated_at);

                CREATE TABLE IF NOT EXISTS adjudication_tasks(
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  run_id TEXT NOT NULL REFERENCES adjudication_runs(id),
                  stage TEXT NOT NULL,
                  ordinal INTEGER NOT NULL,
                  cache_key TEXT NOT NULL,
                  status TEXT NOT NULL,
                  attempt_count INTEGER NOT NULL DEFAULT 0,
                  max_attempts INTEGER NOT NULL,
                  payload_json TEXT NOT NULL,
                  result_json TEXT,
                  record_json TEXT,
                  error_json TEXT,
                  worker_id TEXT,
                  lease_until TEXT,
                  reused_from_task_id INTEGER,
                  created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL,
                  completed_at TEXT,
                  UNIQUE(run_id, stage, cache_key)
                );
                CREATE INDEX IF NOT EXISTS idx_adjudication_tasks_cache
                  ON adjudication_tasks(stage, cache_key, status, completed_at);
                CREATE INDEX IF NOT EXISTS idx_adjudication_tasks_run
                  ON adjudication_tasks(run_id, stage, ordinal);

                CREATE TABLE IF NOT EXISTS adjudication_task_events(
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  task_id INTEGER NOT NULL REFERENCES adjudication_tasks(id),
                  status TEXT NOT NULL,
                  detail_json TEXT,
                  created_at TEXT NOT NULL
                );
                """
            )

    def start_or_resume_run(self, run_key: str, metadata: dict[str, Any]) -> str:
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT id FROM adjudication_runs
                 WHERE run_key = ? AND status = 'running'
                 ORDER BY created_at DESC LIMIT 1
                """,
                (run_key,),
            ).fetchone()
            if row:
                connection.execute(
                    "UPDATE adjudication_runs SET updated_at = ? WHERE id = ?",
                    (now, row["id"]),
                )
                return str(row["id"])
            run_id = str(uuid.uuid4())
            connection.execute(
                """
                INSERT INTO adjudication_runs(
                  id, run_key, status, metadata_json, created_at, updated_at
                ) VALUES(?, ?, 'running', ?, ?, ?)
                """,
                (run_id, run_key, _json(metadata), now, now),
            )
            return run_id

    def complete_run(self, run_id: str) -> bool:
        now = _now()
        with self._connect() as connection:
            unfinished = connection.execute(
                """
                SELECT COUNT(*) AS count FROM adjudication_tasks
                 WHERE run_id = ?
                   AND (
                     status IN ('pending', 'running')
                     OR (status = 'failed' AND attempt_count < max_attempts)
                   )
                """,
                (run_id,),
            ).fetchone()["count"]
            if unfinished:
                connection.execute(
                    "UPDATE adjudication_runs SET updated_at = ? WHERE id = ?",
                    (now, run_id),
                )
                return False
            connection.execute(
                """
                UPDATE adjudication_runs
                   SET status = 'completed', updated_at = ?, completed_at = ?
                 WHERE id = ?
                """,
                (now, now, run_id),
            )
            return True

    def enqueue(
        self,
        *,
        run_id: str,
        stage: str,
        ordinal: int,
        cache_key: str,
        payload: dict[str, Any],
        max_attempts: int,
        reuse_completed: bool,
    ) -> TaskRecord:
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT * FROM adjudication_tasks
                 WHERE run_id = ? AND stage = ? AND cache_key = ?
                """,
                (run_id, stage, cache_key),
            ).fetchone()
            if existing:
                if (
                    existing["status"] == "failed"
                    and existing["attempt_count"] < existing["max_attempts"]
                ):
                    connection.execute(
                        """
                        UPDATE adjudication_tasks
                           SET status = 'pending', error_json = NULL, updated_at = ?
                         WHERE id = ?
                        """,
                        (now, existing["id"]),
                    )
                    existing = connection.execute(
                        "SELECT * FROM adjudication_tasks WHERE id = ?", (existing["id"],)
                    ).fetchone()
                return self._record(existing)

            cached = None
            if reuse_completed:
                cached = connection.execute(
                    """
                    SELECT * FROM adjudication_tasks
                     WHERE stage = ? AND cache_key = ? AND status = 'completed'
                     ORDER BY completed_at DESC LIMIT 1
                    """,
                    (stage, cache_key),
                ).fetchone()
            if cached:
                cursor = connection.execute(
                    """
                    INSERT INTO adjudication_tasks(
                      run_id, stage, ordinal, cache_key, status, attempt_count,
                      max_attempts, payload_json, result_json, record_json,
                      reused_from_task_id, created_at, updated_at, completed_at
                    ) VALUES(?, ?, ?, ?, 'completed', 0, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        stage,
                        ordinal,
                        cache_key,
                        max_attempts,
                        _json(payload),
                        cached["result_json"],
                        cached["record_json"],
                        cached["id"],
                        now,
                        now,
                        now,
                    ),
                )
                task_id = int(cursor.lastrowid)
                self._event(connection, task_id, "completed", {"reusedFromTaskId": cached["id"]})
            else:
                cursor = connection.execute(
                    """
                    INSERT INTO adjudication_tasks(
                      run_id, stage, ordinal, cache_key, status, max_attempts,
                      payload_json, created_at, updated_at
                    ) VALUES(?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                    """,
                    (run_id, stage, ordinal, cache_key, max_attempts, _json(payload), now, now),
                )
                task_id = int(cursor.lastrowid)
                self._event(connection, task_id, "pending", None)
            row = connection.execute(
                "SELECT * FROM adjudication_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            return self._record(row)

    def claim(self, task_id: int, worker_id: str) -> TaskRecord | None:
        now = datetime.now(timezone.utc)
        lease_until = (now + timedelta(seconds=self.lease_seconds)).isoformat()
        now_text = now.isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM adjudication_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if not row:
                return None
            claimable = row["status"] == "pending" or (
                row["status"] == "running" and row["lease_until"] and row["lease_until"] <= now_text
            )
            if not claimable:
                return None
            if row["attempt_count"] >= row["max_attempts"]:
                result = {
                    "status": "agent_error",
                    "behaviorEquivalent": "unknown",
                    "diagnostic": {
                        "type": "TaskAttemptsExhausted",
                        "message": "Task lease expired after the final allowed attempt.",
                    },
                }
                connection.execute(
                    """
                    UPDATE adjudication_tasks
                       SET status = 'failed', result_json = ?, error_json = ?,
                           worker_id = NULL, lease_until = NULL, updated_at = ?,
                           completed_at = ?
                     WHERE id = ?
                    """,
                    (
                        _json(result),
                        _json(result["diagnostic"]),
                        now_text,
                        now_text,
                        task_id,
                    ),
                )
                self._event(connection, task_id, "failed", result["diagnostic"])
                return None
            connection.execute(
                """
                UPDATE adjudication_tasks
                   SET status = 'running', attempt_count = attempt_count + 1,
                       worker_id = ?, lease_until = ?, updated_at = ?
                 WHERE id = ?
                """,
                (worker_id, lease_until, now_text, task_id),
            )
            self._event(connection, task_id, "running", {"workerId": worker_id})
            updated = connection.execute(
                "SELECT * FROM adjudication_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            return self._record(updated)

    def complete(
        self,
        task_id: int,
        result: dict[str, Any],
        record: dict[str, Any] | None = None,
    ) -> None:
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE adjudication_tasks
                   SET status = 'completed', result_json = ?, record_json = ?,
                       error_json = NULL, worker_id = NULL, lease_until = NULL,
                       updated_at = ?, completed_at = ?
                 WHERE id = ?
                """,
                (_json(result), _json(record) if record else None, now, now, task_id),
            )
            self._event(connection, task_id, "completed", None)

    def skip(self, task_id: int, result: dict[str, Any]) -> bool:
        """Close a task that no worker has started; return False if one has.

        A skipped task is never reused as a cached answer.
        """
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE adjudication_tasks
                   SET status = 'skipped', result_json = ?, error_json = NULL,
                       worker_id = NULL, lease_until = NULL, updated_at = ?, completed_at = ?
                 WHERE id = ? AND status = 'pending'
                """,
                (_json(result), now, now, task_id),
            )
            if cursor.rowcount:
                self._event(connection, task_id, "skipped", {"reason": result.get("skipReason")})
                return True
            return False

    def reject(self, task_id: int, result: dict[str, Any]) -> None:
        self._finish_terminal(task_id, "rejected", result)

    def fail(self, task_id: int, result: dict[str, Any]) -> None:
        self._finish_terminal(task_id, "failed", result)

    def requeue_failed(self, task_id: int) -> bool:
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE adjudication_tasks
                   SET status = 'pending', error_json = NULL, updated_at = ?
                 WHERE id = ? AND status = 'failed' AND attempt_count < max_attempts
                """,
                (now, task_id),
            )
            if cursor.rowcount:
                self._event(connection, task_id, "pending", {"reason": "retry"})
                return True
            return False

    def _finish_terminal(self, task_id: int, status: str, result: dict[str, Any]) -> None:
        now = _now()
        error = result.get("diagnostic") or result.get("validationErrors")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE adjudication_tasks
                   SET status = ?, result_json = ?, error_json = ?, worker_id = NULL,
                       lease_until = NULL, updated_at = ?, completed_at = ?
                 WHERE id = ?
                """,
                (status, _json(result), _json(error), now, now, task_id),
            )
            self._event(connection, task_id, status, error)

    def get(self, task_id: int) -> TaskRecord:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM adjudication_tasks WHERE id = ?", (task_id,)
            ).fetchone()
        if not row:
            raise KeyError(task_id)
        return self._record(row)

    @staticmethod
    def _event(
        connection: sqlite3.Connection,
        task_id: int,
        status: str,
        detail: Any,
    ) -> None:
        connection.execute(
            """
            INSERT INTO adjudication_task_events(task_id, status, detail_json, created_at)
            VALUES(?, ?, ?, ?)
            """,
            (task_id, status, _json(detail) if detail is not None else None, _now()),
        )

    @staticmethod
    def _record(row: sqlite3.Row) -> TaskRecord:
        def document(column: str) -> dict[str, Any] | None:
            return json.loads(row[column]) if row[column] else None

        return TaskRecord(
            id=int(row["id"]),
            run_id=str(row["run_id"]),
            stage=str(row["stage"]),
            ordinal=int(row["ordinal"]),
            cache_key=str(row["cache_key"]),
            status=str(row["status"]),
            attempt_count=int(row["attempt_count"]),
            max_attempts=int(row["max_attempts"]),
            payload=document("payload_json") or {},
            result=document("result_json"),
            record=document("record_json"),
            error=document("error_json"),
            reused_from_task_id=row["reused_from_task_id"],
        )
