# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""SQLite persistence for all Agent-owned structured state."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .serialization import isoformat, utc_now

SCHEMA_VERSION = 11


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class _ClosingConnection(sqlite3.Connection):
    """Makes ``with database.connect()`` close the underlying file handle."""

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> bool:
        try:
            return bool(super().__exit__(exc_type, exc_value, traceback))
        finally:
            self.close()


class AgentDatabase:
    """Owns connection policy, schema creation, and transaction handling."""

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir).resolve()
        self.db_path = self.data_dir / "agent.db"

    def initialize(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'schema_meta'"
            ).fetchone():
                version = connection.execute(
                    "SELECT value FROM schema_meta WHERE key = 'schema_version'"
                ).fetchone()
                if version is not None and int(version[0]) != SCHEMA_VERSION:
                    raise ValueError(
                        "This pre-release database schema is incompatible; use a new data directory. Existing data was not changed."
                    )
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS profiles (
                    profile_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS accounts (
                    account_id TEXT PRIMARY KEY,
                    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    password_hash TEXT NOT NULL,
                    profile_id TEXT NOT NULL UNIQUE REFERENCES profiles(profile_id),
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS auth_sessions (
                    session_hash TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL REFERENCES accounts(account_id) ON DELETE CASCADE,
                    csrf_token TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    revoked_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_auth_sessions_account
                    ON auth_sessions(account_id, expires_at);

                CREATE TABLE IF NOT EXISTS guest_sessions (
                    session_hash TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL UNIQUE REFERENCES profiles(profile_id),
                    csrf_token TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    revoked_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_guest_sessions_expiry
                    ON guest_sessions(expires_at);

                CREATE TABLE IF NOT EXISTS login_failures (
                    scope TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    failure_count INTEGER NOT NULL,
                    window_started_at TEXT NOT NULL,
                    locked_until TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(scope, subject)
                );

                CREATE INDEX IF NOT EXISTS idx_login_failures_locked
                    ON login_failures(locked_until);

                CREATE TABLE IF NOT EXISTS projects (
                    project_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS index_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    build_root TEXT NOT NULL,
                    db_path TEXT NOT NULL,
                    db_hash TEXT NOT NULL,
                    source_commit TEXT,
                    codegraph_version TEXT,
                    source_files_json TEXT NOT NULL,
                    indexed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS intake_sessions (
                    session_id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
                    project_id TEXT NOT NULL REFERENCES projects(project_id),
                    run_id TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    path_config_json TEXT,
                    snapshot_id TEXT REFERENCES index_snapshots(snapshot_id),
                    catalog_json TEXT,
                    session_intent_json TEXT,
                    questions_json TEXT NOT NULL DEFAULT '[]',
                    plan_preview_json TEXT,
                    frozen_plan_json TEXT,
                    parent_run_id TEXT REFERENCES runs(run_id),
                    review_fields_json TEXT,
                    error TEXT,
                    warning TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS index_jobs (
                    job_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL UNIQUE REFERENCES intake_sessions(session_id)
                        ON DELETE CASCADE,
                    project_id TEXT NOT NULL REFERENCES projects(project_id)
                        ON DELETE CASCADE,
                    build_root TEXT NOT NULL,
                    status TEXT NOT NULL,
                    worker_id TEXT,
                    attempt INTEGER NOT NULL DEFAULT 1,
                    progress TEXT NOT NULL,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_index_jobs_build_active
                    ON index_jobs(build_root) WHERE status IN ('queued', 'running');

                -- One row per live process that executes jobs or Runs (see leases.py).
                CREATE TABLE IF NOT EXISTS workers (
                    worker_id TEXT PRIMARY KEY,
                    role TEXT NOT NULL,
                    subject_id TEXT,
                    pid INTEGER NOT NULL,
                    host TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    heartbeat_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_workers_subject ON workers(role, subject_id);

                CREATE TABLE IF NOT EXISTS memory_observations (
                    observation_id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
                    project_id TEXT REFERENCES projects(project_id),
                    kind TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    signal TEXT NOT NULL,
                    weight REAL NOT NULL,
                    source_type TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    observed_at TEXT NOT NULL,
                    expires_at TEXT,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    retracted_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_memory_scope
                    ON memory_observations(profile_id, project_id, kind, key);
                CREATE INDEX IF NOT EXISTS idx_memory_source
                    ON memory_observations(source_type, source_id);

                CREATE TABLE IF NOT EXISTS profile_learning_settings (
                    profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
                    kind TEXT NOT NULL,
                    enabled INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(profile_id, kind)
                );

                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(project_id),
                    initiated_by_profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
                    plan_id TEXT NOT NULL,
                    plan_hash TEXT NOT NULL,
                    plan_path TEXT NOT NULL,
                    status TEXT NOT NULL,
                    worker_id TEXT,
                    parent_run_id TEXT REFERENCES runs(run_id),
                    report_hash TEXT,
                    coverage_path TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS annotation_overlays (
                    project_id TEXT NOT NULL REFERENCES projects(project_id),
                    node_id TEXT NOT NULL,
                    annotation_kind TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(project_id, node_id, annotation_kind)
                );

                CREATE TABLE IF NOT EXISTS adjudication_ledger (
                    evidence_hash TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(project_id),
                    api_id TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    evidence_refs_json TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    adjudicator_model TEXT NOT NULL,
                    prompt_version TEXT NOT NULL,
                    invalidated_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS disputes (
                    dispute_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    raised_by_profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
                    evidence_hash TEXT,
                    status TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                );

                CREATE TABLE IF NOT EXISTS report_requests (
                    report_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL UNIQUE REFERENCES runs(run_id) ON DELETE CASCADE,
                    requested_by_profile_id TEXT NOT NULL REFERENCES profiles(profile_id),
                    status TEXT NOT NULL,
                    format TEXT NOT NULL,
                    artifact_path TEXT NOT NULL,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_report_requests_status
                    ON report_requests(status, updated_at);

                CREATE TABLE IF NOT EXISTS saved_reports (
                    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
                    report_id TEXT NOT NULL REFERENCES report_requests(report_id) ON DELETE CASCADE,
                    saved_at TEXT NOT NULL,
                    PRIMARY KEY(profile_id, report_id)
                );
                """
            )
            now = isoformat(utc_now())
            connection.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            connection.execute(
                """
                INSERT INTO profiles(profile_id, display_name, status, created_at)
                VALUES('default-profile', 'Default profile', 'active', ?)
                ON CONFLICT(profile_id) DO NOTHING
                """,
                (now,),
            )

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=5.0, factory=_ClosingConnection)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def ensure_profile(self, profile_id: str, display_name: str | None = None) -> None:
        now = isoformat(utc_now())
        with self.transaction(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO profiles(profile_id, display_name, status, created_at)
                VALUES(?, ?, 'active', ?)
                ON CONFLICT(profile_id) DO NOTHING
                """,
                (profile_id, display_name or profile_id, now),
            )

    def ensure_project(self, project_id: str, name: str | None = None) -> None:
        now = isoformat(utc_now())
        with self.transaction(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO projects(project_id, name, created_at, updated_at)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(project_id) DO NOTHING
                """,
                (project_id, name or project_id, now, now),
            )
