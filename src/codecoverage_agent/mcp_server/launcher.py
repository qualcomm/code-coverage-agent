# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Start detached worker processes that outlive the MCP server that asked for them."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

# Worker logs older than this are removed when the next worker starts.
LOG_RETENTION_SECONDS = 7 * 24 * 3600


class WorkerLauncher:
    """Runs ``codecoverage-agent worker ...`` in a new background process.

    MCP clients stop their server when a conversation ends; CodeGraph indexing and
    analysis can take far longer, so they run in their own process group, without a
    console window, and report only through the shared database. Each worker's
    stderr goes to a log file under ``<data dir>/logs/workers``.
    """

    def __init__(
        self,
        data_dir: Path,
        *,
        codegraph_home: Path | None = None,
        codegraph_executable: str = "codegraph",
        python: str = sys.executable,
    ):
        self.data_dir = Path(data_dir).resolve()
        self.codegraph_home = codegraph_home
        self.codegraph_executable = codegraph_executable
        self.python = python

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs" / "workers"

    def index(self, job_id: str) -> None:
        self._spawn(["index", "--job-id", job_id], job_id)

    def analyze(self, session_id: str, worker_id: str) -> None:
        self._spawn(["analyze", "--session-id", session_id, "--worker-id", worker_id], session_id)

    def command(self, worker_arguments: list[str]) -> list[str]:
        codegraph = (
            ["--codegraph-home", str(self.codegraph_home)]
            if self.codegraph_home
            else ["--codegraph-executable", self.codegraph_executable]
        )
        return [
            self.python,
            "-m",
            "codecoverage_agent",
            "--data-dir",
            str(self.data_dir),
            *codegraph,
            "worker",
            *worker_arguments,
        ]

    def _spawn(self, worker_arguments: list[str], name: str) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._prune_logs()
        log_path = (
            self.log_dir / f"{worker_arguments[0]}-{name}-{time.strftime('%Y%m%d-%H%M%S')}.log"
        )
        command = self.command(worker_arguments)
        with log_path.open("ab") as log:
            options: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": log,
                "cwd": self.data_dir,
                "close_fds": True,
            }
            if os.name != "nt":
                subprocess.Popen(command, start_new_session=True, **options)
                return
            # No console window (the worker starts node.exe, which would get one
            # too), and its own process group so the client's Ctrl+C misses it.
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            try:
                # Leave the client's job object when allowed, so closing the client
                # does not kill a running index.
                subprocess.Popen(
                    command, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options
                )
            except OSError:
                subprocess.Popen(command, creationflags=flags, **options)

    def _prune_logs(self) -> None:
        cutoff = time.time() - LOG_RETENTION_SECONDS
        for path in self.log_dir.glob("*.log"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                pass
