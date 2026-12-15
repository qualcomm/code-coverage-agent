# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

from pathlib import Path

from codecoverage_agent.database import AgentDatabase
from codecoverage_agent.intake import IntakeWorkflow
from codecoverage_agent.mcp_server.service import CoverageTools
from codecoverage_agent.mcp_server.worker import run_analysis_worker, run_index_worker
from codecoverage_agent.memory import MemoryService
from tests.support import FakeCodeGraphIndexer


class InlineLauncher:
    """Runs each worker in the calling thread instead of a detached process.

    With ``hold`` set, launches are only recorded, as if the worker had not
    started yet; ``drain`` runs them.
    """

    def __init__(self, database: AgentDatabase, workflow: IntakeWorkflow):
        self.database = database
        self.workflow = workflow
        self.hold = False
        self.pending: list[tuple[str, tuple[str, ...]]] = []
        self.exit_codes: list[int] = []
        self.failure: Exception | None = None

    def index(self, job_id: str) -> None:
        self._launch("index", job_id)

    def analyze(self, session_id: str, worker_id: str) -> None:
        self._launch("analyze", session_id, worker_id)

    def drain(self) -> None:
        pending, self.pending = self.pending, []
        for kind, arguments in pending:
            self._run(kind, arguments)

    def _launch(self, kind: str, *arguments: str) -> None:
        if self.failure is not None:
            raise self.failure
        if self.hold:
            self.pending.append((kind, arguments))
        else:
            self._run(kind, arguments)

    def _run(self, kind: str, arguments: tuple[str, ...]) -> None:
        if kind == "index":
            code = run_index_worker(self.database, self.workflow, *arguments)
        else:
            code = run_analysis_worker(self.database, self.workflow, *arguments)
        self.exit_codes.append(code)


def make_project(root: Path, *, git: bool = True) -> Path:
    project = root / "project"
    (project / "src").mkdir(parents=True)
    (project / "tests").mkdir()
    (project / "src" / "socket.c").write_text(
        "int ExampleApi_open(void) { return 1; }\nint ExampleApi_close(void) { return 0; }\n",
        encoding="utf-8",
    )
    (project / "tests" / "socket.cpp").write_text(
        "TEST(Socket, Open) { ExampleApi_open(); }\n", encoding="utf-8"
    )
    if git:
        (project / ".git" / "info").mkdir(parents=True)
    return project


def make_tools(data_dir: Path, indexer=None) -> tuple[CoverageTools, InlineLauncher]:
    database = AgentDatabase(data_dir)
    database.initialize()
    workflow = IntakeWorkflow(database, MemoryService(database), indexer or FakeCodeGraphIndexer())
    launcher = InlineLauncher(database, workflow)
    tools = CoverageTools(
        database,
        workflow,
        launcher,
        check_codegraph=lambda: {"ok": True, "expectedVersion": "1.6.2", "version": "1.6.2"},
    )
    return tools, launcher
