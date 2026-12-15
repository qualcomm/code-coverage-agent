# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Local-only account and SQLite maintenance operations."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from ..database import AgentDatabase
from ..errors import AccountValidationError
from .auth import AuthService


@dataclass(frozen=True)
class AccountOperationResult:
    username: str
    status: str


@dataclass(frozen=True)
class DatabaseCheck:
    ok: bool
    schema_version: int
    integrity: str
    quick_check: str


@dataclass(frozen=True)
class BackupResult:
    path: Path


@dataclass(frozen=True)
class RestoreResult:
    source_path: Path


class LocalOperator:
    """Deep local interface for account recovery and SQLite lifecycle tasks."""

    def __init__(self, database: AgentDatabase, auth: AuthService):
        self.database = database
        self.auth = auth
        self.database.initialize()

    def reset_password(self, username: str, password: str) -> AccountOperationResult:
        return AccountOperationResult(
            username=self.auth.reset_password(username, password),
            status="reset",
        )

    def disable_account(self, username: str) -> AccountOperationResult:
        return AccountOperationResult(
            username=self.auth.disable_account(username),
            status="disabled",
        )

    def database_check(self) -> DatabaseCheck:
        connection = sqlite3.connect(self.database.db_path)
        try:
            integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
            quick_check = str(connection.execute("PRAGMA quick_check").fetchone()[0])
            row = connection.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
        finally:
            connection.close()
        schema_version = int(row[0]) if row else 0
        return DatabaseCheck(
            ok=integrity == "ok" and quick_check == "ok" and schema_version > 0,
            schema_version=schema_version,
            integrity=integrity,
            quick_check=quick_check,
        )

    def backup(self, destination: str | Path) -> BackupResult:
        target = Path(destination).expanduser().resolve()
        if target == self.database.db_path:
            raise AccountValidationError("Backup destination must differ from agent.db")
        if target.exists():
            raise AccountValidationError("Backup destination already exists")
        target.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(self.database.db_path)
        backup = sqlite3.connect(target)
        try:
            source.backup(backup)
        finally:
            backup.close()
            source.close()
        return BackupResult(path=target)

    def restore(self, source: str | Path, *, confirmed: bool = False) -> RestoreResult:
        if not confirmed:
            raise AccountValidationError("Restore requires explicit confirmation")
        source_path = Path(source).expanduser().resolve()
        if source_path == self.database.db_path:
            raise AccountValidationError("Restore source must differ from agent.db")
        if not source_path.is_file():
            raise AccountValidationError("Restore source database does not exist")
        source_connection = sqlite3.connect(source_path)
        target_connection = None
        try:
            integrity = source_connection.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise AccountValidationError("Restore source database failed integrity_check")
            target_connection = sqlite3.connect(self.database.db_path)
            source_connection.backup(target_connection)
        finally:
            if target_connection is not None:
                target_connection.close()
            source_connection.close()
        self.database.initialize()
        return RestoreResult(source_path=source_path)
