# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""`codecoverage-agent doctor`: whether this machine can serve the MCP tools.

Every check only reads, except that the data directory is created when missing
(as the first MCP command would) to prove it is writable. The database is opened
read-only, so an incompatible one is reported, never changed.
"""

from __future__ import annotations

import importlib
import os
import platform
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .. import __version__
from ..database import SCHEMA_VERSION
from ..leases import LIVE_WORKER_IDS, lease_cutoff

MIN_PYTHON = (3, 11)
SERVER_NAME = "codecoverage"


def diagnose(
    data_dir: Path,
    check_codegraph: Callable[[], Mapping[str, Any]],
    *,
    global_options: Sequence[str] = (),
) -> dict[str, Any]:
    """Run every check; ``global_options`` are repeated in the registration command."""
    checks = {
        "python": _python(),
        "mcp": _mcp(),
        "codegraph": dict(check_codegraph()),
        "dataDir": _data_dir(data_dir),
        "database": _database(data_dir / "agent.db"),
    }
    command = [*_agent_command(), *global_options, "mcp"]
    return {
        "ok": all(check["ok"] for check in checks.values()),
        "agentVersion": __version__,
        "checks": checks,
        "register": {
            "command": command,
            "claudeCode": _shell_join(
                ["claude", "mcp", "add", "--scope", "user", SERVER_NAME, "--", *command]
            ),
        },
    }


def _python() -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": sys.version_info >= MIN_PYTHON,
        "version": platform.python_version(),
        "executable": sys.executable,
    }
    if not result["ok"]:
        result["reason"] = "Python {}.{} or newer is required".format(*MIN_PYTHON)
    return result


def _mcp() -> dict[str, Any]:
    try:
        version: str | None = metadata.version("mcp")
    except metadata.PackageNotFoundError:
        version = None
    try:
        # Loading the server module proves the SDK parts it uses import cleanly.
        importlib.import_module("codecoverage_agent.mcp_server.server")
    except ImportError as error:
        return {
            "ok": False,
            "version": version,
            "reason": f"{error}; install it with: pip install 'codecoverage-agent[mcp]'",
        }
    return {"ok": True, "version": version}


def _data_dir(path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {"path": str(path), "existed": path.is_dir()}
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=path):
            pass
    except OSError as error:
        return {**result, "ok": False, "reason": f"Not writable: {error}"}
    return {**result, "ok": True}


def _database(db_path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {"path": str(db_path), "expectedSchema": SCHEMA_VERSION}
    if not db_path.is_file():
        return {**result, "ok": True, "status": "absent"}
    try:
        connection = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
        try:
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'schema_meta'"
            ).fetchone():
                return {**result, "ok": True, "status": "empty"}
            row = connection.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            schema = int(row[0]) if row else None
            if schema != SCHEMA_VERSION:
                return {
                    **result,
                    "ok": False,
                    "status": "incompatible",
                    "schema": schema,
                    "reason": (
                        f"The database has schema {schema}; this version needs "
                        f"{SCHEMA_VERSION}. Use a new --data-dir."
                    ),
                }
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            workers = connection.execute(
                f"""SELECT role, subject_id, pid, heartbeat_at FROM workers
                    WHERE worker_id IN ({LIVE_WORKER_IDS}) ORDER BY started_at""",
                {"cutoff": lease_cutoff()},
            ).fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, ValueError) as error:
        return {**result, "ok": False, "status": "unreadable", "reason": str(error)}
    return {
        **result,
        "ok": True,
        "status": "ready",
        "schema": schema,
        "liveWorkers": [
            {"role": role, "subjectId": subject, "pid": pid, "heartbeatAt": heartbeat}
            for role, subject, pid, heartbeat in workers
        ],
    }


def _agent_command() -> list[str]:
    """How an MCP client should start this installation, by absolute path.

    The script beside this interpreter belongs to this installation; one found on
    ``PATH`` may be another, so it is not looked up.
    """
    script = Path(sys.executable).parent / (
        "codecoverage-agent.exe" if os.name == "nt" else "codecoverage-agent"
    )
    if script.is_file():
        return [str(script)]
    return [sys.executable, "-m", "codecoverage_agent"]


def _shell_join(command: Sequence[str]) -> str:
    return subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
